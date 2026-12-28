# -*- coding: utf-8 -*-
import datetime
import logging
import json
import os
import re
from email.utils import formatdate
from urllib.parse import quote

from dateutil.relativedelta import relativedelta
from django.contrib.auth.hashers import check_password, make_password
from django.conf import settings
from rest_framework.views import APIView
from rest_framework.authentication import SessionAuthentication
from rest_framework.permissions import IsAuthenticated
from rest_framework import status
from rest_framework.response import Response
from django.utils.translation import gettext as _
from django.utils import timezone
from django.core.cache import cache
from django.core import signing
from django.http import FileResponse, HttpResponseNotModified
from django.db import IntegrityError, transaction
from django.db.models import Count
from django.template.defaultfilters import filesizeformat

from seahub.api2.authentication import TokenAuthentication
from seahub.api2.throttling import UserRateThrottle, PortalTLSAskRateThrottle
from seahub.api2.utils import api_error, get_user_common_info
from seahub.project.agent.utils import get_portal_email_processing_statuses
from seahub.project.models import Projects, ProjectConnections
from seahub.project.utils import replace_file_url_in_content, get_current_table_metadata, check_project_admin_permission, \
    check_project_permission, check_comment_permission
from seahub.utils.storage import FileNotFound, upload_portal_files, delete_file, \
    PORTAL_BACKGROUND_IMAGE_FILE_PATH, PORTAL_LOGO_FILE_PATH, upload_portal_background_image_file, \
    upload_portal_logo_file, get_project_file, get_project_file_metadata, get_attachment_file_response, \
    get_connection_file, get_connection_file_metadata, is_safe_inline_attachment, if_none_match_hit
from seahub.utils import gen_file_etag_and_modified_time, uuid_str_to_32_chars
from seahub.utils.io import query_io_task_status, zip_email_attachments
from seahub.utils.hasher import AESPasswordHasher
from seahub.project.seadb_api import SeaDBAPI
from seahub.project.view_utils import SQLGeneratorOptionInvalidError
from seahub.group.models import GroupUser
from seahub.project.constants import DataEventType, PORTAL_ISSUE_DEFAULT_SUBSTATE_CACHE_TIMEOUT, PORTAL_ISSUE_DEFAULT_SUBSTATE_CACHE_PREFIX, KNOWLEDGE_BASE_DISPLAY_ALL_COLUMNS, ConnectionType, EMAIL_ATTACHMENT_TEMP_DIR, EMAIL_ATTACHMENTS_ZIP_NAME
from seahub.seadb_models.utils import list_knowledge_base_records, list_my_portal_issues, list_portal_issues_view_records, list_trash_portal_issues, list_portal_issue_comments_records, list_portal_issues_view_records, strip_portal_issue_internal_columns, list_email_record_details
from seahub.tickets.ticket_utils import check_ticket_creation_interval, get_column_from_columns_by_name, \
    build_linked_ticket_titles_map, TABLE_TICKETS, get_ticket, sync_links_in_connection,\
    convert_select_field_names_to_option_ids, check_ticket_link_changes, TicketLinkValidationError
from seahub.knowledge_base.models import KnowledgeBaseViews
from seahub.utils.decorators import require_org_context
from seahub.portal.permissions import PortalKnowledgeBasePermission, PortalIssuePermission, PortalEmailPermission, PortalAnonymousAccessPermission, \
    can_access_portal_issue, check_portal_issue_permission, get_request_external_user, get_request_portal_customer, \
    is_project_user, get_portal_tmp_upload_owner_id, _is_portal_preview_user
from seahub.portal.models import PortalCustomer, ProjectExternalUser, PortalCustomDomain, PortalDomainAlias, get_portal_tls_ask_cache_key,\
    PORTAL_TLS_ASK_CACHE_TIMEOUT, get_preferred_portal_domain, get_service_portal_domain
from seahub.portal.utils import PORTAL_EXTERNAL_LOGIN_CODE_TTL, PORTAL_EXTERNAL_LOGIN_SEND_COOLDOWN, PORTAL_EXTERNAL_LOGIN_VERIFY_FAIL_LIMIT, \
    PORTAL_EXTERNAL_LOGIN_VERIFY_LOCK_TTL, PORTAL_PREVIEW_TOKEN_SALT, clear_portal_external_login_code, clear_portal_external_login_state, \
    get_portal_external_login_cooldown_key, get_portal_external_login_fail_key, get_portal_external_login_lock_key, incr_portal_external_login_fail, \
    is_user_in_the_same_team, is_portal_external_login_locked, normalize_external_login_email, portal_path, get_portal_external_login_code_key, \
    get_portal_settings, build_absolute_portal_url, can_preview_portal, get_portal_preview_username
from seahub.portal.custom_domain import normalize_portal_custom_domain, query_dns_txt_values, validate_portal_subdomain_prefix_available, \
    CUSTOM_DOMAIN_TXT_RECORD_PREFIX, CUSTOM_DOMAIN_VERIFICATION_VALUE_PREFIX
from seahub.utils.verify import get_random_code
from seahub.utils.auth import gen_user_virtual_id
from seahub.utils.mail import send_html_email_with_dj_template
from seahub.portal.models import PortalExternalInvitation, PortalIssueViews
from seahub.utils import is_valid_email, IS_EMAIL_CONFIGURED, normalize_cache_key
from seahub.constants import PORTAL_WELCOME_EMAIL_CONTENT, PORTAL_WELCOME_EMAIL_SUBJECT, \
    PORTAL_WELCOME_EMAIL_CONTENT_MAX_LENGTH, PORTAL_WELCOME_EMAIL_SUBJECT_MAX_LENGTH
from seahub.knowledge_base.knowledge_base_utils import get_knowledge_base_record_by_pk
from seahub.avatar.settings import AVATAR_MAX_SIZE
from seahub.portal.chat.utils import get_portal_chat_settings
from seahub.portal.chat.widget_config import list_chat_widgets, update_chat_widgets

from seahub.portal.portal_utils import get_portal_issue, get_portal_issue_comments, get_portal_issue_comment_by_pk, get_portal_issues, \
    send_portal_issue_update_msg, send_portal_issue_data_update_msg, check_portal_issue_comment_creation_interval, \
    send_portal_issue_reply_notification

from seahub.seadb_models.models import SchemaTables
from seahub.settings import LOGIN_REMEMBER_DAYS
from seahub.avatar.util import get_default_avatar_url

logger = logging.getLogger(__name__)


MAX_LENGTH = 10000
PORTAL_EMAILS_MAX_RECORDS = 10000


def _normalize_portal_customer_email_domain(email_domain):
    if email_domain is None:
        return ''
    if not isinstance(email_domain, str):
        raise ValueError

    email_domain = email_domain.strip().lower()
    if not email_domain:
        return ''
    if len(email_domain) > 255 or not re.fullmatch(
            r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+',
            email_domain):
        raise ValueError
    return email_domain


def _replace_kb_file_urls_for_portal(project_uuid, value):
    if not isinstance(value, str):
        return value

    project_prefix = f'/file/project/{project_uuid}/attachments/knowledgebase/'
    portal_prefix = f'/file/portal/{project_uuid}/attachments/knowledgebase/'
    return value.replace(project_prefix, portal_prefix)


def _serialize_portal_kb_record(project_uuid, record):
    if not isinstance(record, dict):
        return record

    portal_record = record.copy()
    portal_record['content'] = _replace_kb_file_urls_for_portal(project_uuid, portal_record.get('content'))
    return portal_record


class PortalLogoView(APIView):
    authentication_classes = (TokenAuthentication, SessionAuthentication)
    permission_classes = (IsAuthenticated,)
    throttle_classes = (UserRateThrottle,)

    def initialize_request(self, request, *args, **kwargs):
        if request.method == 'GET':
            self.authentication_classes = ()
            self.permission_classes = ()
            self.throttle_classes = ()
        return super().initialize_request(request, *args, **kwargs)

    def get(self, request, project_uuid):
        project = Projects.objects.get_project_by_uuid(project_uuid, include_deleted=False)
        if not project:
            error_msg = 'Project not found.'
            return api_error(status.HTTP_404_NOT_FOUND, error_msg)

        file_path = PORTAL_LOGO_FILE_PATH
        try:
            metadata = get_project_file_metadata(project_uuid, file_path)
        except FileNotFound:
            return api_error(status.HTTP_404_NOT_FOUND, 'File not found.')
        except Exception as e:
            logger.error(e)
            error_msg = 'Internal Server Error'
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, error_msg)

        try:
            file = get_project_file(project_uuid, file_path)
        except Exception as e:
            logger.error(e)
            error_msg = 'Internal Server Error'
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, error_msg)

        response = get_attachment_file_response(
            file, file_path, content_type=metadata.get('ContentType')
        )
        response['Cache-Control'] = 'public, max-age=86400, immutable'
        return response

    @require_org_context
    def post(self, request, project_uuid):
        file = request.FILES.get('file', None)
        if not file:
            error_msg = 'file not found.'
            return api_error(status.HTTP_400_BAD_REQUEST, error_msg)

        if file.size > AVATAR_MAX_SIZE * 5:
            error_msg = _("Your file is too big (%(size)s), the maximum allowed size is %(max_valid_size)s") % { 'size' : filesizeformat(file.size), 'max_valid_size' : filesizeformat(AVATAR_MAX_SIZE * 5)}
            return api_error(status.HTTP_400_BAD_REQUEST, error_msg)

        project = Projects.objects.get_project_by_uuid(project_uuid)
        if not project:
            error_msg = 'Project not found.'
            return api_error(status.HTTP_404_NOT_FOUND, error_msg)

        username = request.user.username
        if not check_project_admin_permission(username, project.workspace.owner):
            error_msg = 'Permission denied.'
            return api_error(status.HTTP_403_FORBIDDEN, error_msg)

        try:
            file_url = upload_portal_logo_file(project_uuid, file)
        except Exception as e:
            logger.error(e)
            error_msg = 'Internal Server Error'
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, error_msg)

        return Response({'file_url': file_url}, status=status.HTTP_201_CREATED)


class PortalBackgroundImageView(APIView):
    authentication_classes = (TokenAuthentication, SessionAuthentication)
    permission_classes = (IsAuthenticated,)
    throttle_classes = (UserRateThrottle,)

    def initialize_request(self, request, *args, **kwargs):
        if request.method == 'GET':
            self.authentication_classes = ()
            self.permission_classes = ()
            self.throttle_classes = ()
        return super().initialize_request(request, *args, **kwargs)

    def get(self, request, project_uuid):
        project = Projects.objects.get_project_by_uuid(project_uuid, include_deleted=False)
        if not project:
            return api_error(status.HTTP_404_NOT_FOUND, 'Project not found.')

        file_path = PORTAL_BACKGROUND_IMAGE_FILE_PATH
        try:
            metadata = get_project_file_metadata(project_uuid, file_path)
            file = get_project_file(project_uuid, file_path)
        except FileNotFound:
            return api_error(status.HTTP_404_NOT_FOUND, 'File not found.')
        except Exception as e:
            logger.error(e)
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, 'Internal Server Error')

        response = get_attachment_file_response(
            file, file_path, content_type=metadata.get('ContentType')
        )
        response['Cache-Control'] = 'public, max-age=86400, immutable'
        return response

    @require_org_context
    def post(self, request, project_uuid):
        file = request.FILES.get('file')
        if not file:
            return api_error(status.HTTP_400_BAD_REQUEST, 'file not found.')

        if file.size > AVATAR_MAX_SIZE * 5:
            error_msg = _("Your file is too big (%(size)s), the maximum allowed size is %(max_valid_size)s") % { 'size' : filesizeformat(file.size), 'max_valid_size' : filesizeformat(AVATAR_MAX_SIZE * 5)}
            return api_error(status.HTTP_400_BAD_REQUEST, error_msg)

        project = Projects.objects.get_project_by_uuid(project_uuid)
        if not project:
            return api_error(status.HTTP_404_NOT_FOUND, 'Project not found.')

        if not check_project_admin_permission(request.user.username, project.workspace.owner):
            return api_error(status.HTTP_403_FORBIDDEN, 'Permission denied.')

        try:
            file_url = upload_portal_background_image_file(project_uuid, file)
        except Exception as e:
            logger.error(e)
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, 'Internal Server Error')

        return Response({'file_url': file_url}, status=status.HTTP_201_CREATED)


