import logging
import json
import re
from copy import deepcopy
from uuid import uuid4

from django.core import signing
from django.core.signing import BadSignature

from seahub.project.agent.action_executor import AgentActionExecutor
from seahub.project.constants import ConnectionType, ExtraSourceType
from seahub.project.models import ProjectConnections
from seahub.project.utils import (
    collect_github_issue_label_options,
    extract_email_addresses_to_display,
    get_current_table_metadata,
)
from seahub.seadb_models.email_seadb_api import EmailSeaDBAPI
from seahub.seadb_models.models import SchemaTables
from seahub.tickets.ticket_utils import get_ticket


logger = logging.getLogger(__name__)


def populate_email_reply_defaults(seadb_api, project_uuid, actions):
    """Resolve reply recipients from suggestion targets, regardless of the trigger event."""
    targets_by_connection = {}
    for action in actions:
        if action.get('tool_name') != 'suggest_reply' or action.get('target_item_type') != ConnectionType.EMAIL.value:
            continue
        action['default_reply_to'] = []
        try:
            connection_id, thread_id = map(int, str(action.get('target_item_id') or '').split('_', 1))
        except (TypeError, ValueError):
            continue
        if connection_id <= 0 or thread_id <= 0:
            continue
        targets_by_connection.setdefault(connection_id, {}).setdefault(thread_id, []).append(action)

    email_api = EmailSeaDBAPI(project_uuid, seadb_api=seadb_api)
    for connection_id, targets in targets_by_connection.items():
        try:
            connection = ProjectConnections.objects.get_connection_in_project_by_id(project_uuid, connection_id)
            if not connection or connection.type != ConnectionType.EMAIL.value:
                continue
            fallback_targets = {}
            for thread_id, target_actions in targets.items():
                for action in target_actions:
                    payload_to = AgentActionExecutor.reply_to_from_suggestion_payload(action.get('suggestion_payload'))
                    if payload_to:
                        action['default_reply_to'] = [
                            display_address
                            for address in payload_to
                            for display_address in extract_email_addresses_to_display(address)
                        ]
                    else:
                        fallback_targets.setdefault(thread_id, []).append(action)

            if not fallback_targets:
                continue
            emails_by_thread = email_api.get_emails_by_thread_ids(connection_id, list(fallback_targets))
            for thread_id, target_actions in fallback_targets.items():
                default_to = AgentActionExecutor.default_reply_to_from_emails(emails_by_thread.get(thread_id, []))
                default_to = [
                    display_address
                    for address in default_to
                    for display_address in extract_email_addresses_to_display(address)
                ]
                for action in target_actions:
                    action['default_reply_to'] = default_to
        except Exception:
            logger.exception('Failed to resolve email reply defaults for connection %s', connection_id)


def _update_action_status(seadb_api, project_uuid, action_id, row):
    """Update action status in SeaDB - shared helper for agent action views."""
    update_data = [{
        'pk': int(action_id),
        'row': row,
    }]
    seadb_api.update_rows(project_uuid, SchemaTables.AGENT_ACTIONS.table_name(), update_data)


def update_action_status_and_refresh_run(seadb_api, project_uuid, run_id, action_id, row):
    if run_id is None:
        return ''
    _update_action_status(seadb_api, project_uuid, action_id, row)
    return refresh_run_suggestions_status_safely(seadb_api, project_uuid, int(run_id))


def _parse_action_references(raw_references):
    if isinstance(raw_references, list):
        return raw_references
    if not raw_references:
        return []
    if not isinstance(raw_references, str):
        return []
    try:
        references = json.loads(raw_references)
    except Exception:
        return []
    return references if isinstance(references, list) else []

def _reformat_actions(actions):
    """Group tool calls and phase output by phase."""
    phases = {}
    for action in actions:
        phase = action.get('phase')
        if not phase:
            continue

        phase_actions = phases.setdefault(phase, {'actions': []})
        # A phase summary has no tool name and its action type equals the phase.
        # Tool calls stay in the step list even when tool_name is an empty string.
        action_type = action.get('type', action.get('action_type'))
        if not action.get('tool_name') and action_type == phase:
            phase_actions.update({
                'prompt': action.get('prompt'),
                'input': action.get('input'),
                'result': action.get('result'),
            })
        else:
            phase_actions['actions'].append(action)

    return phases

def _serialize_action(action, with_trace=False):
    """Serialize one agent_actions row for API responses."""
    data = {
        'id': action['_pk'],
        'type': action.get('action_type', ''),
        'tool_name': action.get('tool_name', ''),
        'result': action.get('result', ''),
        'status': action.get('status', ''),
        'suggestion_reason': action.get('suggestion_reason', ''),
        'suggestion_content': action.get('suggestion_content', ''),
        'suggestion_payload': action.get('suggestion_payload', ''),
        'references': _parse_action_references(action.get('references')),
        'statistics': action.get('statistics', ''),
        'created_at': action.get('created_at', ''),
        'executed_at': action.get('executed_at', ''),
        'target_item_type': action.get('target_item_type', ''),
        'target_item_id': action.get('target_item_id', ''),
        'target_item_title': action.get('target_item_title', ''),
    }
    if 'default_reply_to' in action:
        data['default_reply_to'] = action['default_reply_to']
    if with_trace:
        data.update({
            'phase': action.get('phase', ''),
            'prompt': action.get('prompt', ''),
            'input': action.get('input', ''),
            'step': action.get('step'),
            'tool_arguments': action.get('tool_arguments', ''),
            'observation': action.get('observation', ''),
        })
    return data


def _build_items_map_from_actions(actions, owner_source=None):
    """Build grouped items by owner (non-suggestion) or target (suggestion)."""
    owner_source = owner_source or {}
    items_map = {}
    for action in actions:
        source = owner_source
        if _is_suggestion_action(action) and action.get('target_item_type') and action.get('target_item_id'):
            source = {
                'source_type': action.get('target_item_type', ''),
                'source_id': action.get('target_item_id', ''),
                'source_title': action.get('target_item_title', ''),
            }
        key = (source.get('source_type', ''), source.get('source_id', ''))
        if key not in items_map:
            items_map[key] = {
                'source_type': key[0],
                'source_id': key[1],
                'source_title': source.get('source_title', ''),
                'actions': [],
            }
        items_map[key]['actions'].append(_serialize_action(action, with_trace=True))

    for item in items_map.values():
        item['actions'] = _reformat_actions(item['actions'])

    return items_map

def get_agent_run_detail(seadb_api, project_uuid, run_id):
    try:
        run_sql = "SELECT `_pk`, `status`, `owner_source_type`, `owner_source_id`, `owner_source_title`, " \
            "`suggestions_status`, `started_at`, `finished_at`, " \
            f"`error_message`, `event` FROM `{SchemaTables.AGENT_RUNS.table_name()}` WHERE `_pk` = {run_id}"
        run_result = seadb_api.query_rows(project_uuid, run_sql)
        runs = run_result.get('results', [])
        if not runs:
            raise ValueError('Run not found.')
        run = runs[0]

        actions_sql = "SELECT `_pk`, `run_id`, `target_item_type`, `target_item_id`, `target_item_title`, " \
            f"`action_type`, `tool_name`, `result`, `status`, `suggestion_reason`, `suggestion_content`, `suggestion_payload`, " \
            f"`phase`, `prompt`, `input`, `statistics`, `created_at`, `executed_at`, `references`, `step`, `tool_arguments`, `observation` FROM `{SchemaTables.AGENT_ACTIONS.table_name()}` " \
            f"WHERE `run_id` = {run_id} ORDER BY `created_at` ASC"
        actions_result = seadb_api.query_rows(project_uuid, actions_sql)
        actions = actions_result.get('results', [])
        populate_email_reply_defaults(seadb_api, project_uuid, actions)
        owner_source = {
            'source_type': run.get('owner_source_type', ''),
            'source_id': run.get('owner_source_id', ''),
            'source_title': run.get('owner_source_title', ''),
        }
        items_map = _build_items_map_from_actions(actions, owner_source=owner_source)

        return {
            'id': run['_pk'],
            'status': run.get('status', ''),
            'owner_source_type': run.get('owner_source_type', ''),
            'owner_source_id': run.get('owner_source_id', ''),
            'owner_source_title': run.get('owner_source_title', ''),
            'suggestions_status': run.get('suggestions_status', ''),
            'started_at': run.get('started_at', ''),
            'finished_at': run.get('finished_at', ''),
            'error_message': run.get('error_message', ''),
            'items': list(items_map.values()),
            'event': _parse_run_event(run.get('event')),
        }
    except Exception as e:
        logger.exception(e)
        raise

