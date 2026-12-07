import json
import logging
from datetime import datetime
from ipaddress import ip_address
from urllib.parse import urlsplit, urlunsplit

from django.conf import settings
from django.core.exceptions import DisallowedHost
from django.http.request import split_domain_port, validate_host
from django.utils import timezone
from django.utils.translation import gettext as _
from dateutil.relativedelta import relativedelta

from seahub.portal.custom_domain import normalize_portal_custom_domain
from seahub.portal.models import (
    PortalCustomer,
    PortalDomainAlias,
    ProjectExternalUser,
    get_preferred_portal_domain,
    get_service_portal_path,
)
from seahub.project.constants import ExtraSourceType, PORTAL_ISSUE_DISPLAY_ALL_COLUMNS
from seahub.seadb_models.models import SchemaTables
from seahub.seadb_models.utils import PORTAL_ISSUE_INTERNAL_COLUMN_NAMES
from seahub.utils import IS_EMAIL_CONFIGURED, is_valid_email, mq, uuid_str_to_32_chars, time_str_to_utc_time
from seahub.utils.mail import send_html_email_with_dj_template

PORTAL_ISSUE_COMMENT_COLUMNS = [
    '_pk', 'issue_id', 'content', 'creator', 'created_time', 'modified_time',
    'deleted', 'via_agent',
]
logger = logging.getLogger(__name__)


def get_portal_issue(seadb_api, project_uuid, issue_id):
    display_columns_join = ', '.join(PORTAL_ISSUE_DISPLAY_ALL_COLUMNS + list(PORTAL_ISSUE_INTERNAL_COLUMN_NAMES) + ['deleted'])
    sql = f"SELECT {display_columns_join} FROM `{SchemaTables.PORTAL_ISSUES.table_name()}` WHERE `_pk` = {issue_id}"
    res = seadb_api.query_rows(project_uuid, sql)
    rows = res.get('results')
    return rows[0] if rows else None, res.get('metadata')

def get_portal_issues(seadb_api, project_uuid, issue_ids):
    display_columns_join = ', '.join(PORTAL_ISSUE_DISPLAY_ALL_COLUMNS)
    issue_ids_str = ','.join(map(str, issue_ids))
    sql = f"SELECT {display_columns_join} FROM `{SchemaTables.PORTAL_ISSUES.table_name()}` WHERE `_pk` IN ({issue_ids_str})"
    res = seadb_api.query_rows(project_uuid, sql)
    rows = res.get('results')
    return rows, res.get('metadata')

def get_portal_issue_comments(seadb_api, project_uuid, issue_id, start, end):
    comment_columns_join = ', '.join(PORTAL_ISSUE_COMMENT_COLUMNS)
    issue_comments_sql = f"SELECT {comment_columns_join} FROM `{SchemaTables.PORTAL_ISSUE_COMMENTS.table_name()}` WHERE `issue_id` = {issue_id} AND `deleted` = False ORDER BY `_pk` ASC LIMIT {start}, {end}"
    issue_comments_data = seadb_api.query_rows(project_uuid, issue_comments_sql).get('results')
    return issue_comments_data

def get_portal_issue_comment_by_pk(seadb_api, project_uuid, issue_id, comment_id):
    comment_columns_join = ', '.join(PORTAL_ISSUE_COMMENT_COLUMNS)
    sql = f"SELECT {comment_columns_join} FROM `{SchemaTables.PORTAL_ISSUE_COMMENTS.table_name()}` WHERE `issue_id` = {issue_id} AND `_pk` = {comment_id} AND `deleted` = False"
    rows = seadb_api.query_rows(project_uuid, sql).get('results')
    return rows[0] if rows else None


def get_portal_issue_counts_group_by_column_name(seadb_api, project_uuid, column_name, column_type='single-select'):
    sql = (
        f"SELECT {column_name}, COUNT(*) AS count "
        f"FROM `{SchemaTables.PORTAL_ISSUES.table_name()}` "
        "WHERE (`deleted` = False OR `deleted` is NULL)"
        f"GROUP BY {column_name}"
    )
    res = seadb_api.query_rows(project_uuid, sql)
    rows = res.get('results') or []
    metadata = res.get('metadata')
    column = next((column for column in metadata if column['name'] == column_name), None)
    if not column:
        return [], {}
    column_data = (column.get('data') or {})
    options = column_data.get('options', []) or []
    # tags is array; others are scalar strings
    if column_type == 'multiple-select':
        option_name_to_option_count = {row.get(column_name)[0]: row.get('count') for row in rows if row.get(column_name)}
    else:
        option_name_to_option_count = {row.get(column_name): row.get('count') for row in rows if row.get(column_name)}
    for option in options:
        option['issues_count'] = option_name_to_option_count.get(option.get('name'), 0)
    return options, column


def filter_portal_issues_by_select(seadb_api, project_uuid, column_name, names):
    names_str = ', '.join(f"'{n}'" for n in names)
    display_columns_join = ', '.join(PORTAL_ISSUE_DISPLAY_ALL_COLUMNS)
    sql = (
        f"SELECT {display_columns_join} FROM `{SchemaTables.PORTAL_ISSUES.table_name()}` "
        f"WHERE `{column_name}` IN ({names_str}) AND (`deleted` = False OR `deleted` is NULL)"
    )
    res = seadb_api.query_rows(project_uuid, sql, convert_keys=False)
    issues = res.get('results')
    columns = res.get('metadata') or []
    return issues, columns