class PortalIssuesView(APIView):
    authentication_classes = (TokenAuthentication, SessionAuthentication)
    permission_classes = (PortalIssuePermission,)
    throttle_classes = (UserRateThrottle,)

    @require_org_context
    def get(self, request, project_uuid):
        """
        Permission:
        1. owner
        2. group member
        """
        # argument check
        view_id = request.GET.get('view_id', '')
        start = request.GET.get('start', 0)
        limit = request.GET.get('limit', 1000)

        try:
            start = int(start)
            limit = int(limit)
        except:
            start = 0
            limit = 1000

        if start < 0:
            error_msg = 'start invalid'
            return api_error(status.HTTP_400_BAD_REQUEST, error_msg)

        if limit < 0:
            error_msg = 'limit invalid'
            return api_error(status.HTTP_400_BAD_REQUEST, error_msg)

        if not view_id:
            error_msg = 'view_id is invalid.'
            return api_error(status.HTTP_400_BAD_REQUEST, error_msg)

        # resource check
        project = Projects.objects.get_project_by_uuid(project_uuid)
        if not project:
            error_msg = 'Project not found.'
            return api_error(status.HTTP_404_NOT_FOUND, error_msg)
        workspace = project.workspace

        # permission check
        username = request.user.username
        if not check_project_permission(username, workspace.owner):
            error_msg = 'Permission denied.'
            return api_error(status.HTTP_403_FORBIDDEN, error_msg)

        # main
        try:
            view = PortalIssueViews.objects.get_view(project_uuid=project_uuid, view_id=view_id)
            seadb_api = SeaDBAPI()
            issues, columns = list_portal_issues_view_records(seadb_api, project_uuid, view, username, start, limit)
            ticket_pk_to_ticket_title = build_linked_ticket_titles_map(seadb_api, project_uuid, issues, columns, 'linked_ticket')
        except SQLGeneratorOptionInvalidError as e:
            logger.error(e)
            error_msg = _('There are errors with the filters. Please correct them.')
            return Response({
                'records': [],
                'columns': getattr(e, 'columns', []),
                'error_msg': error_msg,
            })
        except Exception as e:
            logger.error(e)
            error_msg = 'Internal Server Error'
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, error_msg)

        return Response({
            'records': issues,
            'columns': columns,
            'ticket_pk_to_ticket_title': ticket_pk_to_ticket_title,
        })


    def post(self, request, project_uuid):
        title = request.POST.get('title')
        if not title:
            error_msg = 'title invalid.'
            return api_error(status.HTTP_400_BAD_REQUEST, error_msg)

        content_dict = request.POST.get('content')
        if not content_dict:
            error_msg = 'content invalid.'
            return api_error(status.HTTP_400_BAD_REQUEST, error_msg)
        try:
            content_dict = json.loads(content_dict)
        except:
            error_msg = 'content invalid.'
            return api_error(status.HTTP_400_BAD_REQUEST, error_msg)

        if not isinstance(content_dict, dict):
            error_msg = 'content invalid.'
            return api_error(status.HTTP_400_BAD_REQUEST, error_msg)
        content = content_dict.get('text')
        if not content:
            error_msg = 'content invalid.'
            return api_error(status.HTTP_400_BAD_REQUEST, error_msg)

        file_urls = content_dict.get('images')
        if file_urls and not isinstance(file_urls, list):
            error_msg = 'content invalid.'
            return api_error(status.HTTP_400_BAD_REQUEST, error_msg)
        link_urls = content_dict.get('links')
        if link_urls and isinstance(link_urls, list):
            file_urls = (file_urls or []) + link_urls

        type_name = request.POST.get('type', '')

        priority = request.data.get('priority')
        if priority is not None:
            try:
                priority = int(priority)
            except:
                error_msg = 'priority invalid.'
                return api_error(status.HTTP_400_BAD_REQUEST, error_msg)
            if priority < 0:
                priority = 0
            elif priority > 5:
                priority = 5
        else:
            priority = 0

        tag_ids = request.POST.get('tags', "[]")
        try:
            tag_ids = json.loads(tag_ids)
        except:
            tag_ids = []
        if not isinstance(tag_ids, list):
            tag_ids = []

        username = request.user.username
        seadb_api = SeaDBAPI()
        customer = get_request_portal_customer(request, project_uuid)

        if not check_ticket_creation_interval(seadb_api, project_uuid, username):
            error_msg = 'Cannot be created again within 30 seconds.'
            return api_error(status.HTTP_429_TOO_MANY_REQUESTS, error_msg)

        try:
            portal_issue_state = 'open'
            now_datetime = datetime.datetime.now(datetime.UTC).isoformat()

            default_substate = ''
            cache_key = normalize_cache_key(str(project_uuid), prefix=PORTAL_ISSUE_DEFAULT_SUBSTATE_CACHE_PREFIX)
            cached_default_substate = cache.get(cache_key, None)
            portal_issues_table_name = SchemaTables.PORTAL_ISSUES.table_name()
            if cached_default_substate is not None:
                default_substate = cached_default_substate
            else:
                try:
                    base_metadata = seadb_api.get_base_metadata(project_uuid)
                    issue_meta = get_current_table_metadata(base_metadata.get('tables'), portal_issues_table_name) if base_metadata else None
                    table_columns = (issue_meta or {}).get('columns') or []

                    substate_column = get_column_from_columns_by_name(table_columns, 'substate') or {}
                    substate_options = ((substate_column.get('data') or {}).get('options') or [])
                    for opt in substate_options:
                        if (opt.get('name') or '').lower() == 'new':
                            default_substate = opt.get('name') or ''
                            break
                    cache.set(cache_key, default_substate, PORTAL_ISSUE_DEFAULT_SUBSTATE_CACHE_TIMEOUT)
                except Exception as e:
                    logger.error(e)

            row = {
                SchemaTables.PORTAL_ISSUES.column.title.name: title,
                SchemaTables.PORTAL_ISSUES.column.content.name: content,
                SchemaTables.PORTAL_ISSUES.column.state.name: portal_issue_state,
                SchemaTables.PORTAL_ISSUES.column.type.name: type_name if type_name else None,
                SchemaTables.PORTAL_ISSUES.column.substate.name: default_substate,
                SchemaTables.PORTAL_ISSUES.column.priority.name: priority,
                SchemaTables.PORTAL_ISSUES.column.tags.name: tag_ids,
                SchemaTables.PORTAL_ISSUES.column.creator.name: username,
                SchemaTables.PORTAL_ISSUES.column.customer_id.name: customer.id if customer else None,
                SchemaTables.PORTAL_ISSUES.column.comment_count.name: 0,
                SchemaTables.PORTAL_ISSUES.column.created_time.name: now_datetime,
                SchemaTables.PORTAL_ISSUES.column.modified_time.name: now_datetime,
                SchemaTables.PORTAL_ISSUES.column.deleted.name: False,
            }
            res = seadb_api.insert_rows(project_uuid, portal_issues_table_name, [row])
            pks = res.get('pks', [])
            if len(pks) != 1:
                error_msg = 'Internal Server Error'
                return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, error_msg)
            portal_issue_pk = pks[0]
            row.update({'_pk': portal_issue_pk})

            if file_urls:
                try:
                    new_file_urls_dict = upload_portal_files(
                        project_uuid, file_urls, username, 'portal-issues', int(portal_issue_pk),
                        owner_id=get_portal_tmp_upload_owner_id(request, project_uuid),
                    )
                    updated_content = replace_file_url_in_content(content, new_file_urls_dict)
                    if updated_content != content:
                        seadb_api.update_rows(project_uuid, portal_issues_table_name, [{
                            'pk': int(portal_issue_pk),
                            'row': {
                                SchemaTables.PORTAL_ISSUES.column.content.name: updated_content,
                            }
                        }])
                        row[SchemaTables.PORTAL_ISSUES.column.content.name] = updated_content
                except Exception as e:
                    logger.error(e)
                    try:
                        seadb_api.delete_rows(project_uuid, portal_issues_table_name, [int(portal_issue_pk)])
                    except Exception as e:
                        logger.error(e)
                    error_msg = 'Upload files failed.'
                    return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, error_msg)

        except Exception as e:
            logger.error(e)
            error_msg = 'Internal Server Error'
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, error_msg)

        send_portal_issue_update_msg(project_uuid, added=1)
        send_portal_issue_data_update_msg(
            project_uuid,
            portal_issue_pk,
            event={
                'type': DataEventType.PORTAL_ISSUE_ADDED.value,
                'new_value': row,
            },
        )
        return Response({'portal_issue': row}, status=status.HTTP_201_CREATED)

    @require_org_context
    def put(self, request, project_uuid):
        issues_data = request.data.get('issues_data')
        if not issues_data:
            error_msg = 'issues_data is required.'
            return api_error(status.HTTP_400_BAD_REQUEST, error_msg)

        project = Projects.objects.get_project_by_uuid(project_uuid)
        if not project:
            error_msg = 'Project not found.'
            return api_error(status.HTTP_404_NOT_FOUND, error_msg)
        workspace = project.workspace

        username = request.user.username
        if not check_project_permission(username, workspace.owner):
            error_msg = 'Permission denied.'
            return api_error(status.HTTP_403_FORBIDDEN, error_msg)

        seadb_api = SeaDBAPI()

        issue_id_to_row = {}
        for issue_data in issues_data:
            row = issue_data.get('row', {})
            if not row:
                continue
            row_id = issue_data.get('row_id', '')
            if not row_id:
                error_msg = 'row_id invalid.'
                return api_error(status.HTTP_400_BAD_REQUEST, error_msg)
            try:
                row_id = int(row_id)
            except (TypeError, ValueError):
                error_msg = 'row_id invalid.'
                return api_error(status.HTTP_400_BAD_REQUEST, error_msg)
            issue_id_to_row[row_id] = row

        try:
            portal_issues_table_name = SchemaTables.PORTAL_ISSUES.table_name()
            issue_ids = issue_id_to_row.keys()
            issue_ids_str = ','.join(str(issue_id) for issue_id in issue_ids)
            sql = f"""
            SELECT `_pk`, `title`, `state`, `substate`, `type`, `tags`, `priority`, `linked_ticket`
            FROM `{portal_issues_table_name}`
            WHERE `_pk` IN ({issue_ids_str})
            """
            query_result = seadb_api.query_rows(project_uuid, sql)
        except Exception as e:
            logger.exception(e)
            error_msg = 'Internal Server Error'
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, error_msg)

        results = query_result.get('results')
        if not results:
            return Response({'success': True})

        update_rows = []
        ticket_link_diff = {}
        now_datetime = datetime.datetime.now(datetime.UTC).isoformat()
        for issue in results:
            updated_row = {}
            row_data = issue_id_to_row.get(issue.get('_pk'))
            if not row_data:
                continue

            if 'state' in row_data:
                issue_state_name = row_data.get('state')
                issue_state_name = issue_state_name.lower() if issue_state_name else ''
                updated_row[SchemaTables.PORTAL_ISSUES.column.state.name] = issue_state_name
                if issue_state_name == 'closed':
                    updated_row[SchemaTables.PORTAL_ISSUES.column.closed_time.name] = now_datetime
                elif issue_state_name == 'open':
                    updated_row[SchemaTables.PORTAL_ISSUES.column.closed_time.name] = ''

            if 'substate' in row_data:
                updated_row[SchemaTables.PORTAL_ISSUES.column.substate.name] = row_data.get('substate') or None

            if 'tags' in row_data:
                tags_value = row_data.get('tags')
                if tags_value is None:
                    updated_row[SchemaTables.PORTAL_ISSUES.column.tags.name] = []
                else:
                    updated_row[SchemaTables.PORTAL_ISSUES.column.tags.name] = [int(tag_id) for tag_id in tags_value]

            if 'type' in row_data:
                updated_row[SchemaTables.PORTAL_ISSUES.column.type.name] = row_data.get('type') or None

            if not updated_row:
                continue

            updated_row[SchemaTables.PORTAL_ISSUES.column.modified_time.name] = now_datetime
            update_rows.append({
                'pk': issue.get('_pk'),
                'row': updated_row,
            })

        if ticket_link_diff:
            try:
                sync_plan, connections = check_ticket_link_changes(seadb_api, project_uuid, ticket_link_diff)
            except TicketLinkValidationError as e:
                return api_error(status.HTTP_400_BAD_REQUEST, str(e))
            sync_links_in_connection(seadb_api, project_uuid, sync_plan, connections)

        if update_rows:
            try:
                seadb_api.update_rows(project_uuid, portal_issues_table_name, update_rows)
            except Exception as e:
                logger.exception(e)
                error_msg = 'Internal Server Error'
                return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, error_msg)

            send_portal_issue_update_msg(project_uuid, updated=len(update_rows))

        return Response({'success': True})

    @require_org_context
    def delete(self, request, project_uuid):
        issue_ids = request.data.get('issue_ids')
        if not issue_ids:
            error_msg = 'issue_ids is required.'
            return api_error(status.HTTP_400_BAD_REQUEST, error_msg)

        # resource check
        project = Projects.objects.get_project_by_uuid(project_uuid)
        if not project:
            error_msg = 'Project not found.'
            return api_error(status.HTTP_404_NOT_FOUND, error_msg)
        workspace = project.workspace

        # permission check
        username = request.user.username
        if not check_project_permission(username, workspace.owner):
            error_msg = 'Permission denied.'
            return api_error(status.HTTP_403_FORBIDDEN, error_msg)

        try:
            seadb_api = SeaDBAPI()
            issues, _metadata = get_portal_issues(seadb_api, project_uuid, issue_ids)
            exist_issue_ids = [issue.get('_pk') for issue in issues]
            fail_issue_ids = []
            for issue_id in issue_ids:
                if int(issue_id) not in exist_issue_ids:
                    fail_issue_ids.append(issue_id)

        except Exception as e:
            logger.error(e)
            error_msg = 'Internal Server Error'
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, error_msg)

        now_datetime = datetime.datetime.now(datetime.UTC).isoformat()
        need_delete_issue_ids = list(set(issue_ids) - set(fail_issue_ids))
        update_rows = []
        for issue_id in need_delete_issue_ids:
            update_row = {
                'pk': int(issue_id),
                'row': {
                    'deleted': True,
                    'modified_time': now_datetime,
                }
            }
            update_rows.append(update_row)

        if update_rows:
            try:
                seadb_api.update_rows(project_uuid, SchemaTables.PORTAL_ISSUES.table_name(), update_rows)
            except Exception as e:
                logger.error(e)
                error_msg = 'Internal Server Error'
                return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, error_msg)

        if need_delete_issue_ids:
            send_portal_issue_update_msg(project_uuid, deleted=len(need_delete_issue_ids))

        return Response({
            'success': need_delete_issue_ids,
            'failed': fail_issue_ids
        })


class PortalMyIssuesView(APIView):
    authentication_classes = (TokenAuthentication, SessionAuthentication)
    permission_classes = (PortalIssuePermission,)
    throttle_classes = (UserRateThrottle,)

    def post(self, request, project_uuid):
        view_id = request.POST.get('view_id', 'open')
        start = request.POST.get('start', 0)
        limit = request.POST.get('limit', 1000)
        view_config = request.POST.get('config', '{}')

        try:
            start = int(start)
            limit = int(limit)
            view_config = json.loads(view_config)
        except:
            start = 0
            limit = 1000
            view_config = {}

        portal_issue_state = view_id
        if portal_issue_state not in ['open', 'closed']:
            portal_issue_state = 'open'

        if start < 0:
            error_msg = 'start invalid'
            return api_error(status.HTTP_400_BAD_REQUEST, error_msg)

        if limit < 0:
            error_msg = 'limit invalid'
            return api_error(status.HTTP_400_BAD_REQUEST, error_msg)

        project = Projects.objects.get_project_by_uuid(project_uuid)
        if not project:
            error_msg = 'Project not found.'
            return api_error(status.HTTP_404_NOT_FOUND, error_msg)

        username = request.user.username
        seadb_api = SeaDBAPI()
        customer = get_request_portal_customer(request, str(project_uuid))

        basic_filters = view_config.get('basic_filters', [])
        basic_filters.append({
            'column_name': 'creator',
            'filter_predicate': 'is',
            'filter_term': username,
        })
        if customer:
            basic_filters.append({
                'column_name': 'customer_id',
                'filter_predicate': 'equal',
                'filter_term': customer.id,
            })
        view_config['basic_filters'] = basic_filters

        try:
            issues, columns = list_my_portal_issues(seadb_api, project_uuid, username, portal_issue_state, start, limit, view_config)
        except SQLGeneratorOptionInvalidError as e:
            logger.error(e)
            error_msg = _('There are errors with the filters. Please correct them.')
            return Response({
                'records': [],
                'columns': getattr(e, 'columns', []),
                'error_msg': error_msg,
            })
        except Exception as e:
            logger.error(e)
            error_msg = 'Internal Server Error'
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, error_msg)

        return Response({
            'records': issues,
            'columns': columns,
        })


class PortalTeamEmailsView(APIView):
    authentication_classes = (TokenAuthentication, SessionAuthentication)
    permission_classes = (PortalEmailPermission,)
    throttle_classes = (UserRateThrottle,)

    def get(self, request, project_uuid):
        try:
            start = int(request.GET.get('start', 0))
            limit = int(request.GET.get('limit', 1000))
        except (TypeError, ValueError):
            return api_error(status.HTTP_400_BAD_REQUEST, 'pagination invalid.')
        if start < 0 or limit < 1 or limit > PORTAL_EMAILS_MAX_RECORDS:
            return api_error(status.HTTP_400_BAD_REQUEST, 'pagination invalid.')

        if start >= PORTAL_EMAILS_MAX_RECORDS:
            return api_error(
                status.HTTP_400_BAD_REQUEST,
                'Requested email page exceeds the maximum browsing limit.',
            )

        customer = get_request_portal_customer(request, str(project_uuid))
        email_connections = ProjectConnections.objects.filter(
            project_uuid=project_uuid,
            type=ConnectionType.EMAIL.value,
            deleted=False,
        ).only('id')

        seadb_api = SeaDBAPI()
        records = []
        fetch_limit = min(start + limit + 1, PORTAL_EMAILS_MAX_RECORDS)
        from seahub.seadb_models.email_participants import add_email_participants
        try:
            for connection in email_connections:
                connection_id = connection.id
                table_name = SchemaTables.THREAD.table_name(connection_id)
                sql = (
                    f"SELECT email_thread.`_pk`, email_thread.`title`, email_thread.`modified_time`, "
                    f"ticket.`_pk`, ticket.`state`, ticket.`assignees`, ticket.`due_date` "
                    f"FROM `{table_name}` AS email_thread "
                    f"LEFT JOIN `tickets` AS ticket ON ticket.`_pk` = email_thread.`linked_ticket` "
                    f"AND (ticket.`deleted` = false OR ticket.`deleted` IS NULL) "
                    f"WHERE email_thread.`customer_id` = {int(customer.id)} "
                    f"AND (email_thread.`deleted` = false OR email_thread.`deleted` IS NULL) "
                    f"ORDER BY email_thread.`modified_time` DESC, email_thread.`_pk` DESC LIMIT {fetch_limit}"
                )
                connection_records = seadb_api.query_rows(project_uuid, sql).get('results', [])
                for record in connection_records:
                    normalized_record = {}
                    for field in ('_pk', 'title', 'modified_time'):
                        normalized_record[field] = record.get(f'{table_name}.{field}', record.get(field))
                    for field in ('_pk', 'state', 'assignees', 'due_date'):
                        value = record.get(f'tickets.{field}')
                        if value is None:
                            value = record.get(f'ticket.{field}', record.get(field) if field != '_pk' else None)
                        normalized_record['ticket_pk' if field == '_pk' else field] = value
                    normalized_record['connection_id'] = connection.id
                    records.append(normalized_record)

            records.sort(key=lambda record: (str(record.get('modified_time') or ''), int(record.get('_pk') or 0)), reverse=True)
            records = records[:PORTAL_EMAILS_MAX_RECORDS]
            page_records = records[start:start + limit]
            records_by_connection = {}
            for record in page_records:
                records_by_connection.setdefault(record['connection_id'], []).append(record)
            for connection_id, connection_records in records_by_connection.items():
                add_email_participants(seadb_api, project_uuid, connection_id, connection_records, [])
        except Exception as e:
            logger.error('Failed to list portal emails for customer %s: %s', customer.id, e)
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, 'Internal Server Error')

        source_ids = [f"{record['connection_id']}_{record['_pk']}" for record in page_records]
        processing_statuses = get_portal_email_processing_statuses(seadb_api, project_uuid, source_ids)

        assignees_by_email = {}
        for record, source_id in zip(page_records, source_ids):
            record['processing_status'] = processing_statuses[source_id]
            assignees = []
            for email in record.get('assignees') or []:
                if not isinstance(email, str) or not email:
                    continue
                if email not in assignees_by_email:
                    try:
                        user = get_user_common_info(email, include_contact_email=False) or {}
                        assignees_by_email[email] = {
                            'email': email,
                            'name': user.get('name') or email,
                            'avatar_url': user.get('avatar_url', ''),
                        }
                    except Exception as e:
                        logger.warning('Failed to resolve ticket assignee %s: %s', email, e)
                        assignees_by_email[email] = {'email': email, 'name': email, 'avatar_url': ''}
                assignees.append(assignees_by_email[email])
            record['assignees'] = assignees

        return Response({
            'records': page_records,
            'has_more': len(records) > start + limit,
        })


class PortalCustomerEmailsView(APIView):
    authentication_classes = (TokenAuthentication, SessionAuthentication)
    permission_classes = (IsAuthenticated,)
    throttle_classes = (UserRateThrottle,)

    def get(self, request, project_uuid, customer_id):
        try:
            customer_id = int(customer_id)
            start = int(request.GET.get('start', 0))
            limit = int(request.GET.get('limit', 1000))
        except (TypeError, ValueError):
            return api_error(status.HTTP_400_BAD_REQUEST, 'pagination or customer id invalid.')
        if start < 0 or limit < 1 or limit > PORTAL_EMAILS_MAX_RECORDS:
            return api_error(status.HTTP_400_BAD_REQUEST, 'pagination invalid.')

        if start >= PORTAL_EMAILS_MAX_RECORDS:
            return api_error(
                status.HTTP_400_BAD_REQUEST,
                'Requested email page exceeds the maximum browsing limit.',
            )
        
        project = Projects.objects.get_project_by_uuid(project_uuid)
        if not project:
            return api_error(status.HTTP_404_NOT_FOUND, 'Project not found.')
        
        if not check_project_permission(request.user.username, project.workspace.owner):
            return api_error(status.HTTP_403_FORBIDDEN, 'Permission denied.')


        customer = PortalCustomer.objects.filter(id=customer_id, project_uuid=project_uuid).first()
        if not customer:
            return api_error(status.HTTP_404_NOT_FOUND, 'Customer not found.')

        email_connections = ProjectConnections.objects.filter(
            project_uuid=project_uuid,
            type=ConnectionType.EMAIL.value,
            deleted=False,
        ).only('id')

        seadb_api = SeaDBAPI()
        records = []
        fetch_limit = min(start + limit + 1, PORTAL_EMAILS_MAX_RECORDS)
        from seahub.seadb_models.email_participants import add_email_participants
        try:
            for connection in email_connections:
                table_name = SchemaTables.THREAD.table_name(connection.id)
                sql = (
                    f"SELECT email_thread.`_pk`, email_thread.`title`, email_thread.`modified_time`, "
                    f"ticket.`_pk`, ticket.`state`, ticket.`assignees`, ticket.`due_date` "
                    f"FROM `{table_name}` AS email_thread "
                    f"LEFT JOIN `tickets` AS ticket ON ticket.`_pk` = email_thread.`linked_ticket` "
                    f"AND (ticket.`deleted` = false OR ticket.`deleted` IS NULL) "
                    f"WHERE email_thread.`customer_id` = {customer.id} "
                    f"AND (email_thread.`deleted` = false OR email_thread.`deleted` IS NULL) "
                    f"ORDER BY email_thread.`modified_time` DESC, email_thread.`_pk` DESC LIMIT {fetch_limit}"
                )
                for record in seadb_api.query_rows(project_uuid, sql).get('results', []):
                    normalized_record = {}
                    for field in ('_pk', 'title', 'modified_time'):
                        normalized_record[field] = record.get(f'{table_name}.{field}', record.get(field))
                    for field in ('_pk', 'state', 'assignees', 'due_date'):
                        value = record.get(f'tickets.{field}')
                        if value is None:
                            value = record.get(f'ticket.{field}', record.get(field) if field != '_pk' else None)
                        normalized_record['ticket_pk' if field == '_pk' else field] = value
                    normalized_record['connection_id'] = connection.id
                    records.append(normalized_record)

            records.sort(key=lambda record: (str(record.get('modified_time') or ''), int(record.get('_pk') or 0)), reverse=True)
            records = records[:PORTAL_EMAILS_MAX_RECORDS]
            page_records = records[start:start + limit]
            records_by_connection = {}
            for record in page_records:
                records_by_connection.setdefault(record['connection_id'], []).append(record)
            for connection_id, connection_records in records_by_connection.items():
                add_email_participants(seadb_api, project_uuid, connection_id, connection_records, [])
        
        except Exception as e:
            logger.error('Failed to list emails for customer %s: %s', customer.id, e)
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, 'Internal Server Error')

        source_ids = [f"{record['connection_id']}_{record['_pk']}" for record in page_records]
        processing_statuses = get_portal_email_processing_statuses(seadb_api, project_uuid, source_ids)

        assignees_by_email = {}
        for record, source_id in zip(page_records, source_ids):
            record['processing_status'] = processing_statuses[source_id]
            assignees = []
            for email in record.get('assignees') or []:
                if not isinstance(email, str) or not email:
                    continue
                if email not in assignees_by_email:
                    try:
                        user = get_user_common_info(email, include_contact_email=False) or {}
                        assignees_by_email[email] = {
                            'email': email,
                            'name': user.get('name') or email,
                            'avatar_url': user.get('avatar_url', ''),
                        }
                    except Exception as e:
                        logger.warning('Failed to resolve ticket assignee %s: %s', email, e)
                        assignees_by_email[email] = {'email': email, 'name': email, 'avatar_url': ''}
                assignees.append(assignees_by_email[email])
            record['assignees'] = assignees
        return Response({'records': page_records, 'has_more': len(records) > start + limit})