def _parse_run_event(raw_event):
    if not raw_event:
        return None
    if isinstance(raw_event, str):
        try:
            raw_event = json.loads(raw_event)
        except Exception:
            return None
    return raw_event if isinstance(raw_event, dict) else None


VISIBLE_LOG_ACTION_TYPES = ('prelude', 'analysis', 'suggestion')
SUGGESTION_ACTION_TYPE = 'suggestion'

RUN_STATUS_COMPLETED = 'completed'
RUN_STATUS_FAILED = 'failed'

ACTION_STATUS_PENDING = 'pending'
ACTION_STATUS_EXECUTING = 'executing'
ACTION_STATUS_FAILED = 'failed'
ACTION_STATUS_CANCELLED = 'cancelled'

SUGGESTIONS_STATUS_NONE = 'none'
SUGGESTIONS_STATUS_PENDING = 'pending'
SUGGESTIONS_STATUS_RESOLVED = 'resolved'
SUGGESTIONS_STATUS_FAILED = 'failed'

LOG_STATUS_PROCESSED = 'processed'
LOG_STATUS_UNPROCESSED = 'unprocessed'
LOG_STATUS = (LOG_STATUS_PROCESSED, LOG_STATUS_UNPROCESSED)
PORTAL_EMAIL_STATUS_UNAVAILABLE = 'unavailable'
AGENT_LOG_CURSOR_SALT = 'seahub.project.agent.logs'


def _is_suggestion_action(action):
    return action.get('action_type', '') == SUGGESTION_ACTION_TYPE


def _query_owned_runs(seadb_api, project_uuid, owner_source_id, owner_source_type):
    runs_table = SchemaTables.AGENT_RUNS.table_name()
    sql = (
        "SELECT `_pk`, `status`, `suggestions_status`, `started_at`, "
        "`finished_at`, `error_message`, `event`, "
        "`owner_source_type`, `owner_source_id`, `owner_source_title` "
        f"FROM `{runs_table}` "
        "WHERE `owner_source_id` = ? AND `owner_source_type` = ? "
        "ORDER BY `_pk` ASC"
    )
    runs = []
    batch_size = 1000
    while True:
        batch = seadb_api.query_rows(
            project_uuid, f'{sql} LIMIT {len(runs)}, {batch_size}',
            params=[owner_source_id, owner_source_type],
        ).get('results', [])
        runs.extend(batch)
        if len(batch) < batch_size:
            return runs


def _query_log_summary_rows(seadb_api, project_uuid, page, per_page, offset=None):
    if offset is None:
        offset = (page - 1) * per_page
    runs_table = SchemaTables.AGENT_RUNS.table_name()
    sql = (
        "SELECT `owner_source_id`, `owner_source_type`, "
        "MAX(`owner_source_title`) AS `owner_source_title`, "
        "COUNT(*) AS `num_of_runs`, "
        "MAX(`started_at`) AS `last_active_at` "
        f"FROM `{runs_table}` "
        "WHERE `owner_source_id` IS NOT NULL "
        "GROUP BY `owner_source_id`, `owner_source_type` "
        "ORDER BY `last_active_at` DESC, `owner_source_type` DESC "
        f"LIMIT {offset}, {per_page + 1}"
    )
    result = seadb_api.query_rows(project_uuid, sql)
    return result.get('results', [])


def _query_run_status_counts(seadb_api, project_uuid, summary_rows):
    """Count runs of the given owners bucketed by (status, suggestions_status).

    SeaDB does not support conditional aggregation (SUM(CASE WHEN ...)), so the
    counting is done here over one GROUP BY bucket query. Bucketing keeps the
    returned row count independent of how many runs an owner has.

    Example - two owners on the current page, five runs in total. Issue 1_9
    has three runs (2 completed without suggestions, 1 completed with resolved
    suggestions) and ticket 42 has two runs (1 still running with a pending
    suggestion, 1 completed with a pending suggestion):

        summary_rows = [
            {'owner_source_id': '1_9', 'owner_source_type': 'github_issue'},
            {'owner_source_id': '42',  'owner_source_type': 'ticket'},
        ]

    Bucket rows returned by SeaDB:

        ('1_9', 'github_issue', 'completed', 'none',     bucket_size=2)
        ('1_9', 'github_issue', 'completed', 'resolved', bucket_size=1)
        ('42',  'ticket',       'running',   'pending',  bucket_size=1)
        ('42',  'ticket',       'completed', 'pending',  bucket_size=1)

    Aggregated result:

        {
            ('1_9', 'github_issue'): {'incomplete_runs': 0, 'open_suggestion_runs': 0, 'resolved_runs': 1},
            ('42',  'ticket'):       {'incomplete_runs': 1, 'open_suggestion_runs': 1, 'resolved_runs': 0},
        }

    A run that has not finished counts only towards incomplete_runs: its
    suggestions_status is not final yet, so it must not also count as an open
    suggestion. The explicit LIMIT 0, 10000 is required because SeaDB silently
    caps queries without LIMIT at 100 rows, and truncated buckets would corrupt
    the log badge status.
    """
    counts = {}
    failed_owners = set()
    owner_filters = []
    params = []
    for row in summary_rows:
        key = (row.get('owner_source_id', ''), row.get('owner_source_type', ''))
        counts[key] = {'incomplete_runs': 0, 'open_suggestion_runs': 0, 'resolved_runs': 0}
        owner_filters.append("(`owner_source_id` = ? AND `owner_source_type` = ?)")
        params.extend([key[0], key[1]])
    if not owner_filters:
        return counts

    runs_table = SchemaTables.AGENT_RUNS.table_name()
    sql = (
        "SELECT `owner_source_id`, `owner_source_type`, `status`, `suggestions_status`, "
        "COUNT(*) AS `bucket_size` "
        f"FROM `{runs_table}` "
        f"WHERE {' OR '.join(owner_filters)} "
        "GROUP BY `owner_source_id`, `owner_source_type`, `status`, `suggestions_status` "
        "LIMIT 0, 10000"
    )
    result = seadb_api.query_rows(project_uuid, sql, params=params)
    for row in result.get('results', []):
        key = (row.get('owner_source_id', ''), row.get('owner_source_type', ''))
        if key not in counts:
            continue
        bucket_size = int(row.get('bucket_size') or 0)
        run_status = str(row.get('status') or '').strip()
        if run_status == RUN_STATUS_FAILED:
            failed_owners.add(key)
            continue
        if run_status != RUN_STATUS_COMPLETED:
            counts[key]['incomplete_runs'] += bucket_size
            continue
        suggestions_status = str(row.get('suggestions_status') or '').strip()
        if suggestions_status not in (SUGGESTIONS_STATUS_NONE, SUGGESTIONS_STATUS_RESOLVED):
            counts[key]['open_suggestion_runs'] += bucket_size
        elif suggestions_status == SUGGESTIONS_STATUS_RESOLVED:
            counts[key]['resolved_runs'] += bucket_size
    if failed_owners:
        _count_failed_run_suggestions(seadb_api, project_uuid, failed_owners, counts)
    return counts


