from seahub.seadb_models.utils import (
    list_confluence_record_details, list_connection_view_records,
    list_discord_thread_record_details, list_discourse_forum_replies_records,
    list_email_record_details, list_general_task_record_details,
    list_github_issue_record_details, list_jira_issue_record_details,
    list_linear_issue_record_details, list_notion_record_details,
    list_seafile_record_details, list_site_record_details,
)

from .constants import ConnectionType
from .models import ConnectionsViews, ProjectConnections


def _parse_pagination(params, first_key, second_key, first_default, second_default):
    try:
        return int(params.get(first_key, first_default)), int(params.get(second_key, second_default))
    except (TypeError, ValueError):
        return first_default, second_default


def list_project_connections(project_uuid, params, **serialization_options):
    page, per_page = _parse_pagination(params, 'page', 'per_page', 1, 100)
    start = (page - 1) * per_page
    connections = ProjectConnections.objects.filter(project_uuid=project_uuid, deleted=False)[start:start + per_page]
    return [connection.to_dict(**serialization_options) for connection in connections]


def get_connection_view(project_uuid, connection, view_id):
    return ConnectionsViews.objects.get_view(project_uuid, connection, view_id)


def read_connection_view_records(seadb_api, project_uuid, connection, view, params):
    start, limit = _parse_pagination(params, 'start', 'limit', 0, 1000)
    return list_connection_view_records(seadb_api, project_uuid, connection, view, start, limit)


def read_connection_record_details(seadb_api, project_uuid, connection_type, connection_id, record_id):
    readers = {
        ConnectionType.CONFLUENCE.value: list_confluence_record_details,
        ConnectionType.DISCORD.value: list_discord_thread_record_details,
        ConnectionType.DISCOURSE_FORUM.value: list_discourse_forum_replies_records,
        ConnectionType.EMAIL.value: list_email_record_details,
        ConnectionType.GENERAL_TASK.value: list_general_task_record_details,
        ConnectionType.GITHUB_ISSUE.value: list_github_issue_record_details,
        ConnectionType.JIRA_ISSUE.value: list_jira_issue_record_details,
        ConnectionType.LINEAR.value: list_linear_issue_record_details,
        ConnectionType.NOTION.value: list_notion_record_details,
        ConnectionType.SEAFILE.value: list_seafile_record_details,
        ConnectionType.SITE.value: list_site_record_details,
    }
    reader = readers.get(connection_type)
    if reader is None:
        return None
    return reader(seadb_api, project_uuid, connection_id, record_id)