class PortalEmailThreadView(APIView):
    authentication_classes = (TokenAuthentication, SessionAuthentication)
    permission_classes = (PortalEmailPermission,)
    throttle_classes = (UserRateThrottle,)

    def get(self, request, project_uuid, connection_id, thread_id):
        try:
            connection_id = int(connection_id)
            thread_id = int(thread_id)
        except (TypeError, ValueError):
            return api_error(status.HTTP_400_BAD_REQUEST, 'Email thread id invalid.')

        connection = ProjectConnections.objects.filter(
            project_uuid=project_uuid,
            id=connection_id,
            type=ConnectionType.EMAIL.value,
            deleted=False,
        ).first()
        if not connection:
            return api_error(status.HTTP_404_NOT_FOUND, 'Email thread not found.')

        customer = get_request_portal_customer(request, str(project_uuid))
        seadb_api = SeaDBAPI()
        table_name = SchemaTables.THREAD.table_name(connection_id)
        try:
            thread_rows = seadb_api.query_rows(
                project_uuid,
                f"SELECT `_pk` FROM `{table_name}` WHERE `_pk` = {thread_id} "
                f"AND `customer_id` = {int(customer.id)} AND (`deleted` = false OR `deleted` IS NULL)",
            ).get('results', [])
            if not thread_rows:
                return api_error(status.HTTP_404_NOT_FOUND, 'Email thread not found.')

            record, columns, _linked_ticket_title = list_email_record_details(
                seadb_api, project_uuid, connection_id, thread_id
            )
            record.pop('customer_id', None)
            visible_columns = [column for column in columns or [] if column.get('name') != 'customer_id']
            return Response({'record': record, 'columns': visible_columns})
        except Exception as e:
            logger.error('Failed to load portal email thread %s: %s', thread_id, e)
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, 'Internal Server Error')


class PortalEmailAttachmentView(APIView):
    authentication_classes = (TokenAuthentication, SessionAuthentication)
    permission_classes = (PortalEmailPermission,)
    throttle_classes = (UserRateThrottle,)

    def get(self, request, project_uuid, connection_id, thread_id, email_id, file_path):
        try:
            connection_id = int(connection_id)
            thread_id = int(thread_id)
            email_id = int(email_id)
        except (TypeError, ValueError):
            return api_error(status.HTTP_400_BAD_REQUEST, 'Email attachment id invalid.')

        connection = ProjectConnections.objects.filter(
            project_uuid=project_uuid,
            id=connection_id,
            type=ConnectionType.EMAIL.value,
            deleted=False,
        ).first()
        if not connection:
            return api_error(status.HTTP_404_NOT_FOUND, 'Email attachment not found.')

        customer = get_request_portal_customer(request, str(project_uuid))
        seadb_api = SeaDBAPI()
        thread_table = SchemaTables.THREAD.table_name(connection_id)
        email_table = SchemaTables.EMAIL.table_name(connection_id)
        try:
            thread_rows = seadb_api.query_rows(
                project_uuid,
                f"SELECT `_pk` FROM `{thread_table}` WHERE `_pk` = {thread_id} "
                f"AND `customer_id` = {int(customer.id)} AND (`deleted` = false OR `deleted` IS NULL)",
            ).get('results', [])
            email_rows = seadb_api.query_rows(
                project_uuid,
                f"SELECT `_pk` FROM `{email_table}` WHERE `_pk` = {email_id} "
                f"AND `thread_id` = {thread_id} AND (`deleted` = false OR `deleted` IS NULL)",
            ).get('results', [])
            if not thread_rows or not email_rows:
                return api_error(status.HTTP_404_NOT_FOUND, 'Email attachment not found.')
            if '/' in file_path or '\\' in file_path or file_path in ('.', '..'):
                return api_error(status.HTTP_404_NOT_FOUND, 'Email attachment not found.')

            authorized_file_path = f'{email_id}/{file_path}'
            file_metadata = get_connection_file_metadata(project_uuid, str(connection_id), authorized_file_path)
            file = get_connection_file(project_uuid, str(connection_id), authorized_file_path)
        except FileNotFound:
            return api_error(status.HTTP_404_NOT_FOUND, 'Email attachment not found.')
        except Exception as e:
            logger.error('Failed to load portal email attachment: %s', e)
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, 'Internal Server Error')

        etag = file_metadata.get('ETag')
        is_download = request.query_params.get('download') == '1'
        if etag and not is_download and is_safe_inline_attachment(file_path) and if_none_match_hit(request, etag):
            response = HttpResponseNotModified()
        else:
            response = get_attachment_file_response(file, file_path, force_download=is_download)
        response['Cache-Control'] = 'max-age=3600, private'
        if etag:
            response['ETag'] = etag
        return response


def _get_portal_email_export_context(request, project_uuid, connection_id, thread_id, email_id):
    connection = ProjectConnections.objects.filter(
        project_uuid=project_uuid,
        id=connection_id,
        type=ConnectionType.EMAIL.value,
        deleted=False,
    ).first()
    if not connection:
        return None, None, None

    customer = get_request_portal_customer(request, str(project_uuid))
    seadb_api = SeaDBAPI()
    thread_table = SchemaTables.THREAD.table_name(connection_id)
    email_table = SchemaTables.EMAIL.table_name(connection_id)
    thread_rows = seadb_api.query_rows(
        project_uuid,
        f"SELECT `_pk` FROM `{thread_table}` WHERE `_pk` = {thread_id} "
        f"AND `customer_id` = {int(customer.id)} AND (`deleted` = false OR `deleted` IS NULL)",
    ).get('results', [])
    if not thread_rows:
        return connection, customer, None

    email_rows = seadb_api.query_rows(
        project_uuid,
        f"SELECT `_pk`, `attachments` FROM `{email_table}` WHERE `_pk` = {email_id} "
        f"AND `thread_id` = {thread_id} AND (`deleted` = false OR `deleted` IS NULL)",
    ).get('results', [])
    if not email_rows:
        return connection, customer, None
    return connection, customer, email_rows[0]


class PortalEmailAttachmentsZipView(APIView):
    authentication_classes = (TokenAuthentication, SessionAuthentication)
    permission_classes = (PortalEmailPermission,)
    throttle_classes = (UserRateThrottle,)

    def post(self, request, project_uuid, connection_id, thread_id, email_id):
        try:
            connection_id, thread_id, email_id = map(int, (connection_id, thread_id, email_id))
            _connection, _customer, email = _get_portal_email_export_context(
                request, project_uuid, connection_id, thread_id, email_id
            )
            if not email:
                return api_error(status.HTTP_404_NOT_FOUND, 'Email not found.')
            if not email.get('attachments'):
                return api_error(status.HTTP_404_NOT_FOUND, 'attachments not exist')
            task_id = zip_email_attachments({
                'project_uuid': str(project_uuid),
                'connection_id': str(connection_id),
                'pk': email_id,
            })
            cache.set(
                f'portal_email_zip_task:{task_id}',
                {
                    'project_uuid': str(project_uuid),
                    'customer_id': _customer.id,
                    'connection_id': connection_id,
                    'thread_id': thread_id,
                    'email_id': email_id,
                },
                3600,
            )
            return Response({'task_id': task_id})
        except (TypeError, ValueError):
            return api_error(status.HTTP_400_BAD_REQUEST, 'Email attachment id invalid.')
        except Exception as e:
            logger.exception('Failed to start Portal email attachment ZIP task: %s', e)
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, 'Internal Server Error')


class PortalEmailAttachmentsZipStatusView(APIView):
    authentication_classes = (TokenAuthentication, SessionAuthentication)
    permission_classes = (PortalEmailPermission,)
    throttle_classes = (UserRateThrottle,)

    def get(self, request, project_uuid, connection_id, thread_id, email_id):
        try:
            task_id = request.query_params.get('task_id', '')
            task_context = cache.get(f'portal_email_zip_task:{task_id}') if task_id else None
            if not task_context or task_context['project_uuid'] != str(project_uuid):
                return api_error(status.HTTP_404_NOT_FOUND, 'task_id not found.')

            connection_id, thread_id, email_id = map(int, (connection_id, thread_id, email_id))
            expected_context = (connection_id, thread_id, email_id)
            actual_context = tuple(task_context[key] for key in ('connection_id', 'thread_id', 'email_id'))
            if expected_context != actual_context:
                return api_error(status.HTTP_404_NOT_FOUND, 'task_id not found.')

            customer = get_request_portal_customer(request, str(project_uuid))
            if not customer or customer.id != task_context['customer_id']:
                return api_error(status.HTTP_404_NOT_FOUND, 'task_id not found.')

            _connection, customer, email = _get_portal_email_export_context(
                request, project_uuid, connection_id, thread_id, email_id
            )
            if not email or customer.id != task_context['customer_id']:
                return api_error(status.HTTP_404_NOT_FOUND, 'Email not found.')

            response = query_io_task_status(task_id)
            try:
                result = response.json()
            except Exception:
                return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, 'Internal Server Error')
            if response.status_code >= 400:
                return api_error(response.status_code, result.get('error_msg'))
            if result.get('is_finished') and result.get('success') is False:
                return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, result.get('error_msg') or 'Failed to create email attachment ZIP.')
            return Response(result)
        except (TypeError, ValueError):
            return api_error(status.HTTP_400_BAD_REQUEST, 'Email attachment id invalid.')
        except Exception as e:
            logger.exception('Failed to query Portal email attachment ZIP task: %s', e)
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, 'Internal Server Error')


class PortalEmailAttachmentsZipDownloadView(APIView):
    authentication_classes = (TokenAuthentication, SessionAuthentication)
    permission_classes = (PortalEmailPermission,)
    throttle_classes = (UserRateThrottle,)

    def get(self, request, project_uuid, connection_id, thread_id, email_id):
        try:
            connection_id, thread_id, email_id = map(int, (connection_id, thread_id, email_id))
            _connection, _customer, email = _get_portal_email_export_context(
                request, project_uuid, connection_id, thread_id, email_id
            )
            if not email or not email.get('attachments'):
                return api_error(status.HTTP_404_NOT_FOUND, 'Email attachments not found.')

            normalized_project_uuid = uuid_str_to_32_chars(project_uuid)
            local_zip_path = os.path.join(
                EMAIL_ATTACHMENT_TEMP_DIR,
                normalized_project_uuid,
                str(connection_id),
                str(email_id),
                EMAIL_ATTACHMENTS_ZIP_NAME,
            )
            if not os.path.isfile(local_zip_path):
                return api_error(status.HTTP_404_NOT_FOUND, 'File not exist.')

            etag, last_modified_time = gen_file_etag_and_modified_time(local_zip_path)
            if if_none_match_hit(request, etag):
                response = HttpResponseNotModified()
                response['Cache-Control'] = 'max-age=3600, private'
                return response

            response = FileResponse(
                open(local_zip_path, 'rb'),
                content_type='application/zip',
                as_attachment=True,
                filename=EMAIL_ATTACHMENTS_ZIP_NAME,
            )
            response['Cache-Control'] = 'max-age=3600, private'
            response['ETag'] = etag
            response['Last-Modified'] = formatdate(int(last_modified_time), usegmt=True)
            return response
        except (TypeError, ValueError):
            return api_error(status.HTTP_400_BAD_REQUEST, 'Email attachment id invalid.')
        except Exception as e:
            logger.exception('Failed to download Portal email attachment ZIP: %s', e)
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, 'Internal Server Error')


class PortalTeamIssuesView(APIView):
    authentication_classes = (TokenAuthentication, SessionAuthentication)
    permission_classes = (PortalIssuePermission,)
    throttle_classes = (UserRateThrottle,)

    def post(self, request, project_uuid):
        view_id = request.POST.get('view_id', 'open')
        start = request.POST.get('start', 0)
        limit = request.POST.get('limit', 1000)
        view_config = request.POST.get('config', '{}')

        try:
            start = int(start)
            limit = int(limit)
            view_config = json.loads(view_config)
        except (TypeError, ValueError, json.JSONDecodeError):
            return api_error(status.HTTP_400_BAD_REQUEST, 'params invalid.')
        if not isinstance(view_config, dict):
            return api_error(status.HTTP_400_BAD_REQUEST, 'config invalid.')
        if start < 0 or limit < 0:
            return api_error(status.HTTP_400_BAD_REQUEST, 'pagination invalid.')

        project = Projects.objects.get_project_by_uuid(project_uuid)
        if not project:
            return api_error(status.HTTP_404_NOT_FOUND, 'Project not found.')

        portal_issue_state = view_id if view_id in ('open', 'closed') else 'open'
        external_user = get_request_external_user(request, project_uuid)
        if not external_user:
            return api_error(status.HTTP_403_FORBIDDEN, 'Permission denied.')
        customer = get_request_portal_customer(request, project_uuid)
        if not customer:
            return api_error(status.HTTP_403_FORBIDDEN, 'Permission denied.')
        basic_filters = view_config.get('basic_filters', [])
        if not isinstance(basic_filters, list):
            return api_error(status.HTTP_400_BAD_REQUEST, 'config invalid.')
        basic_filters.extend([
            {
                'column_name': 'customer_id',
                'filter_predicate': 'equal',
                'filter_term': customer.id,
            },
            {
                'column_name': 'state',
                'filter_predicate': 'is',
                'filter_term': '0001' if portal_issue_state == 'open' else '0002',
            },
        ])
        view_config['basic_filters'] = basic_filters
        if not view_config.get('sorts'):
            view_config['sorts'] = [{'column_name': 'created_time', 'sort_type': 'down'}]

        try:
            issues, columns = list_portal_issues_view_records(
                SeaDBAPI(), project_uuid, view_config, request.user.username, start, limit
            )
            columns = strip_portal_issue_internal_columns(issues, columns)
        except SQLGeneratorOptionInvalidError as e:
            logger.error(e)
            return Response({
                'records': [],
                'columns': getattr(e, 'columns', []),
                'error_msg': _('There are errors with the filters. Please correct them.'),
            })
        except Exception as e:
            logger.error(e)
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, 'Internal Server Error')
        return Response({'records': issues, 'columns': columns})