def _count_failed_run_suggestions(seadb_api, project_uuid, owners, counts):
    """Failed runs can have a placeholder suggestions_status; inspect their actions.

    Page runs and bucket suggestion statuses to avoid SeaDB's default row limit.
    Reads do not overwrite the stored execution result or suggestion summary.
    """
    owner_filters = []
    params = []
    for owner_source_id, owner_source_type in sorted(owners):
        owner_filters.append("(`owner_source_id` = ? AND `owner_source_type` = ?)")
        params.extend([owner_source_id, owner_source_type])
    offset = 0
    batch_size = 1000
    while True:
        sql = (
            "SELECT `_pk`, `owner_source_id`, `owner_source_type` "
            f"FROM `{SchemaTables.AGENT_RUNS.table_name()}` "
            f"WHERE `status` = '{RUN_STATUS_FAILED}' AND ({' OR '.join(owner_filters)}) "
            f"ORDER BY `_pk` ASC LIMIT {offset}, {batch_size}"
        )
        runs = seadb_api.query_rows(project_uuid, sql, params=params).get('results', [])
        if not runs:
            break
        run_ids = ','.join(str(int(run['_pk'])) for run in runs)
        suggestion_sql = (
            "SELECT `run_id`, `status` "
            f"FROM `{SchemaTables.AGENT_ACTIONS.table_name()}` "
            f"WHERE `run_id` IN ({run_ids}) AND `action_type` = '{SUGGESTION_ACTION_TYPE}' "
            "GROUP BY `run_id`, `status` LIMIT 0, 10000"
        )
        statuses = {}
        for action in seadb_api.query_rows(project_uuid, suggestion_sql).get('results', []):
            statuses.setdefault(int(action['run_id']), []).append(action.get('status', ''))
        for run in runs:
            key = (run.get('owner_source_id', ''), run.get('owner_source_type', ''))
            suggestions_status = _calculate_suggestions_status(statuses.get(int(run['_pk']), []))
            if suggestions_status in (SUGGESTIONS_STATUS_PENDING, SUGGESTIONS_STATUS_FAILED):
                counts[key]['open_suggestion_runs'] += 1
            elif suggestions_status == SUGGESTIONS_STATUS_RESOLVED:
                counts[key]['resolved_runs'] += 1
        if len(runs) < batch_size:
            break
        offset += len(runs)


def _calculate_suggestions_status(suggestion_statuses):
    normalized_statuses = [
        str(action_status or '').strip()
        for action_status in suggestion_statuses
        if action_status is not None
    ]
    if not normalized_statuses:
        return SUGGESTIONS_STATUS_NONE
    if any(action_status in (ACTION_STATUS_PENDING, ACTION_STATUS_EXECUTING) for action_status in normalized_statuses):
        return SUGGESTIONS_STATUS_PENDING
    if any(action_status == ACTION_STATUS_FAILED for action_status in normalized_statuses):
        return SUGGESTIONS_STATUS_FAILED
    return SUGGESTIONS_STATUS_RESOLVED


def _refresh_run_suggestions_status(seadb_api, project_uuid, run_id):
    actions_table = SchemaTables.AGENT_ACTIONS.table_name()
    runs_table = SchemaTables.AGENT_RUNS.table_name()
    suggestion_sql = (
        "SELECT `status` "
        f"FROM `{actions_table}` "
        f"WHERE `run_id` = {int(run_id)} AND `action_type` = '{SUGGESTION_ACTION_TYPE}' "
        "GROUP BY `status` ORDER BY `status` ASC"
    )
    suggestion_statuses = []
    batch_size = 100
    while True:
        suggestion_rows = seadb_api.query_rows(
            project_uuid, f'{suggestion_sql} LIMIT {len(suggestion_statuses)}, {batch_size}',
        ).get('results', [])
        suggestion_statuses.extend(row.get('status', '') for row in suggestion_rows)
        if len(suggestion_rows) < batch_size:
            break
    suggestions_status = _calculate_suggestions_status(suggestion_statuses)
    seadb_api.update_rows(
        project_uuid,
        runs_table,
        [{'pk': int(run_id), 'row': {'suggestions_status': suggestions_status}}],
    )
    return suggestions_status


def refresh_run_suggestions_status_safely(seadb_api, project_uuid, run_id):
    try:
        return _refresh_run_suggestions_status(seadb_api, project_uuid, run_id)
    except Exception:
        logger.exception(
            'Failed to refresh suggestions_status for project %s run %s.',
            project_uuid,
            run_id,
        )
        return ''


def _calculate_log_status(summary_row):
    """Derive the log badge status from the aggregate counters of one summary row.

    Returns '' (no badge) while any run is incomplete or still has open
    suggestions, and 'processed' once all runs finished without open suggestions.
    """
    if not summary_row.get('num_of_runs'):
        return ''
    if summary_row.get('incomplete_runs'):
        return ''
    if summary_row.get('open_suggestion_runs'):
        return ''
    return LOG_STATUS_PROCESSED


def _build_agent_logs(summary_rows, status_counts):
    logs = []
    for row in summary_rows:
        key = (row.get('owner_source_id', ''), row.get('owner_source_type', ''))
        logs.append({
            'owner_source_id': row.get('owner_source_id', ''),
            'owner_source_type': row.get('owner_source_type', ''),
            'owner_source_title': row.get('owner_source_title', ''),
            'num_of_runs': row.get('num_of_runs', 0),
            'last_active_at': row.get('last_active_at'),
            'status': _calculate_log_status({
                'num_of_runs': row.get('num_of_runs', 0),
                **status_counts.get(key, {}),
            }),
        })
    return logs


def get_portal_email_processing_statuses(seadb_api, project_uuid, source_ids):
    """Use the latest run's execution status and isolate failed batches."""
    statuses = dict.fromkeys(source_ids, LOG_STATUS_UNPROCESSED)
    runs_table = SchemaTables.AGENT_RUNS.table_name()
    batch_size = 1000
    for offset in range(0, len(source_ids), batch_size):
        batch = source_ids[offset:offset + batch_size]
        placeholders = ', '.join('?' for _ in batch)
        # Run IDs follow creation order. Group by status to avoid returning the full history.
        sql = (
            "SELECT `owner_source_id`, `status`, MAX(`_pk`) AS `latest_run_id` "
            f"FROM `{runs_table}` "
            f"WHERE `owner_source_type` = ? AND `owner_source_id` IN ({placeholders}) "
            "GROUP BY `owner_source_id`, `status` LIMIT 0, 10000"
        )
        try:
            rows = seadb_api.query_rows(project_uuid, sql, params=[ConnectionType.EMAIL.value, *batch]).get('results', [])
            latest_run_ids = {}
            for row in rows:
                source_id = row['owner_source_id']
                run_id = int(row['latest_run_id'])
                if run_id <= latest_run_ids.get(source_id, -1):
                    continue
                latest_run_ids[source_id] = run_id
                run_status = str(row.get('status') or '').strip()
                statuses[source_id] = LOG_STATUS_PROCESSED if run_status == RUN_STATUS_COMPLETED else LOG_STATUS_UNPROCESSED
        except Exception:
            logger.exception('Failed to load portal email statuses for project %s at batch offset %s', project_uuid, offset)
            statuses.update(dict.fromkeys(batch, PORTAL_EMAIL_STATUS_UNAVAILABLE))

    return statuses


def _is_matched_log_status(log, log_status):
    if log_status == LOG_STATUS_PROCESSED:
        return log['status'] == LOG_STATUS_PROCESSED
    if log_status == LOG_STATUS_UNPROCESSED:
        return log['status'] != LOG_STATUS_PROCESSED
    return False


def _load_agent_logs_cursor(project_uuid, status_filter, cursor):
    if not cursor:
        return 0
    try:
        payload = signing.loads(cursor, salt=AGENT_LOG_CURSOR_SALT)
    except (BadSignature, TypeError, ValueError):
        raise ValueError('Cursor is invalid.')

    source_offset = payload.get('source_offset')
    if (
        payload.get('project_uuid') != project_uuid
        or payload.get('status_filter') != status_filter
        or not isinstance(source_offset, int)
        or source_offset < 0
    ):
        raise ValueError('Cursor is invalid.')
    return source_offset


def _dump_agent_logs_cursor(project_uuid, status_filter, source_offset):
    return signing.dumps({
        'project_uuid': project_uuid,
        'status_filter': status_filter,
        'source_offset': source_offset,
    }, salt=AGENT_LOG_CURSOR_SALT)


