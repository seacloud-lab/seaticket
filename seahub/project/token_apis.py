import logging

from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from seahub.api2.authentication import ProjectAPITokenAuthentication
from seahub.api2.throttling import AppRateThrottle, UserRateThrottle
from seahub.api2.utils import api_error
from seahub.utils.auth import AUTHORIZATION_PREFIX

from .connection_reads import (
    get_connection_view, list_project_connections, read_connection_record_details, read_connection_view_records,
)
from .models import ProjectAPIToken, ProjectConnections, Projects, Workspaces
from .search import parse_project_search, search_project_records
from .seadb_api import SeaDBAPI
from .utils import check_project_permission

logger = logging.getLogger(__name__)


def _get_project_token(request):
    parts = request.META.get('HTTP_AUTHORIZATION', '').split()
    if len(parts) == 2 and parts[0].lower() in AUTHORIZATION_PREFIX:
        return parts[1]
    return None


def _get_project_for_token(api_token, not_found='Project not found or deleted.'):
    try:
        token = ProjectAPIToken.objects.get_by_token(api_token)
    except Exception as e:
        logger.error('API token validation error: %s', e)
        return None, api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, 'Internal Server Error')
    if not token:
        return None, api_error(status.HTTP_403_FORBIDDEN, 'Invalid API token.')
    project = token.project
    if not project or project.deleted:
        return None, api_error(status.HTTP_404_NOT_FOUND, not_found)
    return project, None


def _parse_positive_id(value):
    if not value or not value.isascii() or not value.isdecimal():
        return None
    try:
        parsed = int(value)
    except ValueError:
        return None
    return parsed if parsed > 0 else None


def _parse_connection_lookup(params):
    if 'connection_id' in params:
        if 'name' in params or 'type' in params:
            return None, api_error(status.HTTP_400_BAD_REQUEST, 'Use connection_id or name and type, not both.')
        connection_id = _parse_positive_id(params['connection_id'])
        if connection_id is None:
            return None, api_error(status.HTTP_400_BAD_REQUEST, 'connection_id must be a positive integer.')
        return {'pk': connection_id}, None
    name = params.get('name')
    if not name:
        return None, api_error(status.HTTP_400_BAD_REQUEST, 'name is required.')
    connection_type = params.get('type')
    if not connection_type:
        return None, api_error(status.HTTP_400_BAD_REQUEST, 'type is required.')
    return {'name': name, 'type': connection_type}, None


def _get_active_connection(project, lookup, not_found):
    try:
        connection = ProjectConnections.objects.filter(
            project_uuid=project.uuid, deleted=False, is_active=True, **lookup,
        ).first()
    except Exception as e:
        logger.error('Error locating connection %s: %s', lookup, e)
        return None, api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, 'Internal Server Error')
    if not connection:
        message = (f'Active connection with id "{lookup["pk"]}" not found.' if 'pk' in lookup
                   else not_found.format(**lookup))
        return None, api_error(status.HTTP_404_NOT_FOUND, message)
    return connection, None


class ProjectSearchByTokenView(APIView):
    authentication_classes = (ProjectAPITokenAuthentication,)
    throttle_classes = (UserRateThrottle,)

    def post(self, request):
        token = getattr(request, 'project_api_token_obj', None)
        if token is None:
            return api_error(status.HTTP_403_FORBIDDEN, 'Permission denied.')
        project_uuid = str(token.project_id)
        if not project_uuid:
            return api_error(status.HTTP_400_BAD_REQUEST, 'project_uuid invalid.')

        try:
            search_type, params = parse_project_search(request, project_uuid)
        except ValueError as e:
            return api_error(status.HTTP_400_BAD_REQUEST, str(e))

        project = Projects.objects.get_project_by_uuid(project_uuid)
        if not project:
            return api_error(status.HTTP_404_NOT_FOUND, f'project {project_uuid} not found.')
        workspace = Workspaces.objects.get_workspace_by_id(project.workspace_id)
        if not workspace:
            return api_error(status.HTTP_404_NOT_FOUND, f'Workspace {project.workspace_id} not found.')
        if not check_project_permission(token.generated_by, workspace.owner) or not token.permission:
            return api_error(status.HTTP_403_FORBIDDEN, 'Permission denied.')

        params['username'] = token.generated_by
        results = search_project_records(request, project_uuid, search_type, params)
        return Response({'results': [] if results is None else results})


class ProjectConnectionListByTokenView(APIView):
    throttle_classes = (AppRateThrottle,)

    def get(self, request):
        api_token = _get_project_token(request)
        if not api_token:
            return api_error(status.HTTP_403_FORBIDDEN, 'Permission denied.')
        project, error = _get_project_for_token(api_token)
        if error is not None:
            return error
        records = list_project_connections(project.uuid, request.GET, include_config=False)
        return Response({'records': records})


class ProjectConnectionDetailByTokenView(APIView):
    throttle_classes = (AppRateThrottle,)

    def get(self, request):
        api_token = _get_project_token(request)
        if not api_token:
            return api_error(status.HTTP_403_FORBIDDEN, 'Permission denied.')
        lookup, error = _parse_connection_lookup(request.GET)
        if error is not None:
            return error
        view_id = request.GET.get('view_id')
        if not view_id:
            return api_error(status.HTTP_400_BAD_REQUEST, 'view_id is required.')
        project, error = _get_project_for_token(api_token, not_found='Project not found.')
        if error is not None:
            return error
        connection, error = _get_active_connection(project, lookup, 'connection "{name}" type "{type}" not found.')
        if error is not None:
            return error

        project_uuid = str(project.uuid)
        try:
            view = get_connection_view(project_uuid, connection, view_id)
            if not view:
                return api_error(status.HTTP_404_NOT_FOUND, f'Connection view with id "{view_id}" not found.')
            records, _ = read_connection_view_records(SeaDBAPI(), project_uuid, connection, view, request.GET)
        except Exception as e:
            logger.error('Error getting connection details: %s', e)
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, 'Internal Server Error')
        return Response({'records': records})


class ProjectConnectionRowDetailByTokenView(APIView):
    throttle_classes = (AppRateThrottle,)

    def get(self, request):
        api_token = _get_project_token(request)
        if not api_token:
            return api_error(status.HTTP_403_FORBIDDEN, 'Permission denied.')
        lookup, error = _parse_connection_lookup(request.GET)
        if error is not None:
            return error
        project, error = _get_project_for_token(api_token)
        if error is not None:
            return error
        connection, error = _get_active_connection(
            project, lookup, 'Active connection with name "{name}" and type "{type}" not found.',
        )
        if error is not None:
            return error
        if 'record_id' in request.GET and '_pk' in request.GET:
            return api_error(status.HTTP_400_BAD_REQUEST, 'Use record_id or _pk, not both.')
        record_id = _parse_positive_id(request.GET.get('record_id', request.GET.get('_pk')))
        if record_id is None:
            return api_error(status.HTTP_400_BAD_REQUEST, 'Provide a positive integer as record_id or _pk.')

        try:
            result = read_connection_record_details(
                SeaDBAPI(), str(project.uuid), connection.type, connection.id, record_id,
            )
        except Exception as e:
            logger.error('Error getting connection row details: %s', e)
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, 'Internal Server Error')
        if result is None:
            return api_error(status.HTTP_400_BAD_REQUEST, 'type invalid.')
        row_details, _, _ = result
        return Response({'row_details': row_details})