class PortalIssueView(APIView):
    authentication_classes = (TokenAuthentication, SessionAuthentication)
    permission_classes = (PortalIssuePermission,)
    throttle_classes = (UserRateThrottle,)

    def get(self, request, project_uuid, issue_id):
        project = Projects.objects.get_project_by_uuid(project_uuid)
        if not project:
            error_msg = 'Project not found.'
            return api_error(status.HTTP_404_NOT_FOUND, error_msg)

        try:
            seadb_api = SeaDBAPI()
            access_issue, _metadata = get_portal_issue(seadb_api, project_uuid, issue_id)
            if not access_issue or not can_access_portal_issue(request, project, access_issue):
                return api_error(status.HTTP_404_NOT_FOUND, 'Issue not found.')
            issue, columns, linked_ticket_title = list_portal_issue_comments_records(seadb_api, project_uuid, issue_id)
            if not issue:
                error_msg = 'Issue not found.'
                return api_error(status.HTTP_404_NOT_FOUND, error_msg)
            convert_select_field_names_to_option_ids(columns, issue)
            if not is_project_user(request, project):
                columns = strip_portal_issue_internal_columns([issue], columns)
        except Exception as e:
            logger.error(e)
            error_msg = 'Internal Server Error'
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, error_msg)

        return Response({'issue': issue, 'columns': columns, 'linked_ticket_title': linked_ticket_title})


    def put(self, request, project_uuid, issue_id):
        """
        Permission:
        1. creator
        2. group member
        """
        # argument check
        title = request.data.get('title')
        username = request.user.username
        content = None
        file_urls = None
        content_dict = request.data.get('content')
        if content_dict:
            try:
                content_dict = json.loads(content_dict)
            except:
                error_msg = 'content invalid.'
                return api_error(status.HTTP_400_BAD_REQUEST, error_msg)
            if not isinstance(content_dict, dict):
                error_msg = 'content invalid.'
                return api_error(status.HTTP_400_BAD_REQUEST, error_msg)
            content = content_dict.get('text')
            if not content:
                error_msg = 'content invalid.'
                return api_error(status.HTTP_400_BAD_REQUEST, error_msg)
            file_urls = content_dict.get('images')
            if file_urls and not isinstance(file_urls, list):
                error_msg = 'content invalid.'
                return api_error(status.HTTP_400_BAD_REQUEST, error_msg)
        # resource check
        project = Projects.objects.get_project_by_uuid(project_uuid)
        if not project:
            error_msg = 'Project not found.'
            return api_error(status.HTTP_404_NOT_FOUND, error_msg)
        workspace = project.workspace

        seadb_api = SeaDBAPI()
        issue, metadata = get_portal_issue(seadb_api, project_uuid, issue_id)
        if not issue or not can_access_portal_issue(request, project, issue):
            error_msg = 'Issue not found.'
            return api_error(status.HTTP_404_NOT_FOUND, error_msg)

        readonly_fields = {'type', 'priority', 'tags', 'state', 'substate', 'linked_ticket'}
        is_portal_request = (
            getattr(settings, 'IS_PORTAL_MODE', False)
            or getattr(request, 'portal_domain', None)
            or get_request_external_user(request, project_uuid)
            or get_portal_preview_username(request, project_uuid)
        )
        if is_portal_request and readonly_fields.intersection(request.data):
            return api_error(status.HTTP_403_FORBIDDEN, 'Permission denied.')

        # permission check
        if not check_portal_issue_permission(username, workspace.owner, issue):
            error_msg = 'Permission denied.'
            return api_error(status.HTTP_403_FORBIDDEN, error_msg)
        issue_state_name = request.data.get('state')

        is_update_type = 'type' in request.data
        type_name = request.data.get('type') or None

        is_update_priority = 'priority' in request.data
        priority = request.data.get('priority')
        if is_update_priority:
            if not priority:
                priority = 0
            try:
                priority = int(priority)
            except:
                error_msg = 'priority invalid.'
                return api_error(status.HTTP_400_BAD_REQUEST, error_msg)
            if priority < 0:
                priority = 0
            elif priority > 5:
                priority = 5

        is_update_tags = 'tags' in request.data
        tags = request.data.get('tags')
        if is_update_tags and tags is not None:
            tags = tags if tags else '[]'
            try:
                tags = json.loads(tags)
            except:
                error_msg = 'tags invalid.'
                return api_error(status.HTTP_400_BAD_REQUEST, error_msg)
            if not isinstance(tags, list):
                error_msg = 'tags invalid.'
                return api_error(status.HTTP_400_BAD_REQUEST, error_msg)
        is_update_substate = 'substate' in request.data
        substate_option_name = request.data.get('substate') or None

        is_update_linked_ticket = 'linked_ticket' in request.data
        linked_ticket = request.data.get('linked_ticket')
        if is_update_linked_ticket and linked_ticket:
            try:
                linked_ticket = int(linked_ticket)
            except (ValueError, TypeError):
                error_msg = 'linked_ticket invalid.'
                return api_error(status.HTTP_400_BAD_REQUEST, error_msg)

        # upload files
        if file_urls:
            try:
                new_file_urls_dict = upload_portal_files(
                    project_uuid, file_urls, username, 'portal-issues', int(issue.get('_pk')),
                    owner_id=get_portal_tmp_upload_owner_id(request, project_uuid),
                )
                content = replace_file_url_in_content(content, new_file_urls_dict)
            except Exception as e:
                logger.error(e)
                error_msg = 'Upload files failed.'
                return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, error_msg)

        # main
        try:
            update_row = {}
            if title:
                update_row[SchemaTables.PORTAL_ISSUES.column.title.name] = title
            if content:
                update_row[SchemaTables.PORTAL_ISSUES.column.content.name] = content
            if is_update_type:
                update_row[SchemaTables.PORTAL_ISSUES.column.type.name] = type_name
            if is_update_substate:
                update_row[SchemaTables.PORTAL_ISSUES.column.substate.name] = substate_option_name
            if is_update_tags:
                update_row[SchemaTables.PORTAL_ISSUES.column.tags.name] = tags
            if is_update_priority:
                update_row[SchemaTables.PORTAL_ISSUES.column.priority.name] = priority
            now_datetime = datetime.datetime.now(datetime.UTC).isoformat()
            if issue_state_name or issue_state_name == '':
                issue_state_name = issue_state_name.lower()
                update_row[SchemaTables.PORTAL_ISSUES.column.state.name] = issue_state_name
                if issue_state_name == 'closed':
                    update_row[SchemaTables.PORTAL_ISSUES.column.closed_time.name] = now_datetime
                elif issue_state_name == 'open':
                    update_row[SchemaTables.PORTAL_ISSUES.column.closed_time.name] = ''

            # Handle linked_ticket (link/unlink portal issue to/from a ticket)
            if is_update_linked_ticket:
                current_linked_ticket = issue.get('linked_ticket')
                if linked_ticket:
                    if current_linked_ticket and int(current_linked_ticket) != linked_ticket:
                        error_msg = 'This portal issue is already linked to a ticket.'
                        return api_error(status.HTTP_400_BAD_REQUEST, error_msg)
                    if not current_linked_ticket:
                        ticket, metadata = get_ticket(seadb_api, project_uuid, linked_ticket)
                        if not ticket:
                            error_msg = 'Ticket not found.'
                            return api_error(status.HTTP_404_NOT_FOUND, error_msg)
                        update_row['linked_ticket'] = linked_ticket
                        # Update ticket's linked_connection_records
                        old_value = ticket.get('linked_connection_records', []) or []
                        portal_key = f'portal_{issue.get("_pk")}'
                        if portal_key not in old_value:
                            new_value = old_value + [portal_key]
                            seadb_api.update_rows(project_uuid, TABLE_TICKETS, [{
                                'pk': ticket.get('_pk'),
                                'row': {'linked_connection_records': new_value}
                            }])
                else:
                    # Unlink portal issue from ticket
                    if current_linked_ticket:
                        update_row['linked_ticket'] = None
                        ticket, metadata = get_ticket(seadb_api, project_uuid, int(current_linked_ticket))
                        if ticket:
                            old_value = ticket.get('linked_connection_records', []) or []
                            portal_key = f'portal_{issue.get("_pk")}'
                            if portal_key in old_value:
                                new_value = [v for v in old_value if v != portal_key]
                                seadb_api.update_rows(project_uuid, TABLE_TICKETS, [{
                                    'pk': ticket.get('_pk'),
                                    'row': {'linked_connection_records': new_value}
                                }])
                    else:
                        update_row['linked_ticket'] = None

            update_row[SchemaTables.PORTAL_ISSUES.column.modified_time.name] = now_datetime
            update_rows = [
                {
                    'pk': issue.get('_pk'),
                    'row': update_row
                }
            ]
            seadb_api.update_rows(project_uuid, SchemaTables.PORTAL_ISSUES.table_name(), update_rows)
        except Exception as e:
            logger.error(e)
            error_msg = 'Internal Server Error'
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, error_msg)

        send_portal_issue_update_msg(project_uuid, updated=1)
        return Response({'row': update_row})

    def delete(self, request, project_uuid, issue_id):
        """
        Soft delete a portal issue.
        Permission:
        1. group member
        """
        # resource check
        project = Projects.objects.get_project_by_uuid(project_uuid)
        if not project:
            error_msg = 'Project not found.'
            return api_error(status.HTTP_404_NOT_FOUND, error_msg)

        if not check_project_permission(request.user.username, project.workspace.owner):
            return api_error(status.HTTP_403_FORBIDDEN, 'Permission denied.')

        try:
            seadb_api = SeaDBAPI()
            issue, metadata = get_portal_issue(seadb_api, project_uuid, issue_id)
            if not issue or not can_access_portal_issue(request, project, issue):
                error_msg = 'Issue not found.'
                return api_error(status.HTTP_404_NOT_FOUND, error_msg)
            update_row = {
                'pk': issue.get('_pk'),
                'row': {
                    'deleted': True,
                    'modified_time': datetime.datetime.now(datetime.UTC).isoformat(),
                }
            }
            seadb_api.update_rows(project_uuid, SchemaTables.PORTAL_ISSUES.table_name(), [update_row])
        except Exception as e:
            logger.error(e)
            error_msg = 'Internal Server Error'
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, error_msg)

        send_portal_issue_update_msg(project_uuid, deleted=1)
        return Response({'success': True})


class PortalIssueCommentsView(APIView):
    authentication_classes = (TokenAuthentication, SessionAuthentication)
    permission_classes = (PortalIssuePermission, )
    throttle_classes = (UserRateThrottle,)

    def get(self, request, project_uuid, issue_id):
        # argument check
        try:
            current_page = int(request.GET.get('page', '2'))
            per_page = int(request.GET.get('per_page', '25'))
        except ValueError:
            current_page = 2
            per_page = 25

        start = (current_page - 1) * per_page
        end = start + per_page

        project = Projects.objects.get_project_by_uuid(project_uuid)
        if not project:
            return api_error(status.HTTP_404_NOT_FOUND, 'Project not found.')

        try:
            seadb_api = SeaDBAPI()
            portal_issue, metadata = get_portal_issue(seadb_api, project_uuid, issue_id)
            if not portal_issue or not can_access_portal_issue(request, project, portal_issue):
                error_msg = 'Issue not found.'
                return api_error(status.HTTP_404_NOT_FOUND, error_msg)
            comments = get_portal_issue_comments(seadb_api, project_uuid, issue_id, start, end)
        except Exception as e:
            logger.error(e)
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, 'Internal Server Error')

        return Response({'comments': comments})

    def post(self, request, project_uuid, issue_id):
        # argument check
        content_dict = request.POST.get('content')
        if not content_dict:
            error_msg = 'content invalid.'
            return api_error(status.HTTP_400_BAD_REQUEST, error_msg)
        try:
            content_dict = json.loads(content_dict)
        except:
            error_msg = 'content invalid.'
            return api_error(status.HTTP_400_BAD_REQUEST, error_msg)
        if not isinstance(content_dict, dict):
            error_msg = 'content invalid.'
            return api_error(status.HTTP_400_BAD_REQUEST, error_msg)
        content = content_dict.get('text')
        if not content:
            error_msg = 'content invalid.'
            return api_error(status.HTTP_400_BAD_REQUEST, error_msg)
        file_urls = content_dict.get('images')
        if file_urls and not isinstance(file_urls, list):
            error_msg = 'content invalid.'
            return api_error(status.HTTP_400_BAD_REQUEST, error_msg)
        link_urls = content_dict.get('links')
        if link_urls and isinstance(link_urls, list):
            file_urls = (file_urls or []) + link_urls

        project = Projects.objects.get_project_by_uuid(project_uuid)
        if not project:
            return api_error(status.HTTP_404_NOT_FOUND, 'Project not found.')

        username = request.user.username
        try:
            seadb_api = SeaDBAPI()
            issue, metadata = get_portal_issue(seadb_api, project_uuid, issue_id)
            if not issue or not can_access_portal_issue(request, project, issue):
                return api_error(status.HTTP_404_NOT_FOUND, 'Issue not found.')
        except Exception as e:
            logger.error(e)
            error_msg = 'Internal Server Error'
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, error_msg)
        
        if not check_portal_issue_comment_creation_interval(seadb_api, project_uuid, username, issue.get('_pk')):
            error_msg = 'Cannot be created again within 30 seconds.'
            return api_error(status.HTTP_429_TOO_MANY_REQUESTS, error_msg)

        # upload files
        if file_urls:
            try:
                new_file_urls_dict = upload_portal_files(
                    project_uuid, file_urls, username, 'portal-issues', int(issue.get('_pk')),
                    owner_id=get_portal_tmp_upload_owner_id(request, project_uuid),
                )
                content = replace_file_url_in_content(content, new_file_urls_dict)
            except Exception as e:
                logger.error(e)
                error_msg = 'Upload files failed.'
                return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, error_msg)

        # main
        try:
            now_datetime = datetime.datetime.now(datetime.UTC).isoformat()
            row = {
                SchemaTables.PORTAL_ISSUE_COMMENTS.column.issue_id.name: issue.get('_pk'),
                SchemaTables.PORTAL_ISSUE_COMMENTS.column.creator.name: username,
                SchemaTables.PORTAL_ISSUE_COMMENTS.column.content.name: content,
                SchemaTables.PORTAL_ISSUE_COMMENTS.column.created_time.name: now_datetime,
                SchemaTables.PORTAL_ISSUE_COMMENTS.column.modified_time.name: now_datetime,
                SchemaTables.PORTAL_ISSUE_COMMENTS.column.deleted.name: False,
                SchemaTables.PORTAL_ISSUE_COMMENTS.column.via_agent.name: False,
            }
            portal_issue_comment_table_name = SchemaTables.PORTAL_ISSUE_COMMENTS.table_name()
            res = seadb_api.insert_rows(project_uuid, portal_issue_comment_table_name, [row])
            pks = res.get('pks', [])
            if len(pks) != 1:
                error_msg = 'Internal Server Error'
                return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, error_msg)
            pk = pks[0]
            row.update({'_pk': pk})
            issue_comments_count = seadb_api.query_rows(project_uuid, f"SELECT COUNT(*) as count FROM `{portal_issue_comment_table_name}` WHERE `issue_id` = {issue.get('_pk')} AND `deleted` = False").get('results')[0].get('count')
            update_issue = {
                'pk': issue.get('_pk'),
                'row': {
                    'comment_count': issue_comments_count,
                    'modified_time': now_datetime,
                    },
                }
            seadb_api.update_rows(project_uuid, SchemaTables.PORTAL_ISSUES.table_name(), [update_issue])
        except Exception as e:
            logger.error(e)
            error_msg = 'Internal Server Error'
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, error_msg)

        send_portal_issue_data_update_msg(
            project_uuid,
            issue.get('_pk'),
            event={
                'type': DataEventType.PORTAL_ISSUE_COMMENT_ADDED.value,
                'new_value': row,
            },
        )
        send_portal_issue_reply_notification(project, issue, username)
        return Response({'comment': row}, status=status.HTTP_201_CREATED)


class PortalIssueCommentView(APIView):
    authentication_classes = (TokenAuthentication, SessionAuthentication)
    permission_classes = (PortalIssuePermission,)
    throttle_classes = (UserRateThrottle,)

    def put(self, request, project_uuid, issue_id, comment_id):
        # argument check
        content_dict = request.data.get('content')
        if not content_dict:
            error_msg = 'content invalid.'
            return api_error(status.HTTP_400_BAD_REQUEST, error_msg)
        try:
            content_dict = json.loads(content_dict)
        except:
            error_msg = 'content invalid.'
            return api_error(status.HTTP_400_BAD_REQUEST, error_msg)
        if not isinstance(content_dict, dict):
            error_msg = 'content invalid.'
            return api_error(status.HTTP_400_BAD_REQUEST, error_msg)
        content = content_dict.get('text')
        if not content:
            error_msg = 'content invalid.'
            return api_error(status.HTTP_400_BAD_REQUEST, error_msg)
        file_urls = content_dict.get('images')
        if file_urls and not isinstance(file_urls, list):
            error_msg = 'content invalid.'
            return api_error(status.HTTP_400_BAD_REQUEST, error_msg)
        link_urls = content_dict.get('links')
        if link_urls and isinstance(link_urls, list):
            file_urls = (file_urls or []) + link_urls

        # resource check
        project = Projects.objects.get_project_by_uuid(project_uuid)
        if not project:
            error_msg = 'Project not found.'
            return api_error(status.HTTP_404_NOT_FOUND, error_msg)
        workspace = project.workspace
        username = request.user.username

        try:
            seadb_api = SeaDBAPI()
            issue, metadata = get_portal_issue(seadb_api, project_uuid, issue_id)
            if not issue or not can_access_portal_issue(request, project, issue):
                error_msg = 'Issue not found.'
                return api_error(status.HTTP_404_NOT_FOUND, error_msg)

            comment_data = get_portal_issue_comment_by_pk(seadb_api, project_uuid, issue.get('_pk'), comment_id)
            if not comment_data:
                error_msg = 'Comment not found.'
                return api_error(status.HTTP_404_NOT_FOUND, error_msg)
            
            # permission check
            if not check_comment_permission(username, workspace.owner, comment_data):
                error_msg = 'Permission denied.'
                return api_error(status.HTTP_403_FORBIDDEN, error_msg)
        except Exception as e:
            logger.error(e)
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, 'Internal Server Error')
        

        modified_time = comment_data.get('modified_time')
        modified_time = datetime.datetime.fromisoformat(modified_time)
        if modified_time > timezone.now() - relativedelta(seconds=10):
            error_msg = 'Cannot be updated again within 10 seconds.'
            return api_error(status.HTTP_429_TOO_MANY_REQUESTS, error_msg)

         # upload files
        if file_urls:
            try:
                new_file_urls_dict = upload_portal_files(
                    project_uuid, file_urls, username, 'portal-issues', int(issue.get('_pk')),
                    owner_id=get_portal_tmp_upload_owner_id(request, project_uuid),
                )
                content = replace_file_url_in_content(content, new_file_urls_dict)
            except Exception as e:
                logger.error(e)
                error_msg = 'Upload files failed.'
                return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, error_msg)
        
        # main
        comment_data['content'] = content
        comment_data['modified_time'] = datetime.datetime.now(datetime.UTC).isoformat()
        try:
            issue_comment_update = {
                'pk': comment_data.get('_pk'),
                'row': {
                    'content': comment_data.get('content'),
                    'modified_time': comment_data.get('modified_time'),
                },
            }
            seadb_api.update_rows(project_uuid, SchemaTables.PORTAL_ISSUE_COMMENTS.table_name(), [issue_comment_update])
        except Exception as e:
            logger.error(e)
            error_msg = 'Internal Server Error'
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, error_msg)

        try:
            update_row = {
                'modified_time': datetime.datetime.now(datetime.UTC).isoformat(),
            }
            issue_update = {
                'pk': issue.get('_pk'),
                'row': update_row,
            }
            seadb_api.update_rows(project_uuid, SchemaTables.PORTAL_ISSUES.table_name(), [issue_update])
        except Exception as e:
            logger.error(e)

        return Response({'comment': comment_data})

    def delete(self, request, project_uuid, issue_id, comment_id):
        project = Projects.objects.get_project_by_uuid(project_uuid)
        if not project:
            return api_error(status.HTTP_404_NOT_FOUND, 'Project not found.')

        workspace = project.workspace
        username = request.user.username
        try:
            seadb_api = SeaDBAPI()
            issue, metadata = get_portal_issue(seadb_api, project_uuid, issue_id)
            if not issue or not can_access_portal_issue(request, project, issue):
                error_msg = 'Issue not found.'
                return api_error(status.HTTP_404_NOT_FOUND, error_msg)

            issue_comment_data = get_portal_issue_comment_by_pk(seadb_api, project_uuid, issue_id, comment_id)
            if not issue_comment_data:
                error_msg = 'Comment not found.'
                return api_error(status.HTTP_404_NOT_FOUND, error_msg)
        except Exception as e:
            logger.error(e)
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, 'Internal Server Error')

        # permission check
        if not check_comment_permission(username, workspace.owner, issue_comment_data):
            error_msg = 'Permission denied.'
            return api_error(status.HTTP_403_FORBIDDEN, error_msg)

        try:
            now_datetime = datetime.datetime.now(datetime.UTC).isoformat()
            update_issue_comment = {
                'pk': issue_comment_data.get('_pk'),
                'row': {
                    'deleted': True,
                    'modified_time': now_datetime,
                },
            }
            seadb_api.update_rows(project_uuid, SchemaTables.PORTAL_ISSUE_COMMENTS.table_name(), [update_issue_comment])

            update_issue = {
                'pk': issue.get('_pk'),
                'row': {
                    'modified_time': now_datetime,
                }
            }
            seadb_api.update_rows(project_uuid, SchemaTables.PORTAL_ISSUES.table_name(), [update_issue])
        except Exception as e:
            logger.error(e)
            error_msg = 'Internal Server Error'
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, error_msg)

        return Response({'success': True})