def list_agent_logs(seadb_api, project_uuid, page=1, per_page=20, log_status='', cursor=None):
    if log_status in LOG_STATUS:
        return _list_agent_logs_by_status(seadb_api, project_uuid, per_page, log_status, cursor)

    summary_rows = _query_log_summary_rows(seadb_api, project_uuid, page, per_page)
    has_more = len(summary_rows) > per_page
    if has_more:
        summary_rows = summary_rows[:per_page]

    status_counts = _query_run_status_counts(seadb_api, project_uuid, summary_rows)
    logs = _build_agent_logs(summary_rows, status_counts)

    return {
        'logs': logs,
        'has_more': has_more,
        'next_cursor': None,
    }


def _list_agent_logs_by_status(seadb_api, project_uuid, per_page, status_filter, cursor):
    """Paginate the derived log status after loading source log batches.

    A log's status depends on the aggregate state of its runs, so it cannot be
    filtered in the source summary query. The signed cursor stores the source
    offset after the last returned matching log. We intentionally rescan any
    lookahead range when checking the next page so a log whose status changed
    after the previous request is not skipped.
    """
    matched_logs = []
    source_offset = _load_agent_logs_cursor(project_uuid, status_filter, cursor)
    next_cursor_offset = None

    while len(matched_logs) <= per_page:
        summary_rows = _query_log_summary_rows(seadb_api, project_uuid, 1, per_page, source_offset)
        has_more_source_rows = len(summary_rows) > per_page
        if has_more_source_rows:
            summary_rows = summary_rows[:per_page]

        status_counts = _query_run_status_counts(seadb_api, project_uuid, summary_rows)
        logs = _build_agent_logs(summary_rows, status_counts)
        for index, log in enumerate(logs):
            if not _is_matched_log_status(log, status_filter):
                continue
            matched_logs.append(log)
            if len(matched_logs) <= per_page:
                next_cursor_offset = source_offset + index + 1
            if len(matched_logs) > per_page:
                break
        else:
            source_offset += len(summary_rows)

        if len(matched_logs) > per_page or not has_more_source_rows:
            break

    has_more = len(matched_logs) > per_page
    logs = matched_logs[:per_page]
    next_cursor = None
    if has_more:
        next_cursor = _dump_agent_logs_cursor(
            project_uuid,
            status_filter,
            next_cursor_offset,
        )

    return {
        'logs': logs,
        'has_more': has_more,
        'next_cursor': next_cursor,
    }


def _query_log_actions_by_runs(seadb_api, project_uuid, run_ids):
    """Fetch all visible actions of the given runs.

    Runs are strictly owned by the queried item, so every suggestion inside
    them belongs to this log.
    """
    if not run_ids:
        return []
    actions_table = SchemaTables.AGENT_ACTIONS.table_name()
    run_ids_str = ','.join(map(str, run_ids))
    action_types_str = ','.join(f"'{action_type}'" for action_type in VISIBLE_LOG_ACTION_TYPES)

    sql = (
        "SELECT `_pk`, `run_id`, `action_type`, `tool_name`, `result`, `status`, "
        "`suggestion_reason`, `suggestion_content`, `suggestion_payload`, `references`, "
        "`target_item_type`, `target_item_id`, `target_item_title`, "
        "`created_at`, `executed_at` "
        f"FROM `{actions_table}` "
        f"WHERE `run_id` IN ({run_ids_str}) "
        f"AND `action_type` IN ({action_types_str}) "
        "ORDER BY `run_id` ASC, `_pk` ASC"
    )
    actions = []
    batch_size = 1000
    while True:
        batch = seadb_api.query_rows(
            project_uuid, f'{sql} LIMIT {len(actions)}, {batch_size}',
        ).get('results', [])
        actions.extend(batch)
        if len(batch) < batch_size:
            return actions


def get_agent_log_runs(seadb_api, project_uuid, owner_source_id, owner_source_type):
    runs = _query_owned_runs(seadb_api, project_uuid, owner_source_id, owner_source_type)
    if not runs:
        raise ValueError('Item not found.')

    run_ids = [int(run['_pk']) for run in runs if run.get('_pk') is not None]
    actions = _query_log_actions_by_runs(seadb_api, project_uuid, run_ids)
    populate_email_reply_defaults(seadb_api, project_uuid, actions)

    actions_by_run = {}
    for action in actions:
        run_id = action.get('run_id')
        if run_id is None:
            continue
        run_id = int(run_id)
        actions_by_run.setdefault(run_id, []).append(_serialize_action(action))

    for run in runs:
        if run.get('status') == RUN_STATUS_FAILED:
            run['suggestions_status'] = _calculate_suggestions_status([
                action.get('status', '')
                for action in actions_by_run.get(int(run['_pk']), [])
                if action.get('type') == SUGGESTION_ACTION_TYPE
            ])

    return {
        'runs': [{
            'id': run['_pk'],
            'status': run.get('status', ''),
            'suggestions_status': run.get('suggestions_status', ''),
            'owner_source_type': run.get('owner_source_type', ''),
            'owner_source_id': run.get('owner_source_id', ''),
            'owner_source_title': run.get('owner_source_title', ''),
            'started_at': run.get('started_at'),
            'finished_at': run.get('finished_at'),
            'error_message': run.get('error_message'),
            'event': _parse_run_event(run.get('event')),
            'actions': actions_by_run.get(int(run['_pk']), []),
        } for run in runs],
    }


def cancel_agent_log_pending_actions(seadb_api, project_uuid, owner_source_id, owner_source_type, result_message, executed_at):
    """Cancel pending actions and failed suggestions owned by one log item.

    Keep failed suggestions' results and execution times for diagnosis.
    """
    runs = _query_owned_runs(seadb_api, project_uuid, owner_source_id, owner_source_type)
    if not runs:
        raise ValueError('Item not found.')

    run_ids = [int(run['_pk']) for run in runs if run.get('_pk') is not None]
    if not run_ids:
        return get_agent_log_runs(seadb_api, project_uuid, owner_source_id, owner_source_type)

    actions_table = SchemaTables.AGENT_ACTIONS.table_name()
    run_ids_str = ','.join(map(str, run_ids))
    sql = (
        "SELECT `_pk`, `run_id`, `status` "
        f"FROM `{actions_table}` "
        f"WHERE `run_id` IN ({run_ids_str}) AND ("
        f"`status` = '{ACTION_STATUS_PENDING}' OR "
        f"(`action_type` = '{SUGGESTION_ACTION_TYPE}' AND `status` = '{ACTION_STATUS_FAILED}'))"
    )
    batch_size = 100
    last_action_id = None
    updated_run_ids = set()
    while True:
        cursor_filter = f' AND `_pk` > {last_action_id}' if last_action_id is not None else ''
        cancellable_actions = seadb_api.query_rows(
            project_uuid, f'{sql}{cursor_filter} ORDER BY `_pk` ASC LIMIT 0, {batch_size}',
        ).get('results', [])
        if not cancellable_actions:
            break
        seadb_api.update_rows(
            project_uuid,
            actions_table,
            [{
                'pk': int(action['_pk']),
                'row': {
                    'status': ACTION_STATUS_CANCELLED,
                    **({
                        'result': result_message,
                        'executed_at': executed_at,
                    } if action.get('status') != ACTION_STATUS_FAILED else {}),
                },
            } for action in cancellable_actions],
        )
        updated_run_ids.update(int(action['run_id']) for action in cancellable_actions)
        last_action_id = max(int(action['_pk']) for action in cancellable_actions)
        if len(cancellable_actions) < batch_size:
            break

    for run_id in sorted(updated_run_ids):
        refresh_run_suggestions_status_safely(seadb_api, project_uuid, run_id)

    return get_agent_log_runs(seadb_api, project_uuid, owner_source_id, owner_source_type)


_GITHUB_ISSUE_TYPE_COLOR_MAP = {
    'gray': '#5A5F66',
    'blue': '#E0F0FF',
    'green': '#E0F9E5',
    'yellow': '#FFF9D0',
    'orange': '#FFE8D6',
    'red': '#FFE8E8',
    'pink': '#FADADD',
    'purple': '#F3E5F5',
}

