# -*- coding: utf-8 -*-
import os
import logging
from email.utils import formatdate

from django.utils import timezone
from django.http import FileResponse, HttpResponseNotModified

from rest_framework.views import APIView
from rest_framework.authentication import SessionAuthentication
from rest_framework import status
from rest_framework.response import Response

from seahub import settings
from seahub.api2.authentication import TokenAuthentication
from seahub.api2.throttling import UserRateThrottle
from seahub.api2.utils import api_error
from seahub.portal.permissions import (
    PortalFilePermission,
    PortalUploadPermission,
    can_access_portal_issue,
    get_portal_tmp_upload_owner_id,
)
from seahub.portal.portal_utils import get_portal_issue
from seahub.portal.utils import portal_endpoint
from seahub.portal.models import PortalChatSessions
from seahub.project.utils import check_project_admin_permission
from seahub.project.seadb_api import SeaDBAPI
from seahub.utils.storage import (
    FileNotFound,
    get_project_file,
    get_project_file_metadata,
    get_attachment_file_response,
    get_owned_tmp_upload_file_path,
    get_tmp_upload_url_path,
    if_none_match_hit,
    upload_file_to_tmp_dir,
)
from seahub.project.constants import IMAGE_EXTS
from seahub.utils import gen_file_etag_and_modified_time


logger = logging.getLogger(__name__)

PORTAL_VISIBLE_ATTACHMENT_PREFIXES = (
    'attachments/portal-chat/',
    'portal/portal-issues/',
    'attachments/knowledgebase/',
)


class PortalUploadFileView(APIView):
    authentication_classes = (TokenAuthentication, SessionAuthentication)
    permission_classes = (PortalUploadPermission,)
    throttle_classes = (UserRateThrottle,)

    @portal_endpoint
    def post(self, request, project_uuid):
        file = request.FILES.get('file', None)
        if not file:
            return api_error(status.HTTP_400_BAD_REQUEST, 'file not found.')

        if file.name.split('.')[-1] in IMAGE_EXTS and file.size > 1024 * 1024 * settings.PROJECT_IMAGE_MAX_SIZE:
            return api_error(
                status.HTTP_400_BAD_REQUEST,
                'Image size cannot exceed %s Mb.' % settings.PROJECT_IMAGE_MAX_SIZE,
            )
        if file.size > 1024 * 1024 * settings.PROJECT_FILE_MAX_SIZE:
            return api_error(
                status.HTTP_400_BAD_REQUEST,
                'File size cannot exceed %s Mb.' % settings.PROJECT_FILE_MAX_SIZE,
            )

        try:
            owner_id = get_portal_tmp_upload_owner_id(request, project_uuid)
            if not owner_id:
                return api_error(status.HTTP_403_FORBIDDEN, 'Permission denied.')
            tmp_upload_file_path = upload_file_to_tmp_dir(
                project_uuid, file, owner_type='portal', owner_id=owner_id,
            )
            rel = get_tmp_upload_url_path(project_uuid, tmp_upload_file_path, 'portal', owner_id)
            file_url = f'/upload-file/portal/{project_uuid}/{rel}'
        except Exception as e:
            logger.error(e)
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, 'Internal Server Error')

        return Response({'url': file_url}, status=status.HTTP_201_CREATED)