class PortalTagsView(APIView):
    authentication_classes = (TokenAuthentication, SessionAuthentication)
    permission_classes = (PortalAnonymousAccessPermission,)
    throttle_classes = (UserRateThrottle,)

    def get(self, request, project_uuid):
        start = request.GET.get('start', 0)
        limit = request.GET.get('limit', 1000)

        try:
            start = int(start)
            limit = int(limit)
        except:
            start = 0
            limit = 1000

        if start < 0:
            error_msg = 'start invalid'
            return api_error(status.HTTP_400_BAD_REQUEST, error_msg)

        if limit < 0:
            error_msg = 'limit invalid'
            return api_error(status.HTTP_400_BAD_REQUEST, error_msg)

        try:
            seadb_api = SeaDBAPI()
            table_name = SchemaTables.TAG.table_name()
            sql = "SELECT `_pk`, `name`, `color`, `text_color`, `description` " \
                f"FROM `{table_name}` LIMIT {start}, {limit}"
            res = seadb_api.query_rows(project_uuid, sql, convert_keys=False)
        except Exception as e:
            logger.error(e)
            error_msg = 'Internal Server Error'
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, error_msg)

        return Response({'columns': res.get('metadata'), 'tags': res.get('results')})


class PortalKnowledgeBaseViewsView(APIView):
    authentication_classes = (TokenAuthentication, SessionAuthentication)
    permission_classes = (PortalKnowledgeBasePermission,)
    throttle_classes = (UserRateThrottle,)

    def get(self, request, project_uuid):
        try:
            views = KnowledgeBaseViews.objects.list_views(project_uuid)
        except Exception as e:
            logger.error(e)
            error_msg = 'Internal Server Error'
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, error_msg)

        return Response(views)


class PortalKnowledgeBaseRecordsView(APIView):
    authentication_classes = (TokenAuthentication, SessionAuthentication)
    permission_classes = (PortalKnowledgeBasePermission,)
    throttle_classes = (UserRateThrottle,)

    def get(self, request, project_uuid):
        view_id = request.GET.get('view_id')
        start = request.GET.get('start', 0)
        limit = request.GET.get('limit', 1000)
        try:
            start = int(start)
            limit = int(limit)
        except Exception:
            start = 0
            limit = 1000
        if not view_id:
            error_msg = 'view_id is invalid.'
            return api_error(status.HTTP_400_BAD_REQUEST, error_msg)
        
        username = request.user.username if request.user.is_authenticated else ''
        try:
            seadb_api = SeaDBAPI()
            view = KnowledgeBaseViews.objects.get_view(project_uuid, view_id)
            records, columns = list_knowledge_base_records(seadb_api, project_uuid, view, start, limit, username)
        except SQLGeneratorOptionInvalidError as e:
            logger.error(e)
            error_msg = _('There are errors with the filters. Please correct them.')
            return Response({'records': [], 'columns': getattr(e, 'columns', []), 'error_msg': error_msg})
        except Exception as e:
            logger.error(e)
            error_msg = 'Internal Server Error'
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, error_msg)

        records = [_serialize_portal_kb_record(project_uuid, record) for record in records]
        return Response({'records': records, 'columns': columns})


class PortalKnowledgeBaseFeaturedArticlesView(APIView):
    authentication_classes = (TokenAuthentication, SessionAuthentication)
    permission_classes = (PortalKnowledgeBasePermission,)
    throttle_classes = (UserRateThrottle,)

    def get(self, request, project_uuid):
        project = request.project
        start = request.GET.get('start', 0)
        limit = request.GET.get('limit', 100)
        try:
            start = int(start)
            limit = int(limit)
        except Exception:
            start = 0
            limit = 100

        if start < 0:
            return api_error(status.HTTP_400_BAD_REQUEST, 'start invalid')
        if limit < 0:
            return api_error(status.HTTP_400_BAD_REQUEST, 'limit invalid')

        try:
            query_fields = ', '.join(KNOWLEDGE_BASE_DISPLAY_ALL_COLUMNS)
            table_name = SchemaTables.KNOWLEDGE_BASE.table_name()
            sql = (
                f"SELECT {query_fields} FROM `{table_name}` "
                f"WHERE `featured` = True AND (`deleted` = False OR `deleted` IS NULL) "
                f"LIMIT {limit} OFFSET {start}"
            )
            seadb_api = SeaDBAPI()
            res = seadb_api.query_rows(project_uuid, sql, convert_keys=False)
        except Exception as e:
            logger.error(e)
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, 'Internal Server Error')

        records = [_serialize_portal_kb_record(project_uuid, record) for record in res.get('results', [])]
        return Response({'records': records, 'columns': res.get('metadata') or []})


class PortalKnowledgeBaseRecordView(APIView):
    authentication_classes = (TokenAuthentication, SessionAuthentication)
    permission_classes = (PortalKnowledgeBasePermission,)
    throttle_classes = (UserRateThrottle,)

    def get(self, request, project_uuid, knowledge_id):
        try:
            seadb_api = SeaDBAPI()
            record, columns = get_knowledge_base_record_by_pk(seadb_api, project_uuid, knowledge_id)
        except Exception as e:
            logger.error(e)
            error_msg = 'Internal Server Error'
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, error_msg)

        if not record:
            error_msg = 'Knowledge base record not found.'
            return api_error(status.HTTP_404_NOT_FOUND, error_msg)

        return Response({'record': _serialize_portal_kb_record(project_uuid, record)})


class PortalUserListView(APIView):
    authentication_classes = (TokenAuthentication, SessionAuthentication)
    permission_classes = (PortalIssuePermission,)
    throttle_classes = (UserRateThrottle,)

    def post(self, request, project_uuid):
        user_id_list = request.data.get('user_id_list')
        if not isinstance(user_id_list, list):
            error_msg = 'user_id_list invalid.'
            return api_error(status.HTTP_400_BAD_REQUEST, error_msg)

        project = getattr(request, 'project', None)
        if not project or str(project.uuid) != str(project_uuid):
            return api_error(status.HTTP_404_NOT_FOUND, 'Project not found.')

        is_authenticated = bool(getattr(request.user, 'is_authenticated', False))

        ext_username = request.session.get('portal_external_username')
        ext_project_uuid = request.session.get('portal_external_project_uuid')
        is_external = False
        if ext_username and ext_project_uuid == project_uuid:
            is_external = ProjectExternalUser.objects.filter(
                project_uuid=project_uuid, username=ext_username, activated=True
            ).exists()

        if not is_authenticated and not is_external and not _is_portal_preview_user(request, project_uuid):
            return Response({'user_list': []})

        candidate_usernames = {
            user_id for user_id in user_id_list if isinstance(user_id, str)
        }
        workspace_owner = project.workspace.owner
        if '@seafile_group' in workspace_owner:
            try:
                group_id = int(workspace_owner.split('@', 1)[0])
            except ValueError:
                project_usernames = set()
            else:
                project_usernames = set(GroupUser.objects.filter(
                    group_id=group_id,
                    user_name__in=candidate_usernames,
                ).values_list('user_name', flat=True))
        else:
            project_usernames = candidate_usernames.intersection({workspace_owner})

        external_user = get_request_external_user(request, str(project_uuid))
        project_external_user_query = ProjectExternalUser.objects.filter(
            project_uuid=project_uuid,
            activated=True,
            username__in=candidate_usernames,
        )
        if external_user:
            customer = get_request_portal_customer(request, str(project_uuid))
            if customer:
                project_external_user_query = project_external_user_query.filter(customer_id=customer.id)
            else:
                project_external_user_query = project_external_user_query.none()
        project_external_users = {
            item.username: item for item in project_external_user_query
        }
        user_list = []
        for user_id in user_id_list:
            if not isinstance(user_id, str):
                continue
            external_user = project_external_users.get(user_id)
            if external_user:
                user_list.append({
                    'email': user_id,
                    'name': external_user.name or external_user.email.split('@', 1)[0],
                    'avatar_url': get_default_avatar_url(),
                })
                continue

            if user_id in project_usernames:
                user_info = get_user_common_info(user_id, include_contact_email=False)
            else:
                user_info = {
                    'email': user_id,
                    'name': user_id.split('@', 1)[0],
                    'avatar_url': get_default_avatar_url(),
                }
            user_list.append(user_info)

        return Response({'user_list': user_list})

class PortalIssueMetadataView(APIView):
    authentication_classes = (TokenAuthentication, SessionAuthentication)
    permission_classes = (PortalAnonymousAccessPermission,)
    throttle_classes = (UserRateThrottle,)

    def get(self, request, project_uuid):
        project = Projects.objects.get_project_by_uuid(project_uuid)
        if not project:
            return api_error(status.HTTP_404_NOT_FOUND, 'Project not found.')
        seadb_api = SeaDBAPI()
        try:
            portal_issues_table_name = SchemaTables.PORTAL_ISSUES.table_name()
            base_metadata = seadb_api.get_base_metadata(project_uuid)
            portal_issue_meta = get_current_table_metadata(base_metadata.get('tables'), portal_issues_table_name)
            portal_issue_column_name_to_return_name = {
                SchemaTables.PORTAL_ISSUES.column.substate.name: 'substates',
                SchemaTables.PORTAL_ISSUES.column.type.name: 'types',
                SchemaTables.PORTAL_ISSUES.column.state.name: 'states'
            }
            select_option_metadata = {}
            for column in portal_issue_meta.get('columns'):
                column_name = column.get('name')
                return_name = portal_issue_column_name_to_return_name.get(column_name)
                if return_name:
                    column_data = column.get('data', {}) or {}
                    select_option_metadata[return_name] = column_data
            if is_project_user(request, project):
                select_option_metadata['customers'] = {
                    'options': [
                        {'id': customer.id, 'name': customer.name, 'status': customer.status}
                        for customer in PortalCustomer.objects.filter(project_uuid=project_uuid)
                    ]
                }
        except Exception as e:
            logger.error(e)
            error_msg = 'Internal Server Error'
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, error_msg)

        return Response(select_option_metadata)


class PortalSettingsView(APIView):
    authentication_classes = (TokenAuthentication, SessionAuthentication)
    permission_classes = (IsAuthenticated,)
    throttle_classes = (UserRateThrottle,)

    @require_org_context
    def get(self, request, project_uuid):
        project = Projects.objects.get_project_by_uuid(project_uuid, include_deleted=False)
        if not project:
            error_msg = 'Project not found.'
            return api_error(status.HTTP_404_NOT_FOUND, error_msg)

        if not check_project_admin_permission(request.user.username, project.workspace.owner):
            error_msg = 'Permission denied.'
            return api_error(status.HTTP_403_FORBIDDEN, error_msg)

        try:
            project_settings = json.loads(project.settings) if project.settings else {}
        except Exception:
            project_settings = {}
        portal_settings = project_settings.get('portal', {})
        allow_anonymous = bool(portal_settings.get('allow_anonymous', False))
        enable_password_protection = bool(portal_settings.get('enable_password_protection', False))
        portal_home_settings = portal_settings.get('portal_home_settings', {})
        portal_name = portal_settings.get('portal_name', '')
        portal_logo = portal_settings.get('portal_logo', '')
        portal_theme_color = portal_settings.get('portal_theme_color')
        if not portal_theme_color and isinstance(portal_home_settings, dict):
            portal_theme_color = portal_home_settings.get('portal_theme_color')
        portal_theme_color = portal_theme_color or '#ff8000'
        if not isinstance(portal_home_settings, dict):
            portal_home_settings = {}

        chat_allowed_sources = portal_settings.get('chat_allowed_sources')
        if not isinstance(chat_allowed_sources, dict):
            chat_allowed_sources = {
                'connection_ids': [],
                'extra_sources': [],
            }
        enable_send_email = bool(portal_settings.get('enable_send_email', True))
        welcome_email_subject = portal_settings.get('welcome_email_subject') or PORTAL_WELCOME_EMAIL_SUBJECT
        welcome_email_content = portal_settings.get('welcome_email_content') or PORTAL_WELCOME_EMAIL_CONTENT
        chat_settings = get_portal_chat_settings(project)
        password = portal_settings.get('password', '')
        if password:
            cryptor = AESPasswordHasher()
            password = cryptor.decode(password)

        return Response({
            'portal_name': portal_name,
            'portal_logo': portal_logo,
            'portal_theme_color': portal_theme_color,
            'allow_anonymous': allow_anonymous,
            'enable_password_protection': enable_password_protection,
            'password': password,
            'chat_allowed_sources': chat_allowed_sources,
            'chat_widgets': list_chat_widgets(project.uuid, portal_settings),
            'external_chat_user_rate_limit': chat_settings['external_chat_user_rate_limit'],
            'anonymous_chat_session_daily_limit': chat_settings['anonymous_chat_session_daily_limit'],
            'anonymous_chat_ip_daily_limit': chat_settings['anonymous_chat_ip_daily_limit'],
            'daily_chat_credit_limit': chat_settings['daily_chat_credit_limit'],
            'portal_home_settings': portal_home_settings,
            'enable_send_email': enable_send_email,
            'enable_issue_reply_email': bool(portal_settings.get('enable_issue_reply_email', True)),
            'welcome_email_subject': welcome_email_subject,
            'welcome_email_content': welcome_email_content,
        })

    @require_org_context
    @transaction.atomic
    def post(self, request, project_uuid):
        project = Projects.objects.select_for_update().filter(uuid=project_uuid, deleted=False).first()
        if not project:
            error_msg = 'Project not found.'
            return api_error(status.HTTP_404_NOT_FOUND, error_msg)

        if not check_project_admin_permission(request.user.username, project.workspace.owner):
            error_msg = 'Permission denied.'
            return api_error(status.HTTP_403_FORBIDDEN, error_msg)

        try:
            project_settings = json.loads(project.settings) if project.settings else {}
        except (TypeError, ValueError):
            project_settings = {}
        portal_settings = project_settings.setdefault('portal', {})
        if 'chat_widget' in request.data:
            try:
                update_chat_widgets(project.uuid, portal_settings, request.data['chat_widget'])
            except ValueError as error:
                return api_error(status.HTTP_400_BAD_REQUEST, str(error))
            project.settings = json.dumps(project_settings)
            project.save(update_fields=['settings'])
            return Response({'chat_widgets': list_chat_widgets(project.uuid, portal_settings)})

        raw_allow_anonymous = request.data.get('allow_anonymous')
        raw_enable_password_protection = request.data.get('enable_password_protection')
        chat_limit_fields = (
            'external_chat_user_rate_limit',
            'anonymous_chat_session_daily_limit',
            'anonymous_chat_ip_daily_limit',
            'daily_chat_credit_limit',
        )
        raw_chat_limits = {field: request.data.get(field) for field in chat_limit_fields}
        password = request.data.get('password', '')
        if password is None:
            password = ''
        if not isinstance(password, str):
            return api_error(status.HTTP_400_BAD_REQUEST, 'Password is invalid.')
        portal_name = request.data.get('portal_name')
        portal_logo = request.data.get('portal_logo')
        portal_theme_color = request.data.get('portal_theme_color')
        portal_home_settings = request.data.get('portal_home_settings')
        chat_allowed_sources = request.data.get('chat_allowed_sources')
        raw_enable_send_email = request.data.get('enable_send_email')
        raw_enable_issue_reply_email = request.data.get('enable_issue_reply_email')
        welcome_email_subject = request.data.get('welcome_email_subject')
        welcome_email_content = request.data.get('welcome_email_content')

        bool_field_mapping = {
            'allow_anonymous': raw_allow_anonymous,
            'enable_password_protection': raw_enable_password_protection,
            'enable_send_email': raw_enable_send_email,
            'enable_issue_reply_email': raw_enable_issue_reply_email,
        }
        bool_updates = {}
        try:
            for key, value in bool_field_mapping.items():
                if value is not None:
                    bool_updates[key] = bool(int(value))
            chat_limits = {
                field: None if value is None else int(value)
                for field, value in raw_chat_limits.items()
            }
        except Exception:
            error_msg = 'Invalid params.'
            return api_error(status.HTTP_400_BAD_REQUEST, error_msg)

        for field, value in chat_limits.items():
            if value is not None and value < 0:
                return api_error(status.HTTP_400_BAD_REQUEST, f'{field} invalid.')

        if welcome_email_subject is not None:
            if not isinstance(welcome_email_subject, str):
                return api_error(status.HTTP_400_BAD_REQUEST, 'welcome_email_subject invalid.')
            if len(welcome_email_subject) > PORTAL_WELCOME_EMAIL_SUBJECT_MAX_LENGTH:
                return api_error(
                    status.HTTP_400_BAD_REQUEST,
                    'welcome_email_subject is too long (maximum is %s characters).' %
                    PORTAL_WELCOME_EMAIL_SUBJECT_MAX_LENGTH,
                )
        if welcome_email_content is not None:
            if not isinstance(welcome_email_content, str):
                return api_error(status.HTTP_400_BAD_REQUEST, 'welcome_email_content invalid.')
            if len(welcome_email_content) > PORTAL_WELCOME_EMAIL_CONTENT_MAX_LENGTH:
                return api_error(
                    status.HTTP_400_BAD_REQUEST,
                    'welcome_email_content is too long (maximum is %s characters).' %
                    PORTAL_WELCOME_EMAIL_CONTENT_MAX_LENGTH,
                )

        if chat_allowed_sources is not None and not isinstance(chat_allowed_sources, dict):
            error_msg = 'chat_allowed_sources invalid.'
            return api_error(status.HTTP_400_BAD_REQUEST, error_msg)

        if portal_home_settings is not None:
            if not isinstance(portal_home_settings, str):
                error_msg = 'portal_home_settings invalid.'
                return api_error(status.HTTP_400_BAD_REQUEST, error_msg)
            try:
                portal_home_settings = json.loads(portal_home_settings)
            except Exception:
                error_msg = 'portal_home_settings invalid.'
                return api_error(status.HTTP_400_BAD_REQUEST, error_msg)
            if not isinstance(portal_home_settings, dict):
                error_msg = 'portal_home_settings invalid.'
                return api_error(status.HTTP_400_BAD_REQUEST, error_msg)
            if not isinstance(portal_home_settings.get('portal_home_hero_section', {}), dict):
                error_msg = 'portal_home_settings invalid.'
                return api_error(status.HTTP_400_BAD_REQUEST, error_msg)

        if portal_theme_color is not None and (
            not isinstance(portal_theme_color, str) or not re.fullmatch(r'#[0-9a-fA-F]{6}', portal_theme_color)
        ):
            return api_error(status.HTTP_400_BAD_REQUEST, 'portal_theme_color invalid.')

        requested_enable_password_protection = bool_updates.get('enable_password_protection')
        is_password_protection_enabled = requested_enable_password_protection
        if is_password_protection_enabled is None:
            is_password_protection_enabled = bool(portal_settings.get('enable_password_protection', False))
        existing_password = portal_settings.get('password', '')
        if requested_enable_password_protection is True or (is_password_protection_enabled and password):
            if password and len(password) < 8:
                return api_error(status.HTTP_400_BAD_REQUEST, 'Password must be at least 8 characters.')
            if not password and not existing_password:
                return api_error(status.HTTP_400_BAD_REQUEST, 'Password is required.')

        old_home_settings = portal_settings.get('portal_home_settings', {})
        portal_settings.pop('show_knowledge_base', None)
        portal_settings.update(bool_updates)

        if chat_allowed_sources is not None:
            portal_settings['chat_allowed_sources'] = chat_allowed_sources
        if welcome_email_subject is not None:
            portal_settings['welcome_email_subject'] = welcome_email_subject
        if welcome_email_content is not None:
            portal_settings['welcome_email_content'] = welcome_email_content
        for field, value in chat_limits.items():
            if value is not None:
                portal_settings[field] = value

        if portal_name is not None:
            portal_settings['portal_name'] = portal_name
        if portal_logo is not None:
            portal_settings['portal_logo'] = portal_logo
        if portal_theme_color is not None:
            portal_settings['portal_theme_color'] = portal_theme_color
        elif not portal_settings.get('portal_theme_color'):
            legacy_theme_color = old_home_settings.get('portal_theme_color') if isinstance(old_home_settings, dict) else None
            if legacy_theme_color:
                portal_settings['portal_theme_color'] = legacy_theme_color
        stored_home_settings = portal_settings.get('portal_home_settings', {})
        if isinstance(stored_home_settings, dict):
            stored_home_settings.pop('portal_theme_color', None)
        if portal_home_settings is not None:
            portal_home_settings.pop('portal_theme_color', None)
        if portal_home_settings is not None:
            portal_settings['portal_home_settings'] = portal_home_settings

        if is_password_protection_enabled:
            if password:
                cryptor = AESPasswordHasher()
                portal_settings['password'] = cryptor.encode(password)
        elif requested_enable_password_protection is False:
            portal_settings.pop('password', None)

        project_settings['portal'] = portal_settings
        project.settings = json.dumps(project_settings)
        project.save(update_fields=['settings'])

        if portal_logo == '':
            try:
                delete_file(project_uuid, PORTAL_LOGO_FILE_PATH)
            except Exception as e:
                logger.error(e)

        if portal_home_settings is not None:
            old_background_image_url = old_home_settings.get('portal_home_hero_section', {}).get('theme_background_image_URL')
            new_background_image_url = portal_home_settings.get('portal_home_hero_section', {}).get('theme_background_image_URL')
            if old_background_image_url and not new_background_image_url:
                try:
                    delete_file(project_uuid, PORTAL_BACKGROUND_IMAGE_FILE_PATH)
                except Exception as e:
                    logger.error(e)

        return Response({'success': True})