def sync_issue_type_column_options(seadb_api, project_uuid, connection_id, github_api, owner, repo):
    """Mirror the seaqa-indexer's `add_or_update_issue_type_column_options`."""
    github_issue_types = github_api.get_all_issue_types(owner, repo)

    base_metadata = seadb_api.get_base_metadata(project_uuid)
    tables = (base_metadata or {}).get('tables') or []
    table_name = SchemaTables.GITHUB_ISSUES.table_name(connection_id)
    table_meta = get_current_table_metadata(tables, table_name)
    if not table_meta:
        return 0, [], 0, 0

    issue_type_column = None
    for column in table_meta.get('columns') or []:
        if column.get('name') == SchemaTables.GITHUB_ISSUES.column.issue_type.name:
            issue_type_column = column
            break
    if not issue_type_column:
        return 0, [], 0, 0

    table_id = table_meta.get('id')
    column_key = issue_type_column.get('key')
    existing_options = ((issue_type_column.get('data') or {}).get('options')) or []
    old_type_id_to_option = {}
    old_type_names = set()
    for opt in existing_options:
        type_id = opt.get('type_id')
        type_name = opt.get('name')
        if type_name:
            old_type_names.add(type_name)
        if type_id:
            old_type_id_to_option[type_id] = opt

    new_type_ids = set()
    need_added_options = []
    # Each entry: (option_id, new_name_or_None, update_option_data_or_None, old_name)
    need_updated_options = []
    for gh_type in github_issue_types or []:
        gh_type_id = gh_type.get('id')
        gh_type_name = (gh_type.get('name') or '').strip()
        if not gh_type_id or not gh_type_name:
            continue
        gh_color_name = (gh_type.get('color') or '').lower()
        new_type_ids.add(gh_type_id)

        old_option = old_type_id_to_option.get(gh_type_id)
        if not old_option:
            need_added_options.append({
                'table_id': table_id,
                'column_key': column_key,
                'option_name': gh_type_name,
                'option_data': {
                    'color': _GITHUB_ISSUE_TYPE_COLOR_MAP.get(gh_color_name),
                    'type_id': gh_type_id,
                },
            })
            continue

        old_name = old_option.get('name')
        old_color = old_option.get('color')
        option_id = old_option.get('id')
        new_color = _GITHUB_ISSUE_TYPE_COLOR_MAP.get(gh_color_name)
        name_changed = gh_type_name != old_name
        color_changed = new_color != old_color
        if not name_changed and not color_changed:
            continue
        update_option_data = {
            'color': new_color,
            'type_id': gh_type_id,
        } if color_changed else None
        new_name = gh_type_name if name_changed else None
        need_updated_options.append(
            (option_id, new_name, update_option_data, old_name)
        )

    # Delete options whose type_id no longer exists on GitHub. Done first so
    # their names free up for any renames that would otherwise collide.
    deleted = 0
    need_deleted_type_ids = set(old_type_id_to_option.keys()) - new_type_ids
    if need_deleted_type_ids:
        deleted_option_ids = [
            old_type_id_to_option[tid].get('id') for tid in need_deleted_type_ids
        ]
        deleted_option_names = {
            old_type_id_to_option[tid].get('name') for tid in need_deleted_type_ids
        }
        old_type_names = old_type_names - deleted_option_names
        try:
            seadb_api.delete_column_option(project_uuid, {
                'table_id': table_id,
                'column_key': column_key,
                'option_ids': deleted_option_ids,
            })
            deleted = len(deleted_option_ids)
        except Exception as e:
            logger.warning(
                f'Failed to delete stale GitHub issue type options '
                f'(connection {connection_id}): {e}'
            )

    # Straight-forward updates first; rename collisions deferred.
    updated = 0
    conflict_updates = []
    for updated_option in need_updated_options:
        option_id, new_name, update_option_data, old_name = updated_option
        if new_name and new_name in old_type_names:
            conflict_updates.append(updated_option)
            continue
        try:
            seadb_api.update_column_option(project_uuid, {
                'table_id': table_id,
                'column_key': column_key,
                'option_id': option_id,
                'new_option_name': new_name,
                'update_option_data': update_option_data,
            })
            updated += 1
        except Exception as e:
            logger.warning(
                f'Failed to update GitHub issue type option "{old_name}" '
                f'(connection {connection_id}): {e}'
            )

    # Handle rename cycles (e.g. A->B, B->A) via a temporary name pass,
    # mirroring the indexer. For each conflicting rename, first rename the
    # option to a unique temp name, then to its final name in a second pass.
    temp_prefix = 'tmp'
    already_renamed = set()
    pending_final_renames = []
    for updated_option in conflict_updates:
        option_id, new_name, update_option_data, old_name = updated_option
        if new_name in already_renamed or old_name in already_renamed:
            # The other side of the cycle already went through the temp-name
            # dance; its final rename will reuse this slot.
            pending_final_renames.append(updated_option)
            continue
        temp_name = f'{temp_prefix}{option_id}'
        try:
            seadb_api.update_column_option(project_uuid, {
                'table_id': table_id,
                'column_key': column_key,
                'option_name': new_name,
                'new_option_name': temp_name,
                'update_option_data': update_option_data,
            })
            already_renamed.add(new_name)
            pending_final_renames.append(updated_option)
        except Exception as e:
            logger.warning(
                f'Failed to stage rename for GitHub issue type option '
                f'"{new_name}" (connection {connection_id}): {e}'
            )

    for updated_option in pending_final_renames:
        option_id, new_name, _update_option_data, old_name = updated_option
        try:
            seadb_api.update_column_option(project_uuid, {
                'table_id': table_id,
                'column_key': column_key,
                'option_id': option_id,
                'new_option_name': new_name,
            })
            updated += 1
        except Exception as e:
            logger.warning(
                f'Failed to finalize rename for GitHub issue type option '
                f'"{old_name}" -> "{new_name}" (connection {connection_id}): {e}'
            )

    added = 0
    added_names = []
    for option_payload in need_added_options:
        try:
            seadb_api.add_column_option(project_uuid, option_payload)
            added += 1
            added_names.append(option_payload['option_name'])
        except Exception as e:
            logger.warning(
                f'Failed to add GitHub issue type "{option_payload["option_name"]}" '
                f'to SeaDB (connection {connection_id}): {e}'
            )

    return added, added_names, updated, deleted


EVENT_REGENERATION_TOOLS = {
    'discord_thread_added': (
        'suggest_reply',
        'suggest_create_ticket',
        'suggest_link_existing_ticket',
    ),
    'discord_thread_message_added': (
        'suggest_reply',
        'suggest_create_ticket',
        'suggest_link_existing_ticket',
        'suggest_notify_assignee',
    ),
    'discourse_topic_added': (
        'suggest_reply',
        'suggest_create_ticket',
        'suggest_link_existing_ticket',
    ),
    'discourse_topic_comment_added': (
        'suggest_reply',
        'suggest_create_ticket',
        'suggest_link_existing_ticket',
        'suggest_notify_assignee',
    ),
    'email_message_added': (
        'suggest_reply',
        'suggest_create_ticket',
        'suggest_link_existing_ticket',
        'suggest_notify_assignee',
    ),
    'email_thread_added': (
        'suggest_reply',
        'suggest_create_ticket',
        'suggest_link_existing_ticket',
        'suggest_move_to_spam',
    ),
    'general_task_updated': (
        'suggest_close_ticket',
        'suggest_reply',
    ),
    'jira_issue_updated': (
        'suggest_close_ticket',
        'suggest_reply',
    ),
    'linear_issue_updated': (
        'suggest_close_ticket',
        'suggest_reply',
    ),
    'github_issue_added': (
        'suggest_modify_type',
        'suggest_assign_labels',
        'suggest_reply',
        'suggest_create_ticket',
        'suggest_link_existing_ticket',
    ),
    'github_issue_comment_added': (
        'suggest_reply',
        'suggest_create_ticket',
        'suggest_link_existing_ticket',
        'suggest_notify_assignee',
    ),
    'portal_issue_added': (
        'suggest_reply',
        'suggest_create_ticket',
        'suggest_link_existing_ticket',
    ),
    'portal_issue_comment_added': (
        'suggest_reply',
        'suggest_create_ticket',
        'suggest_link_existing_ticket',
        'suggest_notify_assignee',
    ),
    'ticket_due_soon': (
        'suggest_notify_assignee',
        'suggest_close_ticket',
    ),
    'ticket_over_due': (
        'suggest_notify_assignee',
        'suggest_close_ticket',
    ),
}

