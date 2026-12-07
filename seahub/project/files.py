# -*- coding: utf-8 -*-
import os
import logging
from email.utils import formatdate

from django.utils import timezone
from django.utils.translation import gettext as _
from django.http import FileResponse, HttpResponseNotModified

from rest_framework.views import APIView
from rest_framework.authentication import SessionAuthentication
from rest_framework.permissions import IsAuthenticated
from rest_framework import status
from rest_framework.response import Response

from seahub import settings
from seahub.api2.authentication import TokenAuthentication
from seahub.api2.throttling import UserRateThrottle
from seahub.api2.utils import api_error
from seahub.utils.decorators import require_org_context
from seahub.project.models import Projects
from seahub.project.utils import check_project_admin_permission, check_project_permission
from seahub.utils.storage import upload_file_to_tmp_dir, delete_file, get_owned_tmp_upload_file_path, get_tmp_upload_url_path, if_none_match_hit, get_project_file_metadata, get_project_file, get_attachment_file_response, FileNotFound
from seahub.project.constants import IMAGE_EXTS
from seahub.utils import gen_file_etag_and_modified_time


SEAQA_VERSION = getattr(settings, 'SEAQA_VERSION', 'Dev')


logger = logging.getLogger(__name__)


class ProjectUploadFileAPIView(APIView):
    authentication_classes = (TokenAuthentication, SessionAuthentication)
    permission_classes = (IsAuthenticated, )
    throttle_classes = (UserRateThrottle, )

    @require_org_context
    def post(self, request, project_uuid):
        """
        Upload a file to /tmp.
        TicketsAPIView and TicketCommentsAPIView upload files to S3.

        Permission:
        1. group member
        """
        # argument check
        file = request.FILES.get('file', None)
        if not file:
            error_msg = 'file not found.'
            return api_error(status.HTTP_400_BAD_REQUEST, error_msg)

        if file.name.split('.')[-1] in IMAGE_EXTS and file.size > 1024 * 1024 * settings.PROJECT_IMAGE_MAX_SIZE:
            error_msg = 'Image size cannot exceed %s Mb.' % settings.PROJECT_IMAGE_MAX_SIZE
            return api_error(status.HTTP_400_BAD_REQUEST, error_msg)
        if file.size > 1024 * 1024 * settings.PROJECT_FILE_MAX_SIZE:
            error_msg = 'File size cannot exceed %s Mb.' % settings.PROJECT_FILE_MAX_SIZE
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
            tmp_upload_file_path = upload_file_to_tmp_dir(
                project_uuid, file, owner_type='project', owner_id=username,
            )
            relative_path = get_tmp_upload_url_path(
                project_uuid, tmp_upload_file_path, 'project', username,
            )
            file_url = f'/upload-file/project/{project_uuid}/{relative_path}'
        except Exception as e:
            logger.error(e)
            error_msg = 'Internal Server Error'
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, error_msg)

        return Response({'url': file_url}, status=status.HTTP_201_CREATED)


class GetProjectUploadFileView(APIView):
    authentication_classes = (TokenAuthentication, SessionAuthentication)
    permission_classes = (IsAuthenticated, )
    throttle_classes = (UserRateThrottle, )

    @require_org_context
    def get(self, request, project_uuid, file_path):
        """
        Get a file from /tmp.

        Permission:
        1. group member
        """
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
            tmp_upload_file_path = get_owned_tmp_upload_file_path(
                project_uuid, file_path, 'project', username,
            )
        except ValueError:
            return api_error(status.HTTP_404_NOT_FOUND, 'File not exist.')
        if not os.path.isfile(tmp_upload_file_path):
            error_msg = 'File not exist.'
            return api_error(status.HTTP_404_NOT_FOUND, error_msg)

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


class ProjectFileAPIView(APIView):

    authentication_classes = (TokenAuthentication, SessionAuthentication)
    permission_classes = (IsAuthenticated, )
    throttle_classes = (UserRateThrottle, )

    @require_org_context
    def delete(self, request, project_uuid, file_path):
        """
        Permission:
        1. group admin
        """
        # resource check
        project = Projects.objects.get_project_by_uuid(project_uuid)
        if not project:
            error_msg = 'Project not found.'
            return api_error(status.HTTP_404_NOT_FOUND, error_msg)
        workspace = project.workspace

        # permission check
        username = request.user.username
        if not check_project_admin_permission(username, workspace.owner):
            error_msg = 'Permission denied.'
            return api_error(status.HTTP_403_FORBIDDEN, error_msg)

        try:
            delete_file(project_uuid, file_path)
        except Exception as e:
            logger.error(e)
            error_msg = 'Internal Server Error'
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, error_msg)

        return Response({'success': True})


class GetProjectFileView(APIView):

    authentication_classes = (TokenAuthentication, SessionAuthentication)
    permission_classes = (IsAuthenticated, )
    throttle_classes = (UserRateThrottle, )

    @require_org_context
    def get(self, request, project_uuid, file_path):
        """
        Permission:
        1. group member
        """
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
            s3_meta = get_project_file_metadata(project_uuid, file_path)
        except FileNotFound:
            error_msg = 'File not exist'
            return api_error(status.HTTP_404_NOT_FOUND, error_msg)
        except Exception as e:
            logger.error(e)
            error_msg = 'Internal Server Error'
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, error_msg)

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
            error_msg = 'Internal Server Error'
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, error_msg)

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