class GetPortalUploadFileView(APIView):
    authentication_classes = (TokenAuthentication, SessionAuthentication)
    permission_classes = (PortalUploadPermission,)
    throttle_classes = (UserRateThrottle,)

    @portal_endpoint
    def get(self, request, project_uuid, file_path):
        owner_id = get_portal_tmp_upload_owner_id(request, project_uuid)
        if not owner_id:
            return api_error(status.HTTP_404_NOT_FOUND, 'File not exist.')
        try:
            tmp_upload_file_path = get_owned_tmp_upload_file_path(
                project_uuid, file_path, 'portal', owner_id,
            )
        except ValueError:
            return api_error(status.HTTP_404_NOT_FOUND, 'File not exist.')
        if not os.path.isfile(tmp_upload_file_path):
            return api_error(status.HTTP_404_NOT_FOUND, 'File not exist.')

        etag, last_modified_time = gen_file_etag_and_modified_time(tmp_upload_file_path)
        is_download = request.query_params.get('download') == '1'
        if not is_download and if_none_match_hit(request, etag):
            not_modified = HttpResponseNotModified()
            not_modified['Cache-Control'] = 'no-store'
            return not_modified

        response = get_attachment_file_response(
            open(tmp_upload_file_path, 'rb'),
            file_path,
            force_download=is_download,
            download_filename=request.query_params.get('filename') if is_download else None,
        )
        response['Cache-Control'] = 'no-store'
        response['ETag'] = etag
        response['Last-Modified'] = formatdate(int(last_modified_time), usegmt=True)
        return response


class PortalFileView(APIView):
    authentication_classes = (TokenAuthentication, SessionAuthentication)
    permission_classes = (PortalFilePermission,)
    throttle_classes = (UserRateThrottle,)

    @portal_endpoint
    def get(self, request, project_uuid, file_path):
        if not any(file_path.startswith(prefix) for prefix in PORTAL_VISIBLE_ATTACHMENT_PREFIXES):
            return api_error(status.HTTP_403_FORBIDDEN, 'Permission denied.')

        if file_path.startswith('portal/portal-issues/'):
            path_parts = file_path.split('/', 3)
            try:
                issue_id = int(path_parts[2])
            except (IndexError, TypeError, ValueError):
                return api_error(status.HTTP_404_NOT_FOUND, 'File not exist')
            try:
                issue, _metadata = get_portal_issue(SeaDBAPI(), project_uuid, issue_id)
            except Exception:
                logger.exception('Failed to authorize portal issue attachment: project=%s issue=%s', project_uuid, issue_id)
                return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, 'Internal Server Error')
            if not issue or not can_access_portal_issue(request, request.project, issue):
                return api_error(status.HTTP_404_NOT_FOUND, 'File not exist')
        elif file_path.startswith('attachments/portal-chat/'):
            path_parts = file_path.split('/')
            if len(path_parts) != 5 or not all(path_parts[2:]):
                return api_error(status.HTTP_404_NOT_FOUND, 'File not exist')

            session_uuid = path_parts[2]
            session = PortalChatSessions.objects.filter(
                project_uuid=project_uuid,
                session_uuid=session_uuid,
            ).first()
            if not session:
                return api_error(status.HTTP_404_NOT_FOUND, 'File not exist')

            is_project_admin = (
                getattr(request.user, 'is_authenticated', False)
                and check_project_admin_permission(
                    request.user.username, request.project.workspace.owner
                )
            )
            if not is_project_admin:
                if session.username != request.identity['username']:
                    return api_error(status.HTTP_404_NOT_FOUND, 'File not exist')

        try:
            s3_meta = get_project_file_metadata(project_uuid, file_path)
        except FileNotFound:
            return api_error(status.HTTP_404_NOT_FOUND, 'File not exist')
        except Exception as e:
            logger.error(e)
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, 'Internal Server Error')

        etag = s3_meta.get('ETag')
        is_download = request.query_params.get('download') == '1'
        if etag and not is_download and if_none_match_hit(request, etag):
            not_modified = HttpResponseNotModified()
            not_modified['Cache-Control'] = 'max-age=604800, private'
            return not_modified

        try:
            file = get_project_file(project_uuid, file_path)
        except Exception as e:
            logger.error(e)
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, 'Internal Server Error')

        response = get_attachment_file_response(
            file,
            file_path,
            force_download=is_download,
            download_filename=request.query_params.get('filename') if is_download else None,
        )
        response['Cache-Control'] = 'max-age=604800, private'
        if etag:
            response['ETag'] = etag
        if s3_meta.get('LastModified'):
            response['Last-Modified'] = formatdate(int(s3_meta['LastModified'].timestamp()), usegmt=True)
        else:
            response['Last-Modified'] = formatdate(int(timezone.now().timestamp()), usegmt=True)
        return response