PAYLOAD_ALLOWED_FIELDS = {
    'suggest_assign_labels': ('suggested_labels',),
    'suggest_link_existing_ticket': ('related_ticket',),
    'suggest_modify_type': ('current_issue_type', 'suggested_type'),
    'suggest_reply': ('reply_to',),
}


class RegenerationValidationError(ValueError):
    pass


class RegenerationConflictError(RegenerationValidationError):
    pass


REGENERATION_FIELDS = (
    'tool_name', 'suggestion_content', 'suggestion_reason', 'suggestion_payload',
    'target_item_type', 'target_item_id', 'target_item_title',
)
TICKET_EXCLUSIVE_TOOLS = {'suggest_create_ticket', 'suggest_link_existing_ticket'}
ACTION_SUGGESTION_ID_RE = re.compile(r'action:[1-9][0-9]*')
SUGGESTION_ID_RE = re.compile(r'(action:[1-9][0-9]*|draft:[0-9a-f]{32})')


def _same_regeneration_fields(left, right):
    return all(left[field] == right[field] for field in REGENERATION_FIELDS)


def _regeneration_key(draft):
    return tuple(str(draft.get(field) or '') for field in ('tool_name', 'target_item_type', 'target_item_id'))


def _regeneration_snapshot(row):
    snapshot = {
        field: deepcopy(row[field]) if row.get(field) is not None else ({} if field == 'suggestion_payload' else '')
        for field in REGENERATION_FIELDS
    }
    snapshot['target_item_id'] = str(snapshot['target_item_id'])
    payload = snapshot['suggestion_payload']
    if isinstance(payload, str):
        try:
            payload = json.loads(payload or '{}')
        except ValueError as error:
            raise RegenerationValidationError('suggestion_payload must be valid JSON.') from error
    if not isinstance(payload, dict):
        raise RegenerationValidationError('suggestion_payload must be an object.')
    snapshot['suggestion_payload'] = payload
    if any(not isinstance(snapshot[field], str) for field in REGENERATION_FIELDS if field != 'suggestion_payload'):
        raise RegenerationValidationError('Suggestion text fields must be strings.')
    return snapshot


def normalize_regeneration_drafts(drafts, existing_suggestions):
    """Restore legacy IDs and verify action references without trusting client status."""
    if not isinstance(drafts, list):
        raise RegenerationValidationError('suggestions must be an array.')
    existing = {f'action:{row["_pk"]}': row for row in existing_suggestions}
    normalized = []
    seen = set()
    for draft in drafts:
        if not isinstance(draft, dict):
            raise RegenerationValidationError('Each suggestion must be an object.')
        snapshot = _regeneration_snapshot(draft)
        suggestion_id = draft.get('suggestion_id')
        if suggestion_id is None:
            matches = [key for key, row in existing.items() if _regeneration_key(row) == _regeneration_key(snapshot)]
            if len(matches) > 1:
                raise RegenerationConflictError('Suggestion source is ambiguous; refresh the run.')
            suggestion_id = matches[0] if matches else f'draft:{uuid4().hex}'
        if not isinstance(suggestion_id, str) or not SUGGESTION_ID_RE.fullmatch(suggestion_id):
            raise RegenerationValidationError('Invalid suggestion_id.')
        if suggestion_id in seen:
            raise RegenerationValidationError('Duplicate suggestion_id.')
        seen.add(suggestion_id)
        source = existing.get(suggestion_id)
        if suggestion_id.startswith('action:'):
            if source is None:
                raise RegenerationConflictError('Suggestion is unavailable or no longer editable; refresh the run.')
            if _regeneration_key(source) != _regeneration_key(snapshot):
                raise RegenerationValidationError('Suggestion type and target cannot be changed.')
            snapshot['target_item_title'] = source.get('target_item_title') or ''
            if source.get('status') not in (ACTION_STATUS_PENDING, ACTION_STATUS_FAILED):
                original = _regeneration_snapshot(source)
                if not _same_regeneration_fields(snapshot, original):
                    raise RegenerationConflictError('Suggestion is unavailable or no longer editable; refresh the run.')
                continue
        snapshot.update({
            'suggestion_id': suggestion_id,
            'status': source['status'] if source else 'pending',
            'phase': (source.get('phase') or 'regeneration') if source else 'regeneration',
            'action_type': 'suggestion',
        })
        normalized.append(snapshot)
    return normalized


def normalize_removed_suggestion_ids(removed_suggestion_ids, existing_suggestions):
    """Keep pending and failed removals. Already-cancelled ids are idempotent no-ops."""
    if removed_suggestion_ids is None:
        removed_suggestion_ids = []
    if not isinstance(removed_suggestion_ids, list):
        raise RegenerationValidationError('removed_suggestion_ids must be an array.')
    existing = {f'action:{row["_pk"]}': row for row in existing_suggestions}
    normalized = []
    seen = set()
    for suggestion_id in removed_suggestion_ids:
        if not isinstance(suggestion_id, str) or not ACTION_SUGGESTION_ID_RE.fullmatch(suggestion_id):
            raise RegenerationValidationError('Invalid removed suggestion_id.')
        if suggestion_id in seen:
            raise RegenerationValidationError('Duplicate removed suggestion_id.')
        seen.add(suggestion_id)
        source = existing.get(suggestion_id)
        if source is None:
            raise RegenerationConflictError('Suggestion is unavailable or no longer editable; refresh the run.')
        status = source.get('status')
        if status == ACTION_STATUS_CANCELLED:
            continue
        if status not in (ACTION_STATUS_PENDING, ACTION_STATUS_FAILED):
            raise RegenerationConflictError('Suggestion is unavailable or no longer editable; refresh the run.')
        normalized.append(suggestion_id)
    return normalized