def check_portal_issue_comment_creation_interval(seadb_api, project_uuid, username, issue_id, deleted=False):
    """Limit portal issue comment creation to once every 30 seconds per creator per issue."""
    previous_comment_sql = (
        f"SELECT `_pk`, `created_time` FROM `{SchemaTables.PORTAL_ISSUE_COMMENTS.table_name()}` WHERE `creator` = '{username}' "
        f"AND `issue_id` = {issue_id} AND `deleted` = {deleted} "
        f"ORDER BY `_pk` DESC LIMIT 1"
    )
    previous_comment = seadb_api.query_rows(project_uuid, previous_comment_sql).get('results')
    if previous_comment:
        created_at = previous_comment[0].get('created_time')
        created_at = time_str_to_utc_time(created_at) if created_at else None
        if created_at and created_at > timezone.now() - relativedelta(seconds=30):
            return False

    return True


def send_portal_issue_update_msg(project_uuid, added=0, deleted=0, updated=0):
    try:
        normalized_project_uuid = uuid_str_to_32_chars(project_uuid)
        msg_content = json.dumps({
            'project_uuid': normalized_project_uuid,
            'added': int(added or 0),
            'deleted': int(deleted or 0),
            'updated': int(updated or 0),
        })

        if mq.publish('portal_issue_update', msg_content) > 0:
            logger.debug('Publish portal_issue_update event: %s', msg_content)
        else:
            logger.info('No one subscribed to portal_issue_update channel, event (%s) has not been send', msg_content)
    except Exception as e:
        logger.error('send portal issue update msg failed, error: %s', e)


def send_portal_issue_data_update_msg(project_uuid, record_id, event=None):
    try:
        msg_content = json.dumps({
            'event': event,
            'project_uuid': uuid_str_to_32_chars(project_uuid),
            'source_type': ExtraSourceType.PORTAL_ISSUE.value,
            'record_id': int(record_id),
        })
        if mq.publish('data_events', msg_content) > 0:
            logger.debug('Publish portal issue data event: %s', msg_content)
        else:
            logger.info('No one subscribed to data_events, event (%s) has not been sent', msg_content)
    except Exception as e:
        logger.error('send portal issue data event failed, error: %s', e)


def _parse_http_origin(url, *, require_public=True):
    if not isinstance(url, str):
        return None
    try:
        origin = urlsplit(url)
        if origin.scheme not in ('http', 'https') or not origin.netloc:
            return None
        if not require_public or (
            split_domain_port(origin.netloc)[0] and origin.port != 0 and _is_public_host(origin.hostname)
        ):
            return origin
    except ValueError:
        pass
    return None


def _is_public_host(hostname):
    hostname = hostname.rstrip('.')
    try:
        address = ip_address(hostname)
    except ValueError:
        if hostname.endswith(('.localhost', '.local', '.internal', '.lan', '.home.arpa')):
            return False
        return bool(normalize_portal_custom_domain(hostname, check_reserved=False))
    return address.is_global and not (address.is_multicast or address.is_reserved)


def _get_issue_url(project_uuid, issue_id, *, request=None):
    use_domain = settings.ENABLE_PORTAL_DOMAIN
    origin = _parse_http_origin(settings.SEAQA_WEB_SERVICE_URL, require_public=not use_domain)
    if use_domain:
        domain = get_preferred_portal_domain(project_uuid) if origin else ''
        return urlunsplit((origin.scheme, domain, f'/my-issues/{issue_id}/', '', '')) if domain else ''

    if not origin and request is not None:
        try:
            origin = _parse_http_origin(request.build_absolute_uri('/'))
        except (DisallowedHost, ValueError):
            return ''
        allowed_hosts = [host for host in settings.ALLOWED_HOSTS if host != '*']
        if origin and not validate_host(split_domain_port(origin.netloc)[0], allowed_hosts):
            return ''

    if not origin or not PortalDomainAlias.objects.get_by_project_uuid(project_uuid):
        return ''
    path = get_service_portal_path(project_uuid, 'my-issues', issue_id)
    return urlunsplit((origin.scheme, origin.netloc, path, '', ''))


def send_portal_issue_reply_notification(project, issue, reply_author, *, request=None):
    if not IS_EMAIL_CONFIGURED or project.deleted or issue.get('deleted'):
        return

    issue_id = issue.get('_pk')
    creator = issue.get('creator')
    customer_id = issue.get('customer_id')
    if not issue_id or not creator or creator == reply_author or not customer_id:
        return

    project_uuid = str(project.uuid)
    try:
        # Portal settings load chat helpers that also import ticket utilities.
        from seahub.portal.utils import get_portal_settings

        portal_settings = get_portal_settings(project)
        if not portal_settings['enable_portal'] or not portal_settings['enable_issue_reply_email']:
            return

        if not PortalCustomer.objects.filter(
            id=customer_id, project_uuid=project_uuid, status=PortalCustomer.STATUS_ACTIVE,
        ).exists():
            return

        submitter = ProjectExternalUser.objects.filter(
            username=creator, project_uuid=project_uuid, customer_id=customer_id, activated=True,
        ).first()
        if not submitter or not is_valid_email(submitter.email):
            return

        issue_url = _get_issue_url(project_uuid, issue_id, request=request)
        if not issue_url:
            logger.warning('Portal issue reply notification has no issue link.')

        portal_name = portal_settings['portal_name']
        portal_name = portal_name.strip() if isinstance(portal_name, str) else ''
        sent = send_html_email_with_dj_template(
            submitter.email,
            _('Your issue has a new reply'),
            'portal/issue_reply_email.html',
            context={
                'portal_logo': portal_settings.get('portal_logo', ''),
                'issue_id': issue_id,
                'issue_title': issue.get('title', ''),
                'issue_url': issue_url,
            },
            sender_name=portal_name or 'SeaTicket',
        )
        if not sent:
            logger.warning('Portal issue reply notification not sent: project=%s issue=%s', project_uuid, issue_id)
    except Exception:
        logger.exception('Failed to send portal issue reply notification: project=%s issue=%s', project_uuid, issue_id)