class PortalCustomDomainView(APIView):
    authentication_classes = (TokenAuthentication, SessionAuthentication)
    permission_classes = (IsAuthenticated,)
    throttle_classes = (UserRateThrottle,)

    @require_org_context
    def get(self, request, project_uuid):
        if not settings.ENABLE_PORTAL_DOMAIN:
            return api_error(status.HTTP_403_FORBIDDEN, 'Custom domains are disabled.')
        project = Projects.objects.get_project_by_uuid(project_uuid)
        if not project:
            error_msg = 'Project not found.'
            return api_error(status.HTTP_404_NOT_FOUND, error_msg)

        if not get_portal_settings(project).get('enable_portal'):
            error_msg = 'Portal is not enabled.'
            return api_error(status.HTTP_404_NOT_FOUND, error_msg)

        if not check_project_admin_permission(request.user.username, project.workspace.owner):
            error_msg = 'Permission denied.'
            return api_error(status.HTTP_403_FORBIDDEN, error_msg)

        service_domain = get_service_portal_domain(project_uuid, ensure_alias=True)
        data = {
            'custom_domain': '',
            'custom_domain_verified': False,
            'custom_domain_verified_at': None,
            'custom_domain_txt_record_name': '',
            'custom_domain_txt_record_value': '',
            'current_subdomain_domain': service_domain,
        }
        custom_domain = PortalCustomDomain.objects.filter(project_uuid=str(project_uuid)).first()
        if not custom_domain:
            return Response(data)

        data.update({
            'custom_domain': custom_domain.domain,
            'custom_domain_verified': bool(custom_domain.verified),
            'custom_domain_verified_at': custom_domain.verified_at,
            'custom_domain_txt_record_name': custom_domain.txt_record_name,
            'custom_domain_txt_record_value': custom_domain.txt_record_value,
        })
        return Response(data)

    @require_org_context
    def post(self, request, project_uuid):
        if not settings.ENABLE_PORTAL_DOMAIN:
            return api_error(status.HTTP_403_FORBIDDEN, 'Custom domains are disabled.')
        project = Projects.objects.get_project_by_uuid(project_uuid)
        if not project:
            error_msg = 'Project not found.'
            return api_error(status.HTTP_404_NOT_FOUND, error_msg)

        if not check_project_admin_permission(request.user.username, project.workspace.owner):
            error_msg = 'Permission denied.'
            return api_error(status.HTTP_403_FORBIDDEN, error_msg)
        
        if not get_portal_settings(project).get('enable_portal'):
            error_msg = 'Portal is not enabled.'
            return api_error(status.HTTP_404_NOT_FOUND, error_msg)

        if 'custom_domain' not in request.data:
            error_msg = 'custom_domain is required.'
            return api_error(status.HTTP_400_BAD_REQUEST, error_msg)

        try:
            custom_domain = request.data.get('custom_domain')
            normalized_custom_domain = normalize_portal_custom_domain(custom_domain)
        except ValueError as e:
            error_msg = str(e) or 'custom_domain invalid.'
            return api_error(status.HTTP_400_BAD_REQUEST, error_msg)

        if not normalized_custom_domain:
            PortalCustomDomain.objects.delete_by_project_uuid(project_uuid)
            return Response({'success': True})

        existed_binding = PortalCustomDomain.objects.get_by_domain(normalized_custom_domain)
        if existed_binding and existed_binding.project_uuid != project_uuid:
            error_msg = 'custom_domain already in use.'
            return api_error(status.HTTP_400_BAD_REQUEST, error_msg)

        try:
            custom_domain_binding = PortalCustomDomain.objects.filter(project_uuid=str(project_uuid)).first()
            if custom_domain_binding:
                if custom_domain_binding.domain == normalized_custom_domain:
                    return Response({'success': True})
                custom_domain_binding.domain = normalized_custom_domain
                custom_domain_binding.reset_verification()
                custom_domain_binding.save()
            else:
                PortalCustomDomain.objects.create(
                    project_uuid=project_uuid,
                    domain=normalized_custom_domain,
                )
        except IntegrityError:
            error_msg = 'custom_domain already in use.'
            return api_error(status.HTTP_400_BAD_REQUEST, error_msg)

        return Response({'success': True})


class PortalPreviewTokenView(APIView):
    authentication_classes = (TokenAuthentication, SessionAuthentication)
    permission_classes = (IsAuthenticated,)
    throttle_classes = (UserRateThrottle,)

    @require_org_context
    def post(self, request, project_uuid):
        project = Projects.objects.get_project_by_uuid(project_uuid)
        username = request.user.username
        if not project:
            error_msg = 'Project not found.'
            return api_error(status.HTTP_404_NOT_FOUND, error_msg)
        
        if not get_portal_settings(project).get('enable_portal'):
            error_msg = 'Portal is not enabled.'
            return api_error(status.HTTP_404_NOT_FOUND, error_msg)

        if not can_preview_portal(username, project):
            error_msg = 'Permission denied.'
            return api_error(status.HTTP_403_FORBIDDEN, error_msg)

        token = signing.dumps({'project_uuid': project_uuid, 'username': username}, salt=PORTAL_PREVIEW_TOKEN_SALT)
        if not settings.ENABLE_PORTAL_DOMAIN:
            preview_url = request.build_absolute_uri(portal_path(request, project_uuid, 'preview', quote(token, safe='')))
            return Response({'token': token, 'preview_url': preview_url})
        token_path = '/portal-preview/%s/' % quote(token, safe='')
        domain = get_preferred_portal_domain(project_uuid, ensure_alias=True)
        if not domain:
            error_msg = 'portal public domain is not configured.'
            return api_error(status.HTTP_400_BAD_REQUEST, error_msg)

        preview_url = build_absolute_portal_url(request, domain, token_path)
        return Response({'token': token, 'preview_url': preview_url})


class PortalDomainAliasView(APIView):
    authentication_classes = (TokenAuthentication, SessionAuthentication)
    permission_classes = (IsAuthenticated,)
    throttle_classes = (UserRateThrottle,)

    @require_org_context
    def get(self, request, project_uuid):
        project = Projects.objects.get_project_by_uuid(project_uuid)
        if not project:
            error_msg = 'Project not found.'
            return api_error(status.HTTP_404_NOT_FOUND, error_msg)

        if not get_portal_settings(project).get('enable_portal'):
            error_msg = 'Portal is not enabled.'
            return api_error(status.HTTP_404_NOT_FOUND, error_msg)
        
        if not check_project_admin_permission(request.user.username, project.workspace.owner):
            error_msg = 'Permission denied.'
            return api_error(status.HTTP_403_FORBIDDEN, error_msg)

        if not settings.ENABLE_PORTAL_DOMAIN:
            public_url = request.build_absolute_uri(portal_path(request, project_uuid))
            alias = PortalDomainAlias.objects.get_by_project_uuid(project_uuid)
            return Response({
                'portal_service_root_domain': '',
                'subdomain_prefix': alias.prefix,
                'public_url': public_url,
            })
        root_domain = getattr(settings, 'PORTAL_SERVICE_ROOT_DOMAIN', '')
        alias = PortalDomainAlias.objects.get_by_project_uuid(project_uuid)
        if not root_domain:
            return Response({
                'portal_service_root_domain': '',
                'subdomain_prefix': alias.prefix if alias else '',
                'public_url': '',
            })

        if not alias:
            alias = PortalDomainAlias.objects.ensure_alias(project_uuid)
        prefix = alias.prefix
        public_url = build_absolute_portal_url(request, '%s.%s' % (prefix, root_domain))
        return Response({
            'portal_service_root_domain': root_domain,
            'subdomain_prefix': prefix,
            'public_url': public_url,
        })

    @require_org_context
    def post(self, request, project_uuid):
        project = Projects.objects.get_project_by_uuid(project_uuid)
        if not project:
            error_msg = 'Project not found.'
            return api_error(status.HTTP_404_NOT_FOUND, error_msg)
        
        if not get_portal_settings(project).get('enable_portal'):
            error_msg = 'Portal is not enabled.'
            return api_error(status.HTTP_400_BAD_REQUEST, error_msg)

        if not check_project_admin_permission(request.user.username, project.workspace.owner):
            error_msg = 'Permission denied.'
            return api_error(status.HTTP_403_FORBIDDEN, error_msg)

        root_domain = getattr(settings, 'PORTAL_SERVICE_ROOT_DOMAIN', '')
        if settings.ENABLE_PORTAL_DOMAIN and not root_domain:
            error_msg = 'portal service root domain is not configured.'
            return api_error(status.HTTP_400_BAD_REQUEST, error_msg)

        try:
            prefix = request.data.get('subdomain_prefix', '')
            normalized_prefix = validate_portal_subdomain_prefix_available(prefix)
        except ValueError as e:
            error_msg = str(e) or 'subdomain_prefix invalid.'
            return api_error(status.HTTP_400_BAD_REQUEST, error_msg)

        if not normalized_prefix:
            PortalDomainAlias.objects.reset_alias_prefix(project_uuid)
            return Response({'success': True})

        existed_alias = PortalDomainAlias.objects.get_by_prefix(normalized_prefix)
        if existed_alias and existed_alias.project_uuid != project_uuid:
            error_msg = 'subdomain_prefix already in use.'
            return api_error(status.HTTP_400_BAD_REQUEST, error_msg)

        try:
            alias = PortalDomainAlias.objects.filter(project_uuid=project_uuid).first()
            if alias:
                if alias.prefix == normalized_prefix:
                    return Response({'success': True})
                alias.prefix = normalized_prefix
                alias.save()
            else:
                PortalDomainAlias.objects.create(
                    project_uuid=project_uuid,
                    prefix=normalized_prefix,
                )
        except IntegrityError:
            error_msg = 'subdomain_prefix already in use.'
            return api_error(status.HTTP_400_BAD_REQUEST, error_msg)

        return Response({'success': True})


class PortalCustomDomainVerificationView(APIView):
    authentication_classes = (TokenAuthentication, SessionAuthentication)
    permission_classes = (IsAuthenticated,)
    throttle_classes = (UserRateThrottle,)

    @require_org_context
    def post(self, request, project_uuid):
        if not settings.ENABLE_PORTAL_DOMAIN:
            return api_error(status.HTTP_403_FORBIDDEN, 'Custom domains are disabled.')
        project = Projects.objects.get_project_by_uuid(project_uuid)
        if not project:
            error_msg = 'Project not found.'
            return api_error(status.HTTP_404_NOT_FOUND, error_msg)
        
        if not get_portal_settings(project).get('enable_portal'):
            error_msg = 'Portal is not enabled.'
            return api_error(status.HTTP_404_NOT_FOUND, error_msg)

        if not check_project_admin_permission(request.user.username, project.workspace.owner):
            error_msg = 'Permission denied.'
            return api_error(status.HTTP_403_FORBIDDEN, error_msg)

        custom_domain = PortalCustomDomain.objects.filter(project_uuid=project_uuid).first()
        if not custom_domain:
            error_msg = 'custom_domain not found.'
            return api_error(status.HTTP_404_NOT_FOUND, error_msg)

        try:
            record_name = '%s.%s' % (CUSTOM_DOMAIN_TXT_RECORD_PREFIX, custom_domain.domain)
            expected_value = '%s%s' % (CUSTOM_DOMAIN_VERIFICATION_VALUE_PREFIX, custom_domain.verification_token)
            verified = expected_value in query_dns_txt_values(record_name)
        except Exception:
            error_msg = 'DNS query failed.'
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, error_msg)

        if not verified:
            error_msg = 'TXT record not found or invalid.'
            return api_error(status.HTTP_400_BAD_REQUEST, error_msg)

        custom_domain.mark_verified()
        custom_domain.save(update_fields=['verified', 'verified_at', 'updated_at'])
        return Response({'success': True})


class PortalCustomDomainTLSAskView(APIView):
    authentication_classes = ()
    permission_classes = ()
    throttle_classes = (PortalTLSAskRateThrottle,)

    def get(self, request):
        if not settings.ENABLE_PORTAL_DOMAIN:
            return Response(status=status.HTTP_403_FORBIDDEN)
        domain = request.GET.get('domain', '')
        try:
            normalized_domain = normalize_portal_custom_domain(domain)
        except ValueError:
            return Response(status=status.HTTP_403_FORBIDDEN)

        if not normalized_domain:
            return Response(status=status.HTTP_403_FORBIDDEN)

        tls_ask_cache_key = get_portal_tls_ask_cache_key(normalized_domain)
        cached_allowed = cache.get(tls_ask_cache_key)
        if cached_allowed is False:
            return Response(status=status.HTTP_403_FORBIDDEN)

        custom_domain = PortalCustomDomain.objects.get_by_domain(normalized_domain)
        if not custom_domain or not custom_domain.verified:
            cache.set(tls_ask_cache_key, False, PORTAL_TLS_ASK_CACHE_TIMEOUT)
            return Response(status=status.HTTP_403_FORBIDDEN)

        project = Projects.objects.get_project_by_uuid(custom_domain.project_uuid, include_deleted=False)
        allowed = bool(project and get_portal_settings(project).get('enable_portal', False))
        if not allowed:
            cache.set(tls_ask_cache_key, False, PORTAL_TLS_ASK_CACHE_TIMEOUT)
            return Response(status=status.HTTP_403_FORBIDDEN)

        if cached_allowed:
            return Response(status=status.HTTP_200_OK)

        cache.set(tls_ask_cache_key, True, PORTAL_TLS_ASK_CACHE_TIMEOUT)
        return Response(status=status.HTTP_200_OK)


class PortalCustomersView(APIView):
    authentication_classes = (TokenAuthentication, SessionAuthentication)
    permission_classes = (IsAuthenticated,)
    throttle_classes = (UserRateThrottle,)

    @require_org_context
    def get(self, request, project_uuid):
        project = Projects.objects.get_project_by_uuid(project_uuid)
        if not project:
            return api_error(status.HTTP_404_NOT_FOUND, 'Project not found.')
        if not check_project_permission(request.user.username, project.workspace.owner):
            return api_error(status.HTTP_403_FORBIDDEN, 'Permission denied.')

        customers = PortalCustomer.objects.filter(project_uuid=project_uuid).order_by('name', 'id')
        return Response({
            'customers': [
                {
                    'id': customer.id,
                    'project_uuid': customer.project_uuid,
                    'name': customer.name,
                    'email_domain': customer.email_domain,
                    'status': customer.status,
                    'created_at': customer.created_at.isoformat(),
                    'updated_at': customer.updated_at.isoformat(),
                }
                for customer in customers
            ],
        })

    @require_org_context
    def post(self, request, project_uuid):
        project = Projects.objects.get_project_by_uuid(project_uuid)
        if not project:
            return api_error(status.HTTP_404_NOT_FOUND, 'Project not found.')
        if not check_project_permission(request.user.username, project.workspace.owner):
            return api_error(status.HTTP_403_FORBIDDEN, 'Permission denied.')

        name = request.data.get('name')
        if not name or len(name) > 255:
            return api_error(status.HTTP_400_BAD_REQUEST, 'name invalid.')

        try:
            email_domain = _normalize_portal_customer_email_domain(request.data.get('email_domain'))
        except ValueError:
            return api_error(status.HTTP_400_BAD_REQUEST, 'email_domain invalid.')

        try:
            with transaction.atomic():
                customer = PortalCustomer.objects.create(
                    project_uuid=project_uuid,
                    name=name,
                    email_domain=email_domain,
                )
        except IntegrityError:
            return api_error(status.HTTP_409_CONFLICT, 'Customer name already exists.')
        except Exception:
            logger.exception('Failed to create portal customer: project=%s', project_uuid)
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, 'Internal Server Error')
        return Response({'customer': {
            'id': customer.id,
            'project_uuid': customer.project_uuid,
            'name': customer.name,
            'email_domain': customer.email_domain,
            'status': customer.status,
            'created_at': customer.created_at.isoformat(),
            'updated_at': customer.updated_at.isoformat(),
        }}, status=status.HTTP_201_CREATED)