def validate_materialize_suggestions(
    seadb_api, project_uuid, run, existing_suggestions, drafts, removed_suggestion_ids=None,
):
    """Validate and sanitize regenerated drafts before persisting them to SeaDB.

    Handles three draft states alongside explicit removals:
    - Untouched persisted rows (``action:<pk>``): fast-pathed without re-querying external options.
    - Modified persisted rows (``action:<pk>``): checked for immutable payload/content invariants,
      then fully sanitized against allowed tools, targets, and live project data.
    - Newly added drafts (``draft:<uuid>``): checked for duplicate keys and target-level mutual
      exclusions against remaining active suggestions, then fully sanitized.
    """
    removed_ids = normalize_removed_suggestion_ids(removed_suggestion_ids, existing_suggestions)
    # An empty drafts list is valid only when the user is cancelling existing suggestions.
    if not isinstance(drafts, list) or (not drafts and not removed_suggestion_ids):
        raise RegenerationValidationError('suggestions are required.')

    event = _parse_run_event(run.get('event')) or {}
    event_type = event.get('type')
    allowed_tools = EVENT_REGENERATION_TOOLS.get(event_type)
    if not allowed_tools:
        raise RegenerationValidationError('Unsupported event type for regeneration.')

    # Collect authorized targets (trigger record, run owner, prior targets, and linked ticket records)
    # and drop any untouched action:<pk> that finished or was cancelled concurrently.
    allowed_targets = _build_allowed_targets(seadb_api, project_uuid, run, event, existing_suggestions)
    normalized = normalize_regeneration_drafts(drafts, existing_suggestions)
    removed = set(removed_ids)
    existing = {f'action:{row["_pk"]}': row for row in existing_suggestions}
    # Active (tool, target_type, target_id) slots still occupied after applying removals;
    # removing a suggestion frees its slot so a replacement can be added in the same apply.
    existing_keys = {
        _regeneration_key(row) for row in existing_suggestions
        if row.get('status') in (ACTION_STATUS_PENDING, ACTION_STATUS_FAILED)
        and f'action:{row["_pk"]}' not in removed
    }
    sanitized = []
    for index, draft in enumerate(normalized):
        if draft['suggestion_id'] in removed:
            raise RegenerationValidationError('A removed suggestion cannot also be saved.')
        source = existing.get(draft['suggestion_id'])
        if source is not None:
            # Case 1: Existing DB row (action:<pk>).
            original = _regeneration_snapshot(source)
            if _same_regeneration_fields(draft, original):
                # Untouched suggestion: keep as-is without revalidating labels or linked tickets.
                sanitized.append(draft)
                continue
            # Modified suggestion: enforce field-level immutability rules against the DB baseline.
            old_payload = original['suggestion_payload']
            if set(old_payload) - set(draft['suggestion_payload']):
                raise RegenerationValidationError('Existing payload fields cannot be removed.')
            if draft['tool_name'] == 'suggest_modify_type' and (
                draft['suggestion_payload'].get('current_issue_type') != old_payload.get('current_issue_type')
            ):
                raise RegenerationValidationError('current_issue_type cannot be changed.')
            if draft['suggestion_content'] != original['suggestion_content'] and draft['tool_name'] not in (
                'suggest_reply', 'suggest_notify_assignee', 'suggest_create_ticket',
            ):
                raise RegenerationValidationError('This suggestion does not have editable content.')
            # Prevent structured JSON ticket drafts from being overwritten with plain text.
            if (
                draft['tool_name'] == 'suggest_create_ticket'
                and draft['suggestion_content'] != original['suggestion_content']
                and _is_json_object(original['suggestion_content'])
                and not _is_json_object(draft['suggestion_content'])
            ):
                raise RegenerationValidationError('Ticket suggestion content must remain valid JSON.')
        else:
            # Case 2: Newly added draft (draft:<uuid>).
            # Check uniqueness and mutual exclusions (move_to_spam is target-exclusive;
            # create_ticket and link_existing_ticket exclude each other on the same target).
            key = _regeneration_key(draft)
            if key in existing_keys:
                raise RegenerationConflictError('A suggestion already exists for this action and target; refresh the run.')
            if any(
                other[1:] == key[1:]
                and ('suggest_move_to_spam' in (key[0], other[0]) or (key[0] in TICKET_EXCLUSIVE_TOOLS and other[0] in TICKET_EXCLUSIVE_TOOLS))
                for other in existing_keys
            ):
                raise RegenerationValidationError('A mutually exclusive suggestion already exists for this target.')
            # Reserve the slot so subsequent new drafts in the same request are checked against it too.
            existing_keys.add(key)

        # Shared sanitization for modified and newly added drafts (tool/target authorization,
        # non-empty reason/content, ticket JSON schema, live GitHub labels, and ticket existence).
        validated = _sanitize_draft(
            seadb_api,
            project_uuid,
            draft,
            allowed_tools,
            allowed_targets,
            index,
        )
        validated['suggestion_id'] = draft['suggestion_id']
        sanitized.append(validated)
    return sanitized


def build_regeneration_writes(
    drafts, existing_suggestions, removed_suggestion_ids=None, cancel_result='', executed_at=None,
):
    """Return inserts and updates while leaving unchanged and historical rows intact."""
    existing = {f'action:{row["_pk"]}': row for row in existing_suggestions}
    inserts, updates = [], []
    for draft in drafts:
        source = existing.get(draft['suggestion_id'])
        if source is None:
            inserts.append(draft)
            continue
        original = _regeneration_snapshot(source)
        changed = {
            field: draft[field] for field in REGENERATION_FIELDS
            if draft[field] != original[field]
        }
        if not changed:
            continue
        if 'suggestion_payload' in changed:
            changed['suggestion_payload'] = json.dumps(changed['suggestion_payload'], ensure_ascii=False)
        if source['status'] == ACTION_STATUS_FAILED:
            changed.update({'status': ACTION_STATUS_PENDING, 'result': '', 'executed_at': None})
        updates.append({'pk': int(source['_pk']), 'row': changed})
    for suggestion_id in removed_suggestion_ids or []:
        source = existing.get(suggestion_id)
        if source is None or source.get('status') == ACTION_STATUS_CANCELLED:
            continue
        if source.get('status') not in (ACTION_STATUS_PENDING, ACTION_STATUS_FAILED):
            raise RegenerationConflictError('Suggestion is unavailable or no longer editable; refresh the run.')
        row = {'status': ACTION_STATUS_CANCELLED}
        if source.get('status') != ACTION_STATUS_FAILED:
            row.update({'result': cancel_result, 'executed_at': executed_at})
        updates.append({'pk': int(source['_pk']), 'row': row})
    return inserts, updates


def _build_allowed_targets(seadb_api, project_uuid, run, event, existing_suggestions):
    allowed = set()
    trigger_source = event.get('trigger_source')
    if isinstance(trigger_source, dict):
        _add_target(allowed, trigger_source.get('type'), trigger_source.get('id'))
    _add_target(allowed, run.get('owner_source_type'), run.get('owner_source_id'))
    if isinstance(existing_suggestions, list):
        for suggestion in existing_suggestions:
            if not isinstance(suggestion, dict):
                continue
            _add_target(
                allowed,
                suggestion.get('target_item_type'),
                suggestion.get('target_item_id'),
            )
    _extend_allowed_targets_from_linked_ticket(seadb_api, project_uuid, run, event, allowed)
    return allowed


def _extend_allowed_targets_from_linked_ticket(seadb_api, project_uuid, run, event, allowed):
    ticket_id = _ticket_id_for_regeneration(seadb_api, project_uuid, run, event)
    if not ticket_id:
        return
    _add_target(allowed, ExtraSourceType.TICKET.value, ticket_id)
    try:
        ticket, _columns = get_ticket(seadb_api, project_uuid, ticket_id)
    except Exception:
        logger.warning('Failed to load ticket %s while validating regeneration targets.', ticket_id, exc_info=True)
        return
    if not ticket:
        return
    linked_records = ticket.get(SchemaTables.TICKETS.column.linked_connection_records.name) or []
    if isinstance(linked_records, str):
        try:
            linked_records = json.loads(linked_records)
        except ValueError:
            linked_records = []
    if not isinstance(linked_records, list):
        return
    for linked_key in linked_records:
        if not isinstance(linked_key, str) or '_' not in linked_key:
            continue
        prefix, record_id = linked_key.split('_', 1)
        if prefix == 'portal':
            _add_target(allowed, ExtraSourceType.PORTAL_ISSUE.value, record_id)
            continue
        try:
            connection_id = int(prefix)
        except ValueError:
            continue
        connection = ProjectConnections.objects.get_connection_in_project_by_id(project_uuid, connection_id)
        if not connection or not connection.type:
            continue
        _add_target(allowed, connection.type, linked_key)


def _ticket_id_for_regeneration(seadb_api, project_uuid, run, event):
    if str(run.get('owner_source_type') or '') == ExtraSourceType.TICKET.value:
        try:
            ticket_id = int(run.get('owner_source_id'))
        except (TypeError, ValueError):
            return None
        return ticket_id if ticket_id > 0 else None
    trigger_source = event.get('trigger_source') if isinstance(event, dict) else None
    if not isinstance(trigger_source, dict):
        return None
    return _linked_ticket_on_source(
        seadb_api, project_uuid, trigger_source.get('type'), trigger_source.get('id'),
    )


def _linked_ticket_on_source(seadb_api, project_uuid, source_type, source_id):
    source_type = str(source_type or '').strip()
    source_id = str(source_id or '').strip()
    if not source_type or not source_id:
        return None
    table_name = None
    record_id = None
    if source_type == ExtraSourceType.PORTAL_ISSUE.value:
        try:
            record_id = int(source_id)
        except ValueError:
            return None
        table_name = SchemaTables.PORTAL_ISSUES.table_name()
    elif '_' in source_id:
        connection_id_text, record_id_text = source_id.split('_', 1)
        try:
            connection_id = int(connection_id_text)
            record_id = int(record_id_text)
        except ValueError:
            return None
        connection = ProjectConnections.objects.get_connection_in_project_by_id(project_uuid, connection_id)
        if not connection or connection.type != source_type:
            return None
        try:
            from seahub.seadb_models.utils import get_connection_table_name

            table_name = get_connection_table_name(source_type, connection_id)
        except Exception:
            return None
    if not table_name or record_id is None:
        return None
    try:
        rows = seadb_api.query_rows(
            project_uuid,
            f'SELECT `linked_ticket` FROM `{table_name}` WHERE `_pk` = {int(record_id)} LIMIT 1',
        ).get('results', [])
    except Exception:
        logger.warning(
            'Failed to read linked_ticket for %s %s while validating regeneration targets.',
            source_type, source_id, exc_info=True,
        )
        return None
    if not rows:
        return None
    try:
        ticket_id = int(rows[0].get('linked_ticket') or 0)
    except (TypeError, ValueError):
        return None
    return ticket_id if ticket_id > 0 else None


