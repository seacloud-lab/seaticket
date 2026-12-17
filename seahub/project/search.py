import logging

from rest_framework.views import APIView
from rest_framework.authentication import SessionAuthentication
from rest_framework.permissions import IsAuthenticated
from rest_framework import status
from rest_framework.response import Response

from seahub.api2.authentication import TokenAuthentication
from seahub.api2.throttling import UserRateThrottle
from seahub.api2.utils import api_error
from seahub.utils import is_org_context, uuid_str_to_32_chars
from seahub.utils.decorators import require_org_context
from seahub.utils.indexer import keyword_search, vector_search_with_text
from seahub.project.constants import ConnectionType
from seahub.project.models import Projects, ProjectConnections
from seahub.project.utils import check_project_permission, rank_vector_search_results
from seahub.seadb_models.utils import (
    list_tickets_by_search, list_documents_by_search, list_tickets_by_link_search, retrieve_vector_search_rerank_data,
)
from seahub.project.seadb_api import SeaDBAPI
from seahub.tickets.ticket_utils import build_linked_record_titles_map

logger = logging.getLogger(__name__)


def parse_project_search(request, project_uuid):
    query = request.data.get('query')
    if not query:
        raise ValueError('query invalid.')
    search_type = request.data.get('search_type', 'keyword_search')
    if search_type not in ('keyword_search', 'semantic_search'):
        raise ValueError('search_type invalid.')
    try:
        count = int(request.GET.get('count', '20'))
    except ValueError:
        count = 20
    extra_sources = request.data.get('extra_sources', [])
    if extra_sources and not isinstance(extra_sources, list):
        raise ValueError('extra_sources invalid.')
    connection_ids = request.data.get('connection_ids')
    if not connection_ids and not extra_sources:
        raise ValueError('sources invalid.')
    return search_type, {
        'project_uuid': uuid_str_to_32_chars(project_uuid),
        'query': query,
        'connection_ids': connection_ids,
        'extra_sources': extra_sources,
        'count': count,
        'time_from': request.data.get('time_from'),
        'time_to': request.data.get('time_to'),
    }


def search_project_records(request, project_uuid, search_type, params):
    if search_type == 'keyword_search':
        return keyword_search(params)
    results = vector_search_with_text(params)
    org_id = request.user.org.org_id if is_org_context(request) else -1
    results = retrieve_vector_search_rerank_data(SeaDBAPI(), params['project_uuid'], results)
    return rank_vector_search_results({'ai_summary': params['query']}, results, org_id, project_uuid)


class ProjectSearchView(APIView):
    authentication_classes = (TokenAuthentication, SessionAuthentication)
    permission_classes = (IsAuthenticated,)
    throttle_classes = (UserRateThrottle,)

    @require_org_context
    def post(self, request, project_uuid):
        try:
            search_type, params = parse_project_search(request, project_uuid)
        except ValueError as e:
            return api_error(status.HTTP_400_BAD_REQUEST, str(e))

        project = Projects.objects.get_project_by_uuid(project_uuid, include_deleted=False)
        if not project:
            return api_error(status.HTTP_404_NOT_FOUND, f'project {project_uuid} not found.')
        if not check_project_permission(request.user.username, project.workspace.owner):
            return api_error(status.HTTP_403_FORBIDDEN, 'Permission denied.')

        results = search_project_records(request, project_uuid, search_type, params)
        formatted_results = []
        for result in results:
            formatted = {
                'type': result['type'],
                '_id': result['_id'],
                'title': result['title'],
                'content': result['content'],
                'modified_time': result['modified_time'],
            }
            connection_id = result.get('connection_id')
            if connection_id:
                formatted['connection_id'] = connection_id
            formatted_results.append(formatted)
        return Response({'results': formatted_results})


class SearchTicketsView(APIView):
    authentication_classes = (TokenAuthentication, SessionAuthentication)
    permission_classes = (IsAuthenticated, )
    throttle_classes = (UserRateThrottle, )

    @require_org_context
    def get(self, request, project_uuid):
        """
        Permission:
        1. owner
        2. group member
        """
        # argument check
        query = request.GET.get('query', '')
        if not query:
            error_msg = 'query invalid'
            return api_error(status.HTTP_400_BAD_REQUEST, error_msg)
        limit = 50

        # resource check
        project = Projects.objects.get_project_by_uuid(project_uuid)
        if not project:
            error_msg = 'Project not found.'
            return api_error(status.HTTP_404_NOT_FOUND, error_msg)
        workspace = project.workspace

        # permission check, same as AI
        username = request.user.username
        if not check_project_permission(username, workspace.owner):
            error_msg = 'Permission denied.'
            return api_error(status.HTTP_403_FORBIDDEN, error_msg)

        # project_uuid, username, search_text, start, end
        try:
            seadb_api = SeaDBAPI()
            tickets, columns = list_tickets_by_link_search(seadb_api, project_uuid, query, 0, limit)
        except Exception as e:
            logger.error(e)
            import traceback
            traceback.print_exc()
            error_msg = 'Internal Server Error'
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, error_msg)

        linked_record_titles = build_linked_record_titles_map(seadb_api, project_uuid, tickets, columns)
        return Response({
            'tickets': tickets,
            'columns': columns,
            'linked_record_titles': linked_record_titles,
        })


class SearchTicketsAndDocumentsView(APIView):
    authentication_classes = (TokenAuthentication, SessionAuthentication)
    permission_classes = (IsAuthenticated, )
    throttle_classes = (UserRateThrottle, )

    @require_org_context
    def get(self, request, project_uuid):
        """
        Permission:
        1. owner
        2. group member
        """
        # argument check
        query = request.GET.get('query', '')
        limit = 100

        if query:
            limit = 50

        # resource check
        project = Projects.objects.get_project_by_uuid(project_uuid)
        if not project:
            error_msg = 'Project not found.'
            return api_error(status.HTTP_404_NOT_FOUND, error_msg)
        workspace = project.workspace

        # permission check, same as AI
        username = request.user.username
        if not check_project_permission(username, workspace.owner):
            error_msg = 'Permission denied.'
            return api_error(status.HTTP_403_FORBIDDEN, error_msg)

        # project_uuid, username, search_text, start, end
        try:
            seadb_api = SeaDBAPI()

            # ticket
            results = [
                {
                    '_pk': ticket.get('_pk'),
                    'title': ticket.get('title'),
                    'type': 'ticket'
                }
                for ticket in list_tickets_by_search(seadb_api, project_uuid, query, 0, limit)
            ]

            # documents, e.g., kb, site, seafile
            ## get useful connections
            documents_connections = ProjectConnections.objects.filter(project_uuid=project.uuid, type__in=[ConnectionType.SITE.value, ConnectionType.SEAFILE.value], deleted=False, is_active=True).values_list('id', 'type')
            documents_connection_id_type_map = {
                connection[0]: connection[1]
                for connection in documents_connections
            }

            ## get records
            limit -= len(results)
            if limit > 0:
                results += list_documents_by_search(seadb_api, project_uuid, documents_connection_id_type_map, query, limit)
        except Exception as e:
            logger.error(e)
            import traceback
            traceback.print_exc()
            error_msg = 'Internal Server Error'
            return api_error(status.HTTP_500_INTERNAL_SERVER_ERROR, error_msg)

        return Response({'results': results})