class PortalCustomerView(APIView):
    authentication_classes = (TokenAuthentication, SessionAuthentication)
    permission_classes = (IsAuthenticated,)
    throttle_classes = (UserRateThrottle,)

    @require_org_context
    def put(self, request, project_uuid, customer_id):
        project = Projects.objects.get_project_by_uuid(project_uuid)
        if not project:
            return api_error(status.HTTP_404_NOT_FOUND, 'Project not found.')
        if not check_project_permission(request.user.username, project.workspace.owner):
            return api_error(status.HTTP_403_FORBIDDEN, 'Permission denied.')

        customer = PortalCustomer.objects.filter(id=customer_id, project_uuid=project_uuid).first()
        if not customer:
            return api_error(status.HTTP_404_NOT_FOUND, 'Customer not found.')

        name = request.data.get('name', customer.name)
        if not name or len(name) > 255:
            return api_error(status.HTTP_400_BAD_REQUEST, 'name invalid.')
        try:
            email_domain = _normalize_portal_customer_email_domain(
                request.data.get('email_domain', customer.email_domain)
            )
        except ValueError:
            return api_error(status.HTTP_400_BAD_REQUEST, 'email_domain invalid.')
        customer_status = request.data.get('status', customer.status)
        if customer_status not in (PortalCustomer.STATUS_ACTIVE, PortalCustomer.STATUS_DISABLED):
            return api_error(status.HTTP_400_BAD_REQUEST, 'status invalid.')

        customer.name = name
        customer.email_domain = email_domain
        customer.status = customer_status
        try:
            with transaction.atomic():
                customer.save(update_fields=['name', 'email_domain', 'status', 'updated_at'])
        except IntegrityError:
            return api_error(status.HTTP_409_CONFLICT, 'Customer name already exists.')
        except Exception:
            logger.exception('Failed to update portal customer: project=%s customer=%s', project_uuid, customer_id)
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, 'Internal Server Error')
        return Response({'customer': {
            'id': customer.id,
            'project_uuid': customer.project_uuid,
            'name': customer.name,
            'email_domain': customer.email_domain,
            'status': customer.status,
            'created_at': customer.created_at.isoformat(),
            'updated_at': customer.updated_at.isoformat(),
        }})

    @require_org_context
    def delete(self, request, project_uuid, customer_id):
        project = Projects.objects.get_project_by_uuid(project_uuid)
        if not project:
            return api_error(status.HTTP_404_NOT_FOUND, 'Project not found.')
        if not check_project_permission(request.user.username, project.workspace.owner):
            return api_error(status.HTTP_403_FORBIDDEN, 'Permission denied.')

        customer = PortalCustomer.objects.filter(id=customer_id, project_uuid=project_uuid).first()
        if not customer:
            return api_error(status.HTTP_404_NOT_FOUND, 'Customer not found.')

        deleted_issue_ids = []
        try:
            with transaction.atomic():
                ProjectExternalUser.objects.filter(
                    project_uuid=project_uuid,
                    customer_id=customer.id,
                ).update(customer_id=None)

                seadb_api = SeaDBAPI()
                portal_issues_table_name = SchemaTables.PORTAL_ISSUES.table_name()
                sql = (
                    f"UPDATE `{portal_issues_table_name}` SET `deleted`=true "
                    f"WHERE `customer_id` = {int(customer.id)} "
                    "AND (`deleted` = False OR `deleted` IS NULL)"
                )
                seadb_api.query_rows(project_uuid, sql).get('results', [])

                customer.delete()
        except Exception:
            logger.exception('Failed to delete portal customer: project=%s customer=%s', project_uuid, customer_id)
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, 'Internal Server Error')

        if deleted_issue_ids:
            send_portal_issue_update_msg(project_uuid, deleted=len(deleted_issue_ids))

        return Response(status=status.HTTP_204_NO_CONTENT)


class PortalCustomerMembersView(APIView):
    authentication_classes = (TokenAuthentication, SessionAuthentication)
    permission_classes = (IsAuthenticated,)
    throttle_classes = (UserRateThrottle,)

    @require_org_context
    def get(self, request, project_uuid, customer_id):
        project = Projects.objects.get_project_by_uuid(project_uuid)
        if not project:
            return api_error(status.HTTP_404_NOT_FOUND, 'Project not found.')
        if not check_project_permission(request.user.username, project.workspace.owner):
            return api_error(status.HTTP_403_FORBIDDEN, 'Permission denied.')
        customer = PortalCustomer.objects.filter(id=customer_id, project_uuid=project_uuid).first()
        if not customer:
            return api_error(status.HTTP_404_NOT_FOUND, 'Customer not found.')

        members = ProjectExternalUser.objects.filter(
            project_uuid=project_uuid, customer_id=customer.id,
        ).order_by('email')
        return Response({
            'members': [
                {
                    'id': member.id,
                    'email': member.email,
                    'name': member.name,
                    'username': member.username,
                    'activated': member.activated,
                }
                for member in members
            ],
        })

    @require_org_context
    def post(self, request, project_uuid, customer_id):
        """Add one or more external users to a customer."""
        project = Projects.objects.get_project_by_uuid(project_uuid)
        if not project:
            return api_error(status.HTTP_404_NOT_FOUND, 'Project not found.')
        if not check_project_permission(request.user.username, project.workspace.owner):
            return api_error(status.HTTP_403_FORBIDDEN, 'Permission denied.')
        customer = PortalCustomer.objects.filter(id=customer_id, project_uuid=project_uuid).first()
        if not customer:
            return api_error(status.HTTP_404_NOT_FOUND, 'Customer not found.')
        if customer.status != PortalCustomer.STATUS_ACTIVE:
            return api_error(status.HTTP_409_CONFLICT, 'Customer is disabled.')

        if 'emails' in request.data and 'email' in request.data:
            return api_error(status.HTTP_400_BAD_REQUEST, 'emails invalid.')
        if 'emails' not in request.data:
            email = normalize_external_login_email(request.data.get('email'))
            if not is_valid_email(email):
                return api_error(status.HTTP_400_BAD_REQUEST, 'email invalid.')
            with transaction.atomic():
                external_user = ProjectExternalUser.objects.select_for_update().filter(
                    project_uuid=project_uuid, email=email,
                ).first()
                if not external_user:
                    return api_error(status.HTTP_404_NOT_FOUND, 'External user not found.')
                if external_user.customer_id and external_user.customer_id != customer.id:
                    return api_error(status.HTTP_409_CONFLICT, 'External user already belongs to another customer.')
                if not external_user.customer_id:
                    external_user.customer_id = customer.id
                    external_user.save(update_fields=['customer_id'])
            return Response({'success': True})

        emails = request.data.get('emails')
        if not isinstance(emails, list) or not emails:
            return api_error(status.HTTP_400_BAD_REQUEST, 'emails invalid.')

        result = {'failed': [], 'success': []}
        normalized_emails = []
        for email in emails:
            if not isinstance(email, str):
                result['failed'].append({'email': email, 'error_msg': 'email invalid.'})
                continue
            normalized_email = normalize_external_login_email(email)
            if not is_valid_email(normalized_email):
                result['failed'].append({'email': email, 'error_msg': 'email invalid.'})
                continue
            if normalized_email not in normalized_emails:
                normalized_emails.append(normalized_email)

        with transaction.atomic():
            external_users = list(ProjectExternalUser.objects.select_for_update().filter(
                project_uuid=project_uuid, email__in=normalized_emails,
            ))
            external_users_by_email = {user.email: user for user in external_users}
            user_ids_to_assign = []
            for email in normalized_emails:
                external_user = external_users_by_email.get(email)
                if not external_user:
                    result['failed'].append({'email': email, 'error_msg': 'External user not found.'})
                    continue
                if external_user.customer_id and external_user.customer_id != customer.id:
                    result['failed'].append({
                        'email': email,
                        'error_msg': 'External user already belongs to another customer.',
                    })
                    continue
                result['success'].append({'email': email})
                if not external_user.customer_id:
                    user_ids_to_assign.append(external_user.id)

            if user_ids_to_assign:
                ProjectExternalUser.objects.filter(id__in=user_ids_to_assign).update(customer_id=customer.id)

        return Response(result)


class PortalCustomerMemberView(APIView):
    authentication_classes = (TokenAuthentication, SessionAuthentication)
    permission_classes = (IsAuthenticated,)
    throttle_classes = (UserRateThrottle,)

    @require_org_context
    def delete(self, request, project_uuid, customer_id, member_id):
        project = Projects.objects.get_project_by_uuid(project_uuid)
        if not project:
            return api_error(status.HTTP_404_NOT_FOUND, 'Project not found.')
        if not check_project_permission(request.user.username, project.workspace.owner):
            return api_error(status.HTTP_403_FORBIDDEN, 'Permission denied.')
        customer = PortalCustomer.objects.filter(id=customer_id, project_uuid=project_uuid).first()
        if not customer:
            return api_error(status.HTTP_404_NOT_FOUND, 'Customer not found.')

        external_user = ProjectExternalUser.objects.filter(project_uuid=project_uuid, customer_id=customer.id, id=member_id).first()
        if not external_user:
            return api_error(status.HTTP_404_NOT_FOUND, 'Customer member not found.')
        external_user.customer_id = None
        external_user.save(update_fields=['customer_id'])
        return Response({'success': True})


class PortalExternalInvitationsView(APIView):
    authentication_classes = (TokenAuthentication, SessionAuthentication)
    permission_classes = (IsAuthenticated,)
    throttle_classes = (UserRateThrottle,)

    @require_org_context
    def get(self, request, project_uuid):
        project = Projects.objects.get_project_by_uuid(project_uuid)
        if not project:
            error_msg = 'Project not found.'
            return api_error(status.HTTP_404_NOT_FOUND, error_msg)

        if not get_portal_settings(project).get('enable_portal'):
            error_msg = 'Portal is not enabled.'
            return api_error(status.HTTP_404_NOT_FOUND, error_msg)
        
        if not check_project_permission(request.user.username, project.workspace.owner):
            return api_error(status.HTTP_403_FORBIDDEN, 'Permission denied.')

        try:
            invites = PortalExternalInvitation.objects.list_invites_by_project_uuid(project_uuid)
            data = []
            for iv in invites:
                data.append({
                    'token': iv.token,
                    'link': iv.get_link(request),
                    'expire_time': iv.expire_time.isoformat(),
                    'email': iv.email,
                    'inviter': iv.inviter,
                    'accepted_at': iv.accepted_at,
                    'created_at': iv.created_at,
                })
        except Exception as e:
            logger.error(e)
            error_msg = 'Internal Server Error'
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, error_msg)
        return Response({'invite_list': data})

    @require_org_context
    def post(self, request, project_uuid):
        email = normalize_external_login_email(request.data.get('email'))
        if not email:
            error_msg = 'Email not provided.'
            return api_error(status.HTTP_400_BAD_REQUEST, error_msg)
        if not is_valid_email(email):
            return api_error(status.HTTP_400_BAD_REQUEST, 'email invalid.')

        raw_name = request.data.get('name')
        name = raw_name.strip() if isinstance(raw_name, str) else ''
        if not name:
            return api_error(status.HTTP_400_BAD_REQUEST, 'Name not provided.')
        if len(name) > 255:
            return api_error(status.HTTP_400_BAD_REQUEST, 'name invalid.')

        project = Projects.objects.get_project_by_uuid(project_uuid)
        if not project:
            error_msg = 'Project not found.'
            return api_error(status.HTTP_404_NOT_FOUND, error_msg)

        portal_settings = get_portal_settings(project)
        if not portal_settings.get('enable_portal'):
            error_msg = 'Portal is not enabled.'
            return api_error(status.HTTP_404_NOT_FOUND, error_msg)

        username = request.user.username
        if not check_project_permission(username, project.workspace.owner):
            error_msg = 'Permission denied.'
            return api_error(status.HTTP_403_FORBIDDEN, error_msg)

        customer = None
        customer_id = request.data.get('customer_id')
        if customer_id:
            customer = PortalCustomer.objects.filter(id=customer_id, project_uuid=project_uuid, status=PortalCustomer.STATUS_ACTIVE).first()
            if not customer:
                return api_error(status.HTTP_404_NOT_FOUND, 'Customer not found.')
        if is_user_in_the_same_team(project, email):
            error_msg = _('The user is already a member of your team. Cannot invite the user to the portal.')
            return api_error(status.HTTP_400_BAD_REQUEST, error_msg)

        enable_send_email = portal_settings.get('enable_send_email', True)
        if enable_send_email and not IS_EMAIL_CONFIGURED:
            error_msg = _('Failed to send email, email service is not properly configured, please contact administrator.')
            return api_error(status.HTTP_503_SERVICE_UNAVAILABLE, error_msg)

        created_external_user = False
        assigned_customer_id = customer.id if customer else None
        try:
            with transaction.atomic():
                external_user = ProjectExternalUser.objects.select_for_update().filter(
                    email=email, project_uuid=str(project.uuid),
                ).first()
                if external_user and external_user.activated and external_user.customer_id is not None:
                    return api_error(status.HTTP_409_CONFLICT, 'External user already belongs to a customer.')
                if external_user:
                    external_user.customer_id = assigned_customer_id
                    external_user.save(update_fields=['customer_id'])
                invitation = PortalExternalInvitation.objects.add(
                    inviter=username,
                    email=email,
                    project_uuid=str(project.uuid),
                )
                if not external_user:
                    external_user = ProjectExternalUser.objects.create(
                        email=email,
                        username=gen_user_virtual_id(),
                        project_uuid=str(project.uuid),
                        name=name,
                        customer_id=assigned_customer_id,
                        activated=False,
                    )
                    created_external_user = True
        except Exception as e:
            logger.error(e)
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, 'Internal Server Error')
        
        try:
            invitation_link = invitation.get_link(request)
        except Exception:
            logger.exception('Failed to generate portal invitation link: project=%s email=%s', project_uuid, email)
            invitation_link = ''
        if not invitation_link:
            try:
                invitation.delete()
            except Exception as e:
                logger.error(e)
            if created_external_user:
                try:
                    external_user.delete()
                except Exception as e:
                    logger.error(e)
            error_msg = 'portal public domain is not configured.'
            return api_error(status.HTTP_400_BAD_REQUEST, error_msg)

        if enable_send_email:
            raw_portal_name = portal_settings.get('portal_name')
            portal_name = raw_portal_name.strip() if isinstance(raw_portal_name, str) else ''
            portal_name = portal_name or 'SeaTicket'
            raw_subject = portal_settings.get('welcome_email_subject')
            raw_content = portal_settings.get('welcome_email_content')
            subject = raw_subject.replace('{portal_name}', portal_name) if isinstance(raw_subject, str) else ''
            content = raw_content.replace('{portal_name}', portal_name) if isinstance(raw_content, str) else ''
            context = {
                'welcome_email_content': content,
                'invitation_link': invitation_link,
                'portal_logo': portal_settings.get('portal_logo', ''),
                'portal_name': portal_name,
            }
            sent = False
            try:
                sent = send_html_email_with_dj_template(
                    email,
                    subject,
                    'portal/external_welcome_email.html',
                    context=context,
                    sender_name=portal_name,
                )
            except Exception as e:
                logger.error(e)
                sent = False
            if not sent:
                try:
                    invitation.delete()
                except Exception as e:
                    logger.error(e)
                if created_external_user:
                    try:
                        external_user.delete()
                    except Exception as e:
                        logger.error(e)
                error_msg = 'Internal Server Error'
                return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, error_msg)

        if name and external_user.name != name:
            external_user.name = name
            external_user.save(update_fields=['name'])

        return Response({'success': True})

    @require_org_context
    def delete(self, request, project_uuid, token):
        project = Projects.objects.get_project_by_uuid(project_uuid)
        if not project:
            error_msg = 'Project not found.'
            return api_error(status.HTTP_404_NOT_FOUND, error_msg)

        portal_settings = get_portal_settings(project)

        if not portal_settings.get('enable_portal'):
            error_msg = 'Portal is not enabled.'
            return api_error(status.HTTP_404_NOT_FOUND, error_msg)

        username = request.user.username
        if not check_project_permission(username, project.workspace.owner):
            error_msg = 'Permission denied.'
            return api_error(status.HTTP_403_FORBIDDEN, error_msg)
        try:
            invitation = PortalExternalInvitation.objects.get_by_token(token)
            if not invitation or invitation.project_uuid != str(project.uuid):
                return api_error(status.HTTP_404_NOT_FOUND, 'Invitation not found.')
            invitation.delete()
        except Exception as e:
            logger.error(e)
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, 'Internal Server Error')
        return Response({'success': True})


class PortalExternalUsersView(APIView):
    authentication_classes = (TokenAuthentication, SessionAuthentication)
    permission_classes = (IsAuthenticated,)
    throttle_classes = (UserRateThrottle,)

    @require_org_context
    def get(self, request, project_uuid):
        project = Projects.objects.get_project_by_uuid(project_uuid)
        if not project:
            return api_error(status.HTTP_404_NOT_FOUND, 'Project not found.')
        if not check_project_permission(request.user.username, project.workspace.owner):
            return api_error(status.HTTP_403_FORBIDDEN, 'Permission denied.')
        try:
            items = ProjectExternalUser.objects.list_ext_users_by_project_uuid(project_uuid)
            customer_ids = {item.customer_id for item in items if item.customer_id}
            customer_names = dict(PortalCustomer.objects.filter(project_uuid=project_uuid, id__in=customer_ids).values_list('id', 'name'))
            users = []
            for it in items:
                users.append({
                    'username': it.username,
                    'email': it.email,
                    'name': it.name,
                    'activated': bool(getattr(it, 'activated', False)),
                    'customer_id': it.customer_id,
                    'customer_name': customer_names.get(it.customer_id, ''),
                })
        except Exception as e:
            logger.error(e)
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, 'Internal Server Error')
        return Response({'users': users})

    @require_org_context
    def put(self, request, project_uuid):
        project = Projects.objects.get_project_by_uuid(project_uuid)
        if not project:
            return api_error(status.HTTP_404_NOT_FOUND, 'Project not found.')
        if not check_project_permission(request.user.username, project.workspace.owner):
            return api_error(status.HTTP_403_FORBIDDEN, 'Permission denied.')

        email = request.data.get('email')
        if not isinstance(email, str):
            return api_error(status.HTTP_400_BAD_REQUEST, 'email invalid.')
        email = normalize_external_login_email(email)
        if not is_valid_email(email):
            return api_error(status.HTTP_400_BAD_REQUEST, 'email invalid.')

        if set(request.data) - {'email', 'name'}:
            return api_error(status.HTTP_400_BAD_REQUEST, 'Only name can be updated.')

        name = request.data.get('name')
        if 'name' in request.data:
            if not isinstance(name, str) or not name.strip() or len(name.strip()) > 255:
                return api_error(status.HTTP_400_BAD_REQUEST, 'name invalid.')
            name = name.strip()

        try:
            with transaction.atomic():
                external_user = ProjectExternalUser.objects.select_for_update().filter(
                    project_uuid=project_uuid, email=email,
                ).first()
                if not external_user:
                    return api_error(status.HTTP_404_NOT_FOUND, 'External user not found.')

                if name is not None:
                    external_user.name = name
                external_user.save(update_fields=['name'])
        except Exception:
            logger.exception('Failed to update portal external user: project=%s', project_uuid)
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, 'Internal Server Error')
        return Response({'success': True})

    @require_org_context
    def delete(self, request, project_uuid):
        email = request.data.get('email')
        if not email:
            error_msg = 'email invalid.'
            return api_error(status.HTTP_400_BAD_REQUEST, error_msg)

        project = Projects.objects.get_project_by_uuid(project_uuid)
        if not project:
            error_msg = 'Project not found.'
            return api_error(status.HTTP_404_NOT_FOUND, error_msg)

        if not check_project_permission(request.user.username, project.workspace.owner):
            error_msg = 'Permission denied.'
            return api_error(status.HTTP_403_FORBIDDEN, error_msg)

        try:
            PortalExternalInvitation.objects.filter(project_uuid=project_uuid, email=email, accepted_at__isnull=True).delete()
            ProjectExternalUser.objects.filter(project_uuid=project_uuid, email=email).delete()
        except Exception as e:
            logger.error(e)
            error_msg = 'Internal Server Error'
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, error_msg)
        return Response({'success': True})