def _add_target(allowed, target_type, target_id):
    target_type = str(target_type or '').strip()
    target_id = str(target_id or '').strip()
    if target_type and target_id:
        allowed.add((target_type, target_id))


def _sanitize_draft(seadb_api, project_uuid, draft, allowed_tools, allowed_targets, index):
    """Validate one modified or newly added draft against event rules and live project data.

    Returns a clean suggestion dict ready for DB persistence and frontend display.
    Note: ``status`` is normalized to ``pending`` here because both newly created drafts
    and edited ``failed`` rows become pending once materialized.
    """
    # 1. Verify the action type is permitted for this run's trigger event.
    tool_name = str(draft.get('tool_name') or '').strip()
    if tool_name not in allowed_tools:
        raise RegenerationValidationError(
            f'Suggestion {index + 1} uses an unsupported tool.'
        )

    # 2. Verify the target record belongs to this run's authorized target set
    # (preventing client-tampered drafts from acting on arbitrary records).
    target_item_type = str(draft.get('target_item_type') or '').strip()
    target_item_id = str(draft.get('target_item_id') or '').strip()
    if not target_item_type or not target_item_id:
        raise RegenerationValidationError(
            f'Suggestion {index + 1} is missing a target.'
        )
    if (target_item_type, target_item_id) not in allowed_targets:
        raise RegenerationValidationError(
            f'Suggestion {index + 1} targets an unauthorized record.'
        )

    # 3. Validate tool-specific structured payload fields (e.g. related_ticket existence, issue type).
    payload = _sanitize_payload(
        seadb_api, project_uuid, tool_name, target_item_type, draft.get('suggestion_payload'), index,
    )

    # 4. Validate reason, content presence, and tool-specific content/target constraints.
    reason = draft.get('suggestion_reason') or ''
    content = draft.get('suggestion_content') or ''
    if not reason.strip():
        raise RegenerationValidationError(f'Suggestion {index + 1} is missing a reason.')
    if tool_name in ('suggest_reply', 'suggest_notify_assignee', 'suggest_create_ticket') and not content.strip():
        raise RegenerationValidationError(f'Suggestion {index + 1} is missing content.')
    if tool_name == 'suggest_create_ticket':
        _validate_ticket_draft_content(content)
    if tool_name == 'suggest_assign_labels':
        # Extract connection_id from "<connection_id>_<record_id>" and check labels against SeaDB options.
        try:
            connection_id = int(target_item_id.split('_', 1)[0])
        except ValueError as error:
            raise RegenerationValidationError('Invalid GitHub suggestion target.') from error
        available = collect_github_issue_label_options(seadb_api, project_uuid, [connection_id])
        available_names = {option['name'].casefold() for option in available}
        if any(label.casefold() not in available_names for label in payload['suggested_labels']):
            raise RegenerationValidationError('suggested_labels must be selected from available labels.')
    return {
        'tool_name': tool_name,
        'suggestion_reason': reason,
        'suggestion_content': content,
        'suggestion_payload': payload,
        'target_item_type': target_item_type,
        'target_item_id': target_item_id,
        'target_item_title': str(draft.get('target_item_title') or ''),
        'status': 'pending',
        'action_type': 'suggestion',
        'phase': 'regeneration',
    }


def _is_json_object(content):
    if not isinstance(content, str):
        return False
    try:
        parsed = json.loads(content)
    except ValueError:
        return False
    return isinstance(parsed, dict)


def _validate_ticket_draft_content(content):
    try:
        ticket = json.loads(content)
    except ValueError:
        if content.lstrip().startswith(('{', '[')):
            raise RegenerationValidationError('Ticket suggestion content must be valid JSON.') from None
        return
    if not isinstance(ticket, dict):
        raise RegenerationValidationError('Ticket suggestion content must be an object.')
    if not isinstance(ticket.get('title'), str) or not ticket['title'].strip():
        raise RegenerationValidationError('Ticket suggestion title is required.')
    if not isinstance(ticket.get('content'), str):
        raise RegenerationValidationError('Ticket suggestion content must be a string.')
    if 'type' in ticket and not isinstance(ticket['type'], str):
        raise RegenerationValidationError('Ticket suggestion type must be a string.')
    if 'priority' in ticket and (
        isinstance(ticket['priority'], bool) or not isinstance(ticket['priority'], int) or ticket['priority'] < 0
    ):
        raise RegenerationValidationError('Ticket suggestion priority must be a non-negative integer.')
    if 'tags' in ticket and (
        not isinstance(ticket['tags'], list)
        or not all(not isinstance(tag, bool) and isinstance(tag, int) and tag > 0 for tag in ticket['tags'])
    ):
        raise RegenerationValidationError('Ticket suggestion tags must be an array of positive integers.')


def _sanitize_payload(seadb_api, project_uuid, tool_name, target_item_type, raw_payload, index):
    payload = raw_payload
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except (TypeError, ValueError):
            payload = {}
    if not isinstance(payload, dict):
        payload = {}

    allowed_fields = PAYLOAD_ALLOWED_FIELDS.get(tool_name)
    if set(payload) - set(allowed_fields or ()):
        raise RegenerationValidationError(f'Suggestion {index + 1} has unsupported payload fields.')
    if not allowed_fields:
        return {}

    sanitized = {}
    if tool_name == 'suggest_reply':
        if target_item_type != ConnectionType.EMAIL.value:
            return {}
        raw_reply_to = payload.get('reply_to')
        if raw_reply_to is None or raw_reply_to == []:
            return {}
        if not isinstance(raw_reply_to, list) or not all(isinstance(item, str) and item.strip() for item in raw_reply_to):
            raise RegenerationValidationError(
                f'Suggestion {index + 1} has invalid reply_to.'
            )
        try:
            normalized = AgentActionExecutor._normalize_email_address_list(raw_reply_to)
        except ValueError as e:
            raise RegenerationValidationError(
                f'Suggestion {index + 1} has invalid reply_to: {e}'
            ) from e
        if not normalized or not all(AgentActionExecutor._is_valid_email_address(addr) for addr in normalized):
            raise RegenerationValidationError(
                f'Suggestion {index + 1} has invalid reply_to.'
            )
        sanitized['reply_to'] = normalized
        return sanitized
    if tool_name == 'suggest_assign_labels':
        labels = payload.get('suggested_labels')
        if not isinstance(labels, list) or not labels or not all(isinstance(label, str) and label.strip() for label in labels):
            raise RegenerationValidationError(
                f'Suggestion {index + 1} has invalid suggested_labels.'
            )
        sanitized['suggested_labels'] = [label.strip() for label in labels]
        return sanitized

    if tool_name == 'suggest_link_existing_ticket':
        related_ticket = payload.get('related_ticket')
        if isinstance(related_ticket, bool) or not isinstance(related_ticket, int) or related_ticket <= 0:
            raise RegenerationValidationError(
                f'Suggestion {index + 1} has invalid related_ticket.'
            )
        ticket, _ = get_ticket(seadb_api, project_uuid, related_ticket)
        if not ticket:
            raise RegenerationValidationError(
                f'Suggestion {index + 1} related_ticket does not belong to this project.'
            )
        sanitized['related_ticket'] = related_ticket
        return sanitized

    if tool_name == 'suggest_modify_type':
        suggested_type = str(payload.get('suggested_type') or '').strip()
        if suggested_type not in ('Bug', 'Feature', 'Question'):
            raise RegenerationValidationError(
                f'Suggestion {index + 1} has an unsupported suggested_type.'
            )
        sanitized['suggested_type'] = suggested_type
        current_issue_type = payload.get('current_issue_type')
        if current_issue_type is not None:
            sanitized['current_issue_type'] = str(current_issue_type)
        return sanitized

    return {}