class PortalExternalLoginSendCodeView(APIView):
    authentication_classes = (SessionAuthentication,)
    permission_classes = ()
    throttle_classes = (UserRateThrottle,)

    def post(self, request, project_uuid):
        email = normalize_external_login_email(request.data.get('email'))
        if not is_valid_email(email):
            return api_error(status.HTTP_400_BAD_REQUEST, 'email invalid.')

        project = Projects.objects.get_project_by_uuid(project_uuid, include_deleted=False)
        if not project:
            error_msg = 'Project not found.'
            return api_error(status.HTTP_404_NOT_FOUND, error_msg)

        portal_settings = get_portal_settings(project)
        if not portal_settings.get('enable_portal'):
            return api_error(status.HTTP_403_FORBIDDEN, 'Portal is not enabled.')

        if is_user_in_the_same_team(project, email):
            next_url = portal_path(request, project_uuid)
            login_url = getattr(settings, 'LOGIN_URL', '/accounts/login/')
            return Response({
                'success': True,
                'login_type': 'team',
                'redirect_url': f'{login_url}?next={quote(next_url)}',
            })

        response_data = {
            'success': True,
            'detail': _('If the email is eligible, a login code has been sent.'),
        }

        ext_user_exists = ProjectExternalUser.objects.filter(
            email=email, project_uuid=project_uuid
        ).exists()
        if not ext_user_exists:
            logger.info('Portal external login send-code skipped for non-invited email: project=%s email=%s',
                        project_uuid, email)
            return Response(response_data)
        if is_portal_external_login_locked(project_uuid, email):
            return Response(response_data)

        cooldown_key = get_portal_external_login_cooldown_key(project_uuid, email)
        if cache.get(cooldown_key):
            return Response(response_data)

        try:
            code = get_random_code()
            cache.set(
                get_portal_external_login_code_key(project_uuid, email),
                make_password(code),
                PORTAL_EXTERNAL_LOGIN_CODE_TTL
            )
            cache.set(cooldown_key, timezone.now().isoformat(), PORTAL_EXTERNAL_LOGIN_SEND_COOLDOWN)
            raw_portal_name = portal_settings.get('portal_name')
            portal_name = raw_portal_name.strip() if isinstance(raw_portal_name, str) else ''
            portal_name = portal_name or 'SeaTicket'
            sent = send_html_email_with_dj_template(
                email,
                _('Your login code'),
                'portal/email_login_code.html',
                context={
                    'code': code,
                    'project_uuid': project_uuid,
                    'portal_logo': portal_settings.get('portal_logo', ''),
                    'portal_name': portal_name,
                },
                sender_name=portal_name,
            )
            if not sent:
                logger.warning('Failed to send portal login code: project=%s email=%s', project_uuid, email)
                clear_portal_external_login_code(project_uuid, email)
                return Response(response_data)
        except Exception as e:
            logger.exception('Failed to generate or send portal login code: project=%s email=%s', project_uuid, email)
            clear_portal_external_login_code(project_uuid, email)
            return Response(response_data)
        return Response(response_data)


class PortalExternalLoginVerifyCodeView(APIView):
    authentication_classes = (SessionAuthentication,)
    permission_classes = ()
    throttle_classes = (UserRateThrottle,)

    def post(self, request, project_uuid):
        email = normalize_external_login_email(request.data.get('email'))
        code = (request.data.get('code') or '').strip()
        if not email or not code:
            return api_error(status.HTTP_400_BAD_REQUEST, 'param invalid.')

        project = Projects.objects.get_project_by_uuid(project_uuid, include_deleted=False)
        if not project:
            return api_error(status.HTTP_404_NOT_FOUND, 'Project not found.')
        if not get_portal_settings(project).get('enable_portal'):
            return api_error(status.HTTP_403_FORBIDDEN, 'Portal is not enabled.')

        if is_portal_external_login_locked(project_uuid, email):
            return api_error(status.HTTP_429_TOO_MANY_REQUESTS, 'Too many attempts, please try again later.')

        cache_key = get_portal_external_login_code_key(project_uuid, email)
        cached_code_hash = cache.get(cache_key)
        if not cached_code_hash or not check_password(code, cached_code_hash):
            attempts = incr_portal_external_login_fail(project_uuid, email)
            if attempts >= PORTAL_EXTERNAL_LOGIN_VERIFY_FAIL_LIMIT:
                cache.set(
                    get_portal_external_login_lock_key(project_uuid, email),
                    timezone.now().isoformat(),
                    PORTAL_EXTERNAL_LOGIN_VERIFY_LOCK_TTL
                )
                cache.delete(get_portal_external_login_fail_key(project_uuid, email))
                return api_error(status.HTTP_429_TOO_MANY_REQUESTS, 'Too many attempts, please try again later.')
            return api_error(status.HTTP_400_BAD_REQUEST, 'code invalid.')

        try:
            with transaction.atomic():
                ext_user = ProjectExternalUser.objects.select_for_update().get(email=email, project_uuid=project_uuid)
                if not ext_user.activated:
                    ext_user.activated = True
                    ext_user.save(update_fields=['activated'])
        except ProjectExternalUser.DoesNotExist:
            return api_error(status.HTTP_400_BAD_REQUEST, 'code invalid.')

        # Set session to log the user in as an external collaborator
        clear_portal_external_login_state(project_uuid, email)
        request.session['portal_external_username'] = ext_user.username
        request.session['portal_external_project_uuid'] = project_uuid
        if request.data.get('remember_me'):
            request.session.set_expiry(LOGIN_REMEMBER_DAYS * 24 * 60 * 60)
        return Response({
            'success': True,
            'redirect_url': portal_path(request, project_uuid),
        })


class PortalIssueViewsView(APIView):
    authentication_classes = (TokenAuthentication, SessionAuthentication)
    permission_classes = (IsAuthenticated,)
    throttle_classes = (UserRateThrottle,)

    def get(self, request, project_uuid):
        project = Projects.objects.get_project_by_uuid(project_uuid)
        if not project:
            return api_error(status.HTTP_404_NOT_FOUND, 'Project not found.')
        workspace = project.workspace

        # permission check
        username = request.user.username
        if not check_project_permission(username, workspace.owner):
            error_msg = 'Permission denied.'
            return api_error(status.HTTP_403_FORBIDDEN, error_msg)

        try:
            views = PortalIssueViews.objects.list_views(project_uuid)
        except Exception as e:
            logger.exception(e)
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, 'Internal Server Error')

        return Response(views)

    def post(self, request, project_uuid):
        view_name = request.data.get('name')
        view_type = request.data.get('type', 'table')
        view_data = request.data.get('data', {})

        if not view_name:
            return api_error(status.HTTP_400_BAD_REQUEST, 'view name is invalid.')

        project = Projects.objects.get_project_by_uuid(project_uuid)
        if not project:
            return api_error(status.HTTP_404_NOT_FOUND, 'Project not found.')

        # permission check
        username = request.user.username
        if not check_project_permission(username, project.workspace.owner):
            error_msg = 'Permission denied.'
            return api_error(status.HTTP_403_FORBIDDEN, error_msg)

        record = PortalIssueViews.objects.get_record(project_uuid)
        if not record:
            error_msg = 'The views does not exists.'
            return api_error(status.HTTP_404_NOT_FOUND, error_msg)

        try:
            new_view = PortalIssueViews.objects.add_view(project_uuid, view_name, view_type, view_data)
            if not new_view:
                return api_error(status.HTTP_400_BAD_REQUEST, 'add view failed')
        except Exception as e:
            logger.exception(e)
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, 'Internal Server Error')

        return Response({'view': new_view}, status=status.HTTP_201_CREATED)


class PortalIssueViewView(APIView):
    authentication_classes = (TokenAuthentication, SessionAuthentication)
    permission_classes = (IsAuthenticated,)
    throttle_classes = (UserRateThrottle,)

    def get(self, request, project_uuid, view_id):
        project = Projects.objects.get_project_by_uuid(project_uuid)
        if not project:
            return api_error(status.HTTP_404_NOT_FOUND, 'Project not found.')

        workspace = project.workspace
        # permission check
        username = request.user.username
        if not check_project_permission(username, workspace.owner):
            error_msg = 'Permission denied.'
            return api_error(status.HTTP_403_FORBIDDEN, error_msg)

        record = PortalIssueViews.objects.get_record(project_uuid)
        if not record:
            error_msg = 'The views does not exists.'
            return api_error(status.HTTP_404_NOT_FOUND, error_msg)

        try:
            view = PortalIssueViews.objects.get_view(project_uuid, view_id)
            if not view:
                return api_error(status.HTTP_404_NOT_FOUND, 'View not found.')
        except Exception as e:
            logger.exception(e)
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, 'Internal Server Error')

        return Response({'view': view})

    def put(self, request, project_uuid, view_id):
        view_data = request.data.get('view_data', None)
        if not view_data:
            error_msg = 'view_data is invalid.'
            return api_error(status.HTTP_400_BAD_REQUEST, error_msg)
        
        project = Projects.objects.get_project_by_uuid(project_uuid)
        if not project:
            return api_error(status.HTTP_404_NOT_FOUND, 'Project not found.')

        username = request.user.username
        if not check_project_permission(username, project.workspace.owner):
            error_msg = 'Permission denied.'
            return api_error(status.HTTP_403_FORBIDDEN, error_msg)

        try:
            PortalIssueViews.objects.update_view(project_uuid, view_id, view_data)
        except Exception as e:
            logger.exception(e)
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, 'Internal Server Error')

        return Response({'success': True})

    def delete(self, request, project_uuid, view_id):
        project = Projects.objects.get_project_by_uuid(project_uuid)
        if not project:
            return api_error(status.HTTP_404_NOT_FOUND, 'Project not found.')

        workspace = project.workspace
        username = request.user.username
        if not check_project_permission(username, workspace.owner):
            error_msg = 'Permission denied.'
            return api_error(status.HTTP_403_FORBIDDEN, error_msg)
            
        record = PortalIssueViews.objects.get_record(project_uuid)
        if not record:
            error_msg = 'The views does not exists.'
            return api_error(status.HTTP_404_NOT_FOUND, error_msg)

        # check view exist
        if view_id not in record.views_ids:
            error_msg = f'view_id {view_id} does not exists.'
            return api_error(status.HTTP_400_BAD_REQUEST, error_msg)

        try:
            PortalIssueViews.objects.delete_view(project_uuid, view_id)
        except Exception as e:
            logger.exception(e)
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, 'Internal Server Error')

        return Response({'success': True})


class PortalIssueViewsMoveView(APIView):
    authentication_classes = (TokenAuthentication, SessionAuthentication)
    permission_classes = (IsAuthenticated,)
    throttle_classes = (UserRateThrottle,)

    def post(self, request, project_uuid):
        source_view_id = request.data.get('source_view_id')
        target_view_id = request.data.get('target_view_id')

        if not source_view_id or not target_view_id:
            return api_error(status.HTTP_400_BAD_REQUEST, 'Invalid parameters.')

        project = Projects.objects.get_project_by_uuid(project_uuid)
        if not project:
            return api_error(status.HTTP_404_NOT_FOUND, 'Project not found.')

        workspace = project.workspace
        username = request.user.username
        if not check_project_permission(username, workspace.owner):
            error_msg = 'Permission denied.'
            return api_error(status.HTTP_403_FORBIDDEN, error_msg)

        record = PortalIssueViews.objects.get_record(project_uuid)
        if not record:
            error_msg = 'The views does not exists.'
            return api_error(status.HTTP_404_NOT_FOUND, error_msg)

        # check dragged view exist
        if source_view_id and source_view_id not in record.views_ids:
            return api_error(status.HTTP_400_BAD_REQUEST, f'source_view_id {source_view_id} does not exists.')

        # check target view exist
        if target_view_id and target_view_id not in record.views_ids:
            return api_error(status.HTTP_400_BAD_REQUEST, f'target_view_id {target_view_id} does not exists.')

        try:
            results = PortalIssueViews.objects.move_view(project_uuid, source_view_id, target_view_id)
            if not results:
                return api_error(status.HTTP_400_BAD_REQUEST, 'move view failed')
        except Exception as e:
            logger.exception(e)
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, 'Internal Server Error')

        return Response({'success': True})


class PortalIssueViewsDuplicateView(APIView):
    authentication_classes = (TokenAuthentication, SessionAuthentication)
    permission_classes = (IsAuthenticated,)
    throttle_classes = (UserRateThrottle,)
    def post(self, request, project_uuid):
        view_id = request.data.get('view_id')
        if not view_id:
            error_msg = 'view_id invalid'
            return api_error(status.HTTP_400_BAD_REQUEST, error_msg)

        # resource check
        project = Projects.objects.get_project_by_uuid(project_uuid)
        if not project:
            error_msg = 'Project not found.'
            return api_error(status.HTTP_404_NOT_FOUND, error_msg)
        workspace = project.workspace

        # permission check
        username = request.user.username
        if not check_project_permission(username, workspace.owner):
            error_msg = 'Permission denied.'
            return api_error(status.HTTP_403_FORBIDDEN, error_msg)

        record = PortalIssueViews.objects.get_record(project_uuid)
        if not record:
            error_msg = 'The views does not exists.'
            return api_error(status.HTTP_404_NOT_FOUND, error_msg)
        if view_id not in record.views_ids:
            error_msg = 'view_id %s does not exists.' % view_id
            return api_error(status.HTTP_404_NOT_FOUND, error_msg)

        try:
            new_view = PortalIssueViews.objects.duplicate_view(view_id, record)
            if not new_view:
                return api_error(status.HTTP_400_BAD_REQUEST, 'duplicate view failed')
        except Exception as e:
            logger.exception(e)
            error_msg = 'Internal Server Error'
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, error_msg)

        return Response({'view': new_view})


class PortalIssueTrashAPIView(APIView):
    authentication_classes = (TokenAuthentication, SessionAuthentication)
    permission_classes = (IsAuthenticated,)
    throttle_classes = (UserRateThrottle,)

    @require_org_context
    def get(self, request, project_uuid):
        start = request.GET.get('start', 0)
        limit = request.GET.get('limit', 1000)
        try:
            start = int(start)
            limit = int(limit)
        except:
            start = 0
            limit = 1000

        if start < 0:
            error_msg = 'start invalid'
            return api_error(status.HTTP_400_BAD_REQUEST, error_msg)

        if limit < 0:
            error_msg = 'limit invalid'
            return api_error(status.HTTP_400_BAD_REQUEST, error_msg)

        # resource check
        project = Projects.objects.get_project_by_uuid(project_uuid)
        if not project:
            error_msg = 'Project not found.'
            return api_error(status.HTTP_404_NOT_FOUND, error_msg)
        workspace = project.workspace

        # permission check
        username = request.user.username
        if not check_project_permission(username, workspace.owner):
            error_msg = 'Permission denied.'
            return api_error(status.HTTP_403_FORBIDDEN, error_msg)

        seadb_api = SeaDBAPI()
        try:
            issues, columns = list_trash_portal_issues(seadb_api, project_uuid, start, limit)
        except Exception as e:
            logger.error(e)
            error_msg = 'Internal Server Error'
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, error_msg)
        ticket_pk_to_ticket_title = build_linked_ticket_titles_map(seadb_api, project_uuid, issues, columns, 'linked_ticket')
        return Response({
            'records': issues,
            'columns': columns,
            'ticket_pk_to_ticket_title': ticket_pk_to_ticket_title,
        })

    @require_org_context
    def put(self, request, project_uuid):
        issue_ids = request.data.get('issue_ids')
        if not issue_ids:
            error_msg = 'issue_ids is required.'
            return api_error(status.HTTP_400_BAD_REQUEST, error_msg)

        # resource check
        project = Projects.objects.get_project_by_uuid(project_uuid)
        if not project:
            error_msg = 'Project not found.'
            return api_error(status.HTTP_404_NOT_FOUND, error_msg)
        workspace = project.workspace

        # permission check
        username = request.user.username
        if not check_project_permission(username, workspace.owner):
            error_msg = 'Permission denied.'
            return api_error(status.HTTP_403_FORBIDDEN, error_msg)

        seadb_api = SeaDBAPI()
        update_rows = []
        now_datetime = datetime.datetime.now(datetime.UTC).isoformat()
        for issue_id in issue_ids:
            updated_row = {
                SchemaTables.PORTAL_ISSUES.column.modified_time.name: now_datetime,
                SchemaTables.PORTAL_ISSUES.column.deleted.name: False,
            }
            update_rows.append({
                'pk': int(issue_id),
                'row': updated_row,
            })

        if update_rows:
            try:
                seadb_api.update_rows(project_uuid, SchemaTables.PORTAL_ISSUES.table_name(), update_rows)
            except Exception as e:
                logger.exception(e)
                error_msg = 'Internal Server Error'
                return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, error_msg)

        if update_rows:
            send_portal_issue_update_msg(project_uuid, updated=len(update_rows))

        return Response({'success': True})
