# -*- coding: utf-8 -*-
"""Org-Admin evaluation data exporter that writes directly into Seafile directory."""
import datetime
import hashlib
import json
import logging
import posixpath
import re
from contextlib import contextmanager
from urllib.parse import urlparse

import requests
from django.conf import settings
from django.db import connection as django_db
from rest_framework import status
from rest_framework.authentication import SessionAuthentication
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from seahub.api2.authentication import TokenAuthentication
from seahub.api2.throttling import UserRateThrottle
from seahub.api2.utils import api_error
from seahub.chats.models import ChatMessages, ChatMessageThoughtProcess, ChatSessions
from seahub.organizations.permissions import IsOrgAdmin
from seahub.project.constants import ConnectionType, ExtraSourceType
from seahub.project.models import ProjectConnections, Projects, decrypt_config
from seahub.project.seadb_api import SeaDBAPI
from seahub.project.utils import check_project_permission
from seahub.seadb_models.models import SchemaTables
from seahub.utils import uuid_str_to_32_chars
from seahub.utils.decorators import require_org_context

logger = logging.getLogger(__name__)

SUPPORTED_EVAL_EXTRA_TYPES = {
    ExtraSourceType.KNOWLEDGE_BASE.value,
    ExtraSourceType.TICKET.value,
}
SUPPORTED_EVAL_CONNECTION_TYPES = {
    ConnectionType.SITE.value,
    ConnectionType.GITHUB_ISSUE.value,
    ConnectionType.DISCOURSE_FORUM.value,
    ConnectionType.SEAFILE.value,
    ConnectionType.EMAIL.value,
    ConnectionType.GENERAL_TASK.value,
}
SUPPORTED_EVAL_SOURCE_TYPES = SUPPORTED_EVAL_EXTRA_TYPES | SUPPORTED_EVAL_CONNECTION_TYPES

_SAFE_FILENAME_RE = re.compile(r'[^a-zA-Z0-9._-]+')
_UNSAFE_DIRNAME_RE = re.compile(r'[\\/:*?"<>|\r\n\t]+')


def _normalize_base_dir(base_dir):
    cleaned = posixpath.normpath('/' + str(base_dir or '/eval_datasets').strip().lstrip('/'))
    if cleaned in ('/', '.') or '..' in cleaned.split('/'):
        raise ValueError(f'Invalid EVAL_SEAFILE_BASE_DIR: {base_dir!r}')
    return cleaned


def _safe_join_under_base(base_dir, *parts):
    joined = posixpath.join(base_dir, *[str(p).strip('/') for p in parts if str(p).strip('/')])
    normalized = posixpath.normpath(joined)
    if normalized != base_dir and not normalized.startswith(base_dir + '/'):
        raise ValueError(f'Path {normalized!r} escapes EVAL_SEAFILE_BASE_DIR {base_dir!r}')
    return normalized


def _sanitize_slug(text, max_len=120):
    cleaned = _SAFE_FILENAME_RE.sub('_', str(text or '').strip()).strip('._-')
    if not cleaned:
        cleaned = 'item'
    if len(cleaned) > max_len:
        digest = hashlib.sha256(str(text).encode('utf-8')).hexdigest()[:8]
        cleaned = f'{cleaned[:max_len - 9]}_{digest}'
    return cleaned


def _safe_identifier(value, field_name):
    val = str(value or '').strip()
    if not val or not re.match(r'^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$', val):
        raise ValueError(f'{field_name} must match ^[a-zA-Z0-9][a-zA-Z0-9._-]{{0,63}}$')
    return val


class SeafileEvalWriter:
    """Write-scoped Seafile client restricted strictly to EVAL_SEAFILE_BASE_DIR."""

    def __init__(self, server_url=None, token=None, base_dir=None, timeout=60):
        self.server = str(server_url or getattr(settings, 'EVAL_SEAFILE_SERVER_URL', '')).rstrip('/')
        self.token = str(token or getattr(settings, 'EVAL_SEAFILE_RW_TOKEN', '')).strip()
        self.base_dir = _normalize_base_dir(base_dir or getattr(settings, 'EVAL_SEAFILE_BASE_DIR', '/eval_datasets'))
        self.timeout = timeout
        if not self.server or not self.token:
            raise ValueError('EVAL_SEAFILE_SERVER_URL and EVAL_SEAFILE_RW_TOKEN must be configured')
        self.headers = {
            'accept': 'application/json',
            'authorization': f'Bearer {self.token}',
        }
        self._ensured_dirs = set()

    def ensure_dir(self, dir_path):
        safe_dir = _safe_join_under_base(self.base_dir, posixpath.relpath(dir_path, self.base_dir)) \
            if dir_path.startswith(self.base_dir) else _safe_join_under_base(self.base_dir, dir_path)
        if safe_dir in self._ensured_dirs:
            return safe_dir

        # Create intermediate directories under base_dir
        rel = posixpath.relpath(safe_dir, self.base_dir)
        parts = [] if rel == '.' else rel.split('/')
        cur = self.base_dir
        for part in parts:
            cur = _safe_join_under_base(self.base_dir, posixpath.relpath(posixpath.join(cur, part), self.base_dir))
            if cur in self._ensured_dirs:
                continue
            url = f'{self.server}/api/v2.1/via-repo-token/dir/'
            resp = requests.post(
                url,
                headers=self.headers,
                params={'p': cur},
                data={'operation': 'mkdir'},
                timeout=self.timeout,
            )
            # 201 created, 200 ok, 400/409 if already exists
            if resp.status_code not in (200, 201, 400, 409):
                raise RuntimeError(f'Failed to mkdir {cur} in Seafile ({resp.status_code}): {resp.text[:200]}')
            self._ensured_dirs.add(cur)
        self._ensured_dirs.add(safe_dir)
        return safe_dir

    def list_filenames(self, rel_dir):
        full_dir = _safe_join_under_base(self.base_dir, rel_dir)
        url = f'{self.server}/api/v2.1/via-repo-token/dir/'
        resp = requests.get(
            url,
            headers=self.headers,
            params={'path': full_dir, 'type': 'f', 'recursive': 0},
            timeout=self.timeout,
        )
        if resp.status_code == 404:
            return set()
        resp.raise_for_status()
        data = resp.json()
        dirent_list = data.get('dirent_list') if isinstance(data, dict) else data
        if not isinstance(dirent_list, list):
            raise ValueError(f'Unexpected Seafile directory listing for {full_dir}')
        return {
            str(item.get('name'))
            for item in dirent_list
            if isinstance(item, dict) and item.get('type') == 'file' and item.get('name')
        }

    def read_json_if_exists(self, rel_path):
        full_path = _safe_join_under_base(self.base_dir, rel_path)
        url = f'{self.server}/api/v2.1/via-repo-token/download-link/'
        resp = requests.get(url, headers=self.headers, params={'path': full_path}, timeout=self.timeout)
        if resp.status_code == 404:
            return None
        if resp.status_code >= 400:
            raise RuntimeError(
                f'Failed to get Seafile download link for {full_path} ({resp.status_code}): {resp.text[:200]}'
            )
        try:
            download_link = resp.json()
        except Exception as exc:
            raise RuntimeError(f'Invalid JSON response for Seafile download link of {full_path}: {exc}') from exc
        if not isinstance(download_link, str) or not download_link.startswith('http'):
            raise RuntimeError(f'Invalid Seafile download link for {full_path}: {download_link!r}')

        content_resp = requests.get(download_link, timeout=self.timeout)
        if content_resp.status_code != 200:
            raise RuntimeError(
                f'Failed to download Seafile JSON {full_path} ({content_resp.status_code}): {content_resp.text[:200]}'
            )
        try:
            data = content_resp.json()
        except Exception as exc:
            raise RuntimeError(f'Invalid JSON content in Seafile file {full_path}: {exc}') from exc
        if data is None:
            raise RuntimeError(f'Unexpected null JSON content in Seafile file {full_path}')
        return data

    def write_json(self, rel_path, payload):
        full_path = _safe_join_under_base(self.base_dir, rel_path)
        parent_dir = posixpath.dirname(full_path)
        filename = posixpath.basename(full_path)
        relative_dir = posixpath.relpath(parent_dir, self.base_dir)
        if relative_dir == '.':
            relative_dir = ''

        link_url = f'{self.server}/api/v2.1/via-repo-token/upload-link/'
        link_resp = requests.get(link_url, headers=self.headers, params={'path': self.base_dir}, timeout=self.timeout)
        if link_resp.status_code >= 400:
            raise RuntimeError(
                f'Failed to get Seafile upload link for {self.base_dir} ({link_resp.status_code}): {link_resp.text[:200]}'
            )
        upload_link = link_resp.json()
        if not isinstance(upload_link, str) or not upload_link.startswith('http'):
            raise RuntimeError(f'Invalid Seafile upload link: {upload_link!r}')

        content_bytes = json.dumps(payload, ensure_ascii=False, indent=2).encode('utf-8')
        form_data = {'parent_dir': self.base_dir, 'replace': '1'}
        if relative_dir:
            form_data['relative_path'] = relative_dir
        upload_resp = requests.post(
            upload_link,
            headers={'authorization': f'Bearer {self.token}'},
            data=form_data,
            files={'file': (filename, content_bytes, 'application/json')},
            timeout=self.timeout,
        )
        if upload_resp.status_code >= 400:
            raise RuntimeError(
                f'Failed to upload {full_path} to Seafile ({upload_resp.status_code}): {upload_resp.text[:200]}'
            )
        return full_path


def _connection_key_for(connection):
    return f'{connection.type}_{_sanitize_slug(connection.name, max_len=48)}_{connection.id}'


def _records_subdir_name(source_type, connection=None):
    """Return folder name under corpora/<corpus_id>/records/: connection name for connections, source_type for extra sources."""
    if source_type in SUPPORTED_EVAL_EXTRA_TYPES or connection is None:
        return source_type
    cleaned = _UNSAFE_DIRNAME_RE.sub('_', str(connection.name or '').strip()).strip('. ')
    if not cleaned or cleaned in ('.', '..'):
        return f'{source_type}_{connection.id}'
    return cleaned[:120]


def _sanitize_connection_config(conn_type, raw_config):
    """Strip sensitive secrets before writing connection metadata to corpus_meta.json."""
    try:
        cfg = decrypt_config(json.loads(raw_config)) if isinstance(raw_config, str) else dict(raw_config or {})
    except Exception:
        cfg = {}
    safe_keys_by_type = {
        ConnectionType.GITHUB_ISSUE.value: ('repository',),
        ConnectionType.SITE.value: ('url',),
        ConnectionType.DISCOURSE_FORUM.value: ('url', 'server_url'),
        ConnectionType.SEAFILE.value: ('server_url', 'repo_name'),
        ConnectionType.EMAIL.value: ('email', 'sender_email', 'server_provider'),
        ConnectionType.GENERAL_TASK.value: ('server_url', 'task_type'),
    }
    allowed = safe_keys_by_type.get(conn_type, ())
    return {k: cfg[k] for k in allowed if k in cfg and cfg[k]}


def _source_identity_for(source_type, connection):
    """Return a stable, human-readable source identity scoped to a specific connection."""
    if connection is None:
        return 'conn0'
    safe_cfg = _sanitize_connection_config(source_type, connection.config)
    hint = ''
    if source_type == ConnectionType.SEAFILE.value:
        hint = _sanitize_slug(safe_cfg.get('repo_name') or connection.name, max_len=32)
    elif source_type == ConnectionType.DISCOURSE_FORUM.value:
        raw_url = str(safe_cfg.get('url') or safe_cfg.get('server_url') or '').strip()
        host = urlparse(raw_url).netloc if raw_url else ''
        hint = _sanitize_slug(host or connection.name, max_len=32)
    elif source_type == ConnectionType.EMAIL.value:
        hint = _sanitize_slug(safe_cfg.get('email') or safe_cfg.get('sender_email') or connection.name, max_len=32)
    elif source_type == ConnectionType.GENERAL_TASK.value:
        raw_url = str(safe_cfg.get('server_url') or '').strip()
        host = urlparse(raw_url).netloc if raw_url else ''
        hint = _sanitize_slug(host or safe_cfg.get('task_type') or connection.name, max_len=32)
    else:
        hint = _sanitize_slug(connection.name, max_len=32)
    return f'{hint}_c{connection.id}' if hint else f'conn{connection.id}'


def _build_logical_doc_id(source_type, row, connection=None):
    pk = row.get('_pk')
    if source_type == ConnectionType.GITHUB_ISSUE.value:
        repo_slug = ''
        if connection:
            safe_cfg = _sanitize_connection_config(source_type, connection.config)
            repo_url = safe_cfg.get('repository') or ''
            if repo_url:
                repo_slug = urlparse(repo_url).path.strip('/')
        issue_num = row.get('issue_number') or row.get('issue_id') or pk
        return f'github_issue:{repo_slug}#{issue_num}' if repo_slug else f'github_issue:conn{connection.id if connection else 0}#{issue_num}'
    if source_type == ConnectionType.SITE.value:
        url = str(row.get('url') or '').strip()
        if url:
            parsed = urlparse(url)
            key = f'{parsed.netloc}{parsed.path}'.strip('/')
            if parsed.query:
                key = f'{key}?{parsed.query}'
            return f'site:{key}'
        return f'site:{_source_identity_for(source_type, connection)}:pk_{pk}'
    if source_type == ConnectionType.SEAFILE.value:
        source_id = _source_identity_for(source_type, connection)
        path = str(row.get('path') or '').strip().lstrip('/')
        file_id = str(row.get('file_id') or '').strip()
        return f'seafile:{source_id}/{path or file_id or pk}'
    if source_type == ConnectionType.DISCOURSE_FORUM.value:
        source_id = _source_identity_for(source_type, connection)
        topic_id = row.get('topic_id') or pk
        return f'discourse_forum:{source_id}#{topic_id}'
    if source_type == ConnectionType.EMAIL.value:
        source_id = _source_identity_for(source_type, connection)
        title_hash = hashlib.sha256(f"{row.get('title', '')}:{pk}".encode('utf-8')).hexdigest()[:10]
        return f'email:{source_id}:thread_{pk}_{title_hash}'
    if source_type == ConnectionType.GENERAL_TASK.value:
        source_id = _source_identity_for(source_type, connection)
        task_id = str(row.get('source_task_id') or '').strip()
        return f'general_task:{source_id}:{task_id or pk}'
    if source_type == ExtraSourceType.KNOWLEDGE_BASE.value:
        slug = _sanitize_slug(row.get('title') or f'kb_{pk}', max_len=60)
        return f'knowledge_base:{slug}_{pk}'
    if source_type == ExtraSourceType.TICKET.value:
        return f'ticket:{pk}'
    return f'{source_type}:{pk}'


def _table_and_subtable(source_type, connection_id):
    if source_type == ConnectionType.SITE.value:
        return SchemaTables.WEB_CRAWL.table_name(connection_id), None, None, None
    if source_type == ConnectionType.SEAFILE.value:
        return SchemaTables.SEAFILE.table_name(connection_id), None, None, None
    if source_type == ConnectionType.GITHUB_ISSUE.value:
        return (
            SchemaTables.GITHUB_ISSUES.table_name(connection_id),
            SchemaTables.GITHUB_ISSUE_COMMENTS.table_name(connection_id),
            'comments',
            ('issue_id', 'issue_id'),
        )
    if source_type == ConnectionType.DISCOURSE_FORUM.value:
        return (
            SchemaTables.DISCOURSE_TOPICS.table_name(connection_id),
            SchemaTables.DISCOURSE_REPLIES.table_name(connection_id),
            'replies',
            ('topic_id', 'topic_id'),
        )
    if source_type == ConnectionType.EMAIL.value:
        return (
            SchemaTables.THREAD.table_name(connection_id),
            SchemaTables.EMAIL.table_name(connection_id),
            'messages',
            ('_pk', 'thread_id'),
        )
    if source_type == ConnectionType.GENERAL_TASK.value:
        return SchemaTables.GENERAL_TASK.table_name(connection_id), None, None, None
    if source_type == ExtraSourceType.KNOWLEDGE_BASE.value:
        return SchemaTables.KNOWLEDGE_BASE.table_name(), None, None, None
    if source_type == ExtraSourceType.TICKET.value:
        return (
            SchemaTables.TICKETS.table_name(),
            SchemaTables.TICKET_COMMENTS.table_name(),
            'comments',
            ('_pk', 'ticket_id'),
        )
    raise ValueError(f'Unsupported source_type: {source_type}')


def _strip_internal_seadb_fields(row):
    cleaned = {}
    for k, v in (row or {}).items():
        if k in ('_pk', '_id', 'ai_summary', 'ai_summary_vector', 'ai_processed_time'):
            continue
        cleaned[k] = v
    return cleaned


def _readable_filename_part(text, max_len=40):
    """Sanitize human-readable text (keeping CJK/ASCII) into a safe filename segment."""
    cleaned = re.sub(r'[/\\:*?"<>|\r\n\t\s]+', '_', str(text or '').strip())
    cleaned = re.sub(r'_+', '_', cleaned).strip('._- ')
    if not cleaned or cleaned in ('.', '..'):
        return ''
    return cleaned[:max_len].rstrip('._- ')


def _record_filename(logical_doc_id, title, filenames_by_key):
    source_type, business_key = logical_doc_id.split(':', 1)
    label = _readable_filename_part(title, max_len=80)
    if source_type == ExtraSourceType.TICKET.value:
        key = business_key
        prefix = f'ticket-{key}' + ('_' if label else '')
        suffix = '.json'
    else:
        key = hashlib.sha256(logical_doc_id.encode('utf-8')).hexdigest()[:24]
        label = label or _readable_filename_part(business_key, max_len=80)
        prefix = f'{source_type}_'
        suffix = f'__{key}.json'

    if key not in filenames_by_key:
        max_label_bytes = 255 - len(prefix + suffix)
        label = label.encode('utf-8')[:max_label_bytes].decode('utf-8', errors='ignore')
        filenames_by_key[key] = f'{prefix}{label}{suffix}'
    return filenames_by_key[key]


def _fetch_seadb_records(
    seadb_api,
    project_uuid,
    source_type,
    connection,
    record_ids=None,
    limit=20,
    existing_filenames=None,
    overwrite=False,
    cursor_pk=None,
    return_scan_state=False,
):
    conn_id = None if source_type in SUPPORTED_EVAL_EXTRA_TYPES else connection.id
    table_name, sub_table, sub_key, fk_pair = _table_and_subtable(source_type, conn_id)
    existing_filenames = existing_filenames or set()
    skip_set = set() if overwrite else existing_filenames
    if source_type == ExtraSourceType.TICKET.value:
        filename_pattern = re.compile(r'ticket-([0-9]+)(?:_.*)?\.json')
    else:
        filename_pattern = re.compile(re.escape(source_type) + r'_.*__([0-9a-f]{24})\.json')
    filenames_by_key = {}
    for name in existing_filenames:
        match = filename_pattern.fullmatch(name)
        if match:
            filenames_by_key[match[1]] = name

    selected_rows = []
    skipped_doc_ids = []
    scan_state = {
        'has_more': False,
        'scan_limit_reached': False,
        'next_cursor_pk': None,
    }

    if record_ids:
        int_ids = [int(i) for i in record_ids]
        id_csv = ', '.join(str(i) for i in int_ids)
        sql = f"SELECT * FROM `{table_name}` WHERE `_pk` IN ({id_csv}) AND (`deleted` = false OR `deleted` IS NULL)"
        rows = (seadb_api.query_rows(project_uuid, sql, convert_keys=True) or {}).get('results') or []
        for row in rows:
            doc_id = _build_logical_doc_id(source_type, row, connection=connection)
            fname = _record_filename(doc_id, row.get('title'), filenames_by_key)
            if fname in skip_set:
                skipped_doc_ids.append(doc_id)
            else:
                selected_rows.append((doc_id, fname, row))
    else:
        target_count = max(1, min(int(limit or 20), 200))
        page_size = 100
        max_scan = 2000
        current_cursor = cursor_pk
        last_scanned_pk = cursor_pk
        scanned = 0
        exhausted = False
        while len(selected_rows) < target_count and scanned < max_scan:
            where = "(`deleted` = false OR `deleted` IS NULL)"
            if current_cursor is not None:
                where += f" AND `_pk` < {int(current_cursor)}"
            sql = (
                f"SELECT * FROM `{table_name}` "
                f"WHERE {where} "
                f"ORDER BY `_pk` DESC LIMIT {page_size}"
            )
            page_rows = (seadb_api.query_rows(project_uuid, sql, convert_keys=True) or {}).get('results') or []
            if not page_rows:
                exhausted = True
                break
            stopped_mid_page = False
            for idx, row in enumerate(page_rows):
                scanned += 1
                last_scanned_pk = row.get('_pk')
                doc_id = _build_logical_doc_id(source_type, row, connection=connection)
                fname = _record_filename(doc_id, row.get('title'), filenames_by_key)
                if fname in skip_set:
                    skipped_doc_ids.append(doc_id)
                    continue
                selected_rows.append((doc_id, fname, row))
                if len(selected_rows) >= target_count:
                    stopped_mid_page = idx < len(page_rows) - 1
                    break
            current_cursor = last_scanned_pk
            if len(page_rows) < page_size and not stopped_mid_page:
                exhausted = True
                break
        scan_state = {
            'has_more': not exhausted,
            'scan_limit_reached': (not exhausted) and scanned >= max_scan and len(selected_rows) < target_count,
            'next_cursor_pk': None if exhausted else last_scanned_pk,
        }

    exported = []
    for logical_doc_id, filename, row in selected_rows:
        sub_records = {}
        if sub_table and fk_pair:
            parent_col, child_col = fk_pair
            parent_val = row.get(parent_col)
            if parent_val is not None:
                if isinstance(parent_val, str):
                    escaped = parent_val.replace("'", "''")
                    where_clause = f"`{child_col}` = '{escaped}'"
                else:
                    where_clause = f"`{child_col}` = {int(parent_val)}"
                sub_rows = []
                last_pk = 0
                while True:
                    sub_sql = (
                        f"SELECT * FROM `{sub_table}` WHERE {where_clause} AND `_pk` > {last_pk} "
                        f"ORDER BY `_pk` ASC LIMIT 0, 200"
                    )
                    batch = (seadb_api.query_rows(project_uuid, sub_sql, convert_keys=True) or {}).get('results') or []
                    if not batch:
                        break
                    sub_rows.extend(batch)
                    if len(batch) < 200:
                        break
                    next_pk = batch[-1].get('_pk')
                    if next_pk is None or int(next_pk) <= last_pk:
                        break
                    last_pk = int(next_pk)
                sub_records[sub_key] = [
                    {k: v for k, v in sr.items() if k not in ('_pk', '_id')}
                    for sr in sub_rows
                ]

        record_payload = {
            'logical_doc_id': logical_doc_id,
            'source_type': source_type,
            'connection_key': None if conn_id is None else _connection_key_for(connection),
            'fields': _strip_internal_seadb_fields(row),
            'sub_records': sub_records,
        }
        if isinstance(row.get('ai_summary'), str) and row.get('ai_summary').strip():
            record_payload['ai_summary'] = row['ai_summary']
        if isinstance(row.get('ai_summary_vector'), list) and row.get('ai_summary_vector'):
            record_payload['ai_summary_vector'] = row['ai_summary_vector']

        exported.append((filename, record_payload))
    if return_scan_state:
        return exported, skipped_doc_ids, scan_state
    return exported, skipped_doc_ids


@contextmanager
def _lock_record_exports(writer, directory):
    # Serialize the initial filename choice across web workers exporting to this corpus.
    lock_name = hashlib.sha256(f'eval-export/{writer.server}{writer.base_dir}/{directory}'.encode()).hexdigest()
    with django_db.cursor() as cursor:
        cursor.execute('SELECT GET_LOCK(%s, %s)', [lock_name, writer.timeout])
        if cursor.fetchone()[0] != 1:
            raise RuntimeError(f'Could not acquire record export lock for {directory}')
        try:
            yield
        finally:
            cursor.execute('SELECT RELEASE_LOCK(%s)', [lock_name])


def _export_records(writer, seadb_api, corpus_id, project_uuid, source_type, conn, *, overwrite, **selection):
    directory = f'corpora/{corpus_id}/records/{_records_subdir_name(source_type, conn)}'
    with _lock_record_exports(writer, directory):
        existing = writer.list_filenames(directory)
        records, skipped, scan = _fetch_seadb_records(
            seadb_api, project_uuid, source_type, conn, existing_filenames=existing,
            overwrite=overwrite, return_scan_state=True, **selection,
        )
        paths = [writer.write_json(f'{directory}/{name}', record) for name, record in records]
    return paths, [record['logical_doc_id'] for _, record in records], skipped, scan


def _normalize_project_uuid(project_uuid):
    return str(project_uuid or '').replace('-', '').strip().lower()


def _validate_corpus_project_binding(writer, corpus_id, project):
    """Ensure a corpus is bound to a single source project before any writes.

    Each project has its own auto-incrementing ticket/KB primary keys, so sharing one
    corpus across multiple projects would cause logical_doc_id collisions (e.g. ticket:7).
    Raises ValueError if corpus_meta.json is already bound to a different project.
    """
    rel_meta_path = f'corpora/{corpus_id}/corpus_meta.json'
    existing_meta = writer.read_json_if_exists(rel_meta_path)
    if existing_meta is None:
        return None
    if not isinstance(existing_meta, dict):
        raise ValueError(f'Corpus "{corpus_id}" has invalid corpus_meta.json.')

    existing_proj = _normalize_project_uuid(existing_meta.get('source_project_uuid'))
    current_proj = _normalize_project_uuid(project.uuid)
    if existing_proj and existing_proj != current_proj:
        raise ValueError(
            f'Corpus "{corpus_id}" is already bound to project '
            f'"{existing_meta.get("source_project_uuid")}" (got "{project.uuid}"). '
            'Each corpus belongs to a single project; choose a different corpus_id.'
        )
    return existing_meta


_UNSET = object()


def _upsert_corpus_meta(writer, corpus_id, project, seadb_api, connections_used, existing_meta=_UNSET):
    rel_meta_path = f'corpora/{corpus_id}/corpus_meta.json'
    meta = writer.read_json_if_exists(rel_meta_path) if existing_meta is _UNSET else existing_meta
    if not isinstance(meta, dict):
        try:
            proj_settings = json.loads(project.settings) if project.settings else {}
        except Exception:
            proj_settings = {}
        tags_rows = []
        try:
            tag_table = SchemaTables.TAG.table_name()
            tags_rows = (
                seadb_api.query_rows(project.uuid, f"SELECT `name`, `color`, `text_color`, `description` FROM `{tag_table}` LIMIT 0, 500", convert_keys=True) or {}
            ).get('results') or []
        except Exception:
            tags_rows = []
        agent_settings = proj_settings.get('agent') if isinstance(proj_settings.get('agent'), dict) else {}
        exported_project_settings = {
            'lang': proj_settings.get('lang', 'zh-cn'),
            'prompt': proj_settings.get('prompt', ''),
        }
        if agent_settings.get('ticket_rules') is not None:
            exported_project_settings['agent'] = {'ticket_rules': agent_settings['ticket_rules']}
        meta = {
            'corpus_id': corpus_id,
            'source_project_uuid': str(project.uuid),
            'description': f'Exported from project {project.project_name}',
            'project_settings': exported_project_settings,
            'tags': tags_rows,
            'connections': [],
        }
    else:
        existing_proj = _normalize_project_uuid(meta.get('source_project_uuid'))
        current_proj = _normalize_project_uuid(project.uuid)
        if existing_proj and existing_proj != current_proj:
            raise ValueError(
                f'Corpus "{corpus_id}" is already bound to project '
                f'"{meta.get("source_project_uuid")}" (got "{project.uuid}").'
            )
        meta.setdefault('source_project_uuid', str(project.uuid))

    existing_keys = {c.get('connection_key') for c in meta.get('connections') or [] if isinstance(c, dict)}
    for conn in connections_used:
        key = _connection_key_for(conn)
        if key in existing_keys:
            continue
        meta.setdefault('connections', []).append({
            'connection_key': key,
            'type': conn.type,
            'name': conn.name,
            'config': _sanitize_connection_config(conn.type, conn.config),
        })
        existing_keys.add(key)

    writer.write_json(rel_meta_path, meta)
    return rel_meta_path


def _validate_existing_dataset_meta(writer, dataset_id, corpus_id, eval_type):
    """Validate an existing dataset's _dataset_meta.json binding before any writes.

    Returns the existing meta dict if present and compatible, or None if the
    dataset does not yet have a _dataset_meta.json. Raises ValueError on conflict.
    """
    dataset_meta_rel = f'datasets/{dataset_id}/_dataset_meta.json'
    existing_meta = writer.read_json_if_exists(dataset_meta_rel)
    if existing_meta is None:
        return None
    if not isinstance(existing_meta, dict):
        raise ValueError(f'Dataset "{dataset_id}" has invalid _dataset_meta.json.')

    existing_corpus_id = str(existing_meta.get('corpus_id') or '').strip()
    existing_eval_type = str(existing_meta.get('eval_type') or 'retrieval').strip().lower()
    conflicts = []
    if existing_corpus_id != corpus_id:
        conflicts.append(f'corpus_id="{existing_corpus_id}" (got "{corpus_id}")')
    if existing_eval_type != eval_type:
        conflicts.append(f'eval_type="{existing_eval_type}" (got "{eval_type}")')
    if conflicts:
        raise ValueError(
            f'Dataset "{dataset_id}" binding conflict: existing {", ".join(conflicts)}. '
            f'Use a matching corpus/type or choose a different dataset_id.'
        )
    return existing_meta


def _extract_record_identities_from_chat(sources, thought_process):
    """Collect unique (source_type, connection_id, record_id) tuples touched during a chat reply."""
    identities = []
    seen = set()

    def _add(source_type, connection_id, record_id):
        if source_type not in SUPPORTED_EVAL_SOURCE_TYPES:
            return
        if record_id is None:
            return
        try:
            rec_id = int(record_id)
        except (TypeError, ValueError):
            return
        if source_type in SUPPORTED_EVAL_EXTRA_TYPES:
            conn_id = None
        else:
            try:
                conn_id = int(connection_id)
            except (TypeError, ValueError):
                return
        key = (source_type, conn_id, rec_id)
        if key not in seen:
            seen.add(key)
            identities.append(key)

    for src in (sources or []):
        if isinstance(src, dict):
            _add(src.get('type') or src.get('source_type'), src.get('connection_id'), src.get('_id') or src.get('record_id'))

    if isinstance(thought_process, dict):
        for action in thought_process.get('actions') or []:
            if not isinstance(action, dict):
                continue
            raw_result = action.get('result')
            parsed_blocks = []
            if isinstance(raw_result, (dict, list)):
                parsed_blocks.append(raw_result)
            elif isinstance(raw_result, str) and raw_result.strip():
                fenced = re.findall(r'```(?:json)?\s*\n(.*?)```', raw_result, flags=re.DOTALL)
                candidates = fenced if fenced else [raw_result.strip()]
                for chunk in candidates:
                    try:
                        parsed_blocks.append(json.loads(chunk.strip()))
                    except Exception:
                        continue
            tool_calls = [tc for tc in (action.get('tool_calls') or []) if isinstance(tc, dict)]
            if tool_calls:
                blocks_to_scan = [
                    parsed for tc, parsed in zip(tool_calls, parsed_blocks)
                    if tc.get('name') == 'get_records'
                ]
            else:
                blocks_to_scan = parsed_blocks
            for parsed in blocks_to_scan:
                items = parsed if isinstance(parsed, list) else [parsed]
                for item in items:
                    if isinstance(item, dict) and not item.get('error') and not item.get('notice'):
                        _add(
                            item.get('type') or item.get('source_type'),
                            item.get('connection_id'),
                            item.get('record_id') or item.get('_id'),
                        )
    return identities


class EvalExportChatView(APIView):
    """Org Admin endpoint: export a chat turn + its referenced SeaDB records to Seafile /eval_datasets."""

    authentication_classes = (TokenAuthentication, SessionAuthentication)
    permission_classes = (IsAuthenticated, IsOrgAdmin)
    throttle_classes = (UserRateThrottle,)

    @require_org_context
    def post(self, request, project_uuid):
        project = Projects.objects.get_project_by_uuid(project_uuid)
        if not project:
            return api_error(status.HTTP_404_NOT_FOUND, 'Project not found.')
        if not check_project_permission(request.user.username, project.workspace.owner):
            return api_error(status.HTTP_403_FORBIDDEN, 'Permission denied.')

        session_uuid = str(request.data.get('session_uuid') or '').strip()
        message_id = str(request.data.get('message_id') or '').strip()
        db_message_id = request.data.get('db_message_id')
        ai_reply_hint = str(request.data.get('ai_reply') or '').strip()
        search_scope = str(request.data.get('search_scope') or 'all').strip().lower()
        export_type = str(request.data.get('export_type') or 'retrieval').strip().lower()
        if not session_uuid:
            return api_error(status.HTTP_400_BAD_REQUEST, 'session_uuid is required.')
        if search_scope not in ('all', 'documents', 'issues', 'tasks'):
            return api_error(status.HTTP_400_BAD_REQUEST, 'search_scope invalid.')
        if export_type not in ('retrieval', 'chat'):
            return api_error(status.HTTP_400_BAD_REQUEST, 'export_type must be retrieval or chat.')

        try:
            corpus_id = _safe_identifier(request.data.get('corpus_id'), 'corpus_id')
            dataset_id = _safe_identifier(request.data.get('dataset_id'), 'dataset_id')
        except ValueError as e:
            return api_error(status.HTTP_400_BAD_REQUEST, str(e))

        session = ChatSessions.objects.get_session_by_uuid(session_uuid)
        if not session or uuid_str_to_32_chars(str(session.project_uuid)) != uuid_str_to_32_chars(str(project_uuid)):
            return api_error(status.HTTP_404_NOT_FOUND, 'Chat session not found.')

        messages = list(ChatMessages.objects.get_messages_by_session(session_uuid))
        if not messages:
            return api_error(status.HTTP_400_BAD_REQUEST, 'Chat session has no messages.')

        assistant_msgs = [msg for msg in messages if msg.role == 'assistant']
        assistant_msg = None
        if db_message_id is not None and str(db_message_id).strip().isdigit():
            target_pk = int(db_message_id)
            assistant_msg = next((m for m in assistant_msgs if m.id == target_pk), None)
        if not assistant_msg and message_id:
            assistant_msg = next(
                (m for m in assistant_msgs if m.message_id == message_id or str(m.id) == message_id),
                None,
            )
        if not assistant_msg and ai_reply_hint:
            assistant_msg = next(
                (m for m in reversed(assistant_msgs) if str(m.content or '').strip() == ai_reply_hint),
                None,
            )
        if not assistant_msg:
            return api_error(status.HTTP_404_NOT_FOUND, 'Assistant message not found.')

        assistant_idx = messages.index(assistant_msg)
        user_msg = None
        user_query = ''
        for msg in messages:
            if msg.message_id == assistant_msg.message_id and msg.role == 'user':
                user_msg = msg
                user_query = str(msg.content or '').strip()
                break
        if not user_query:
            for prev in reversed(messages[:assistant_idx]):
                if prev.role == 'user' and prev.content:
                    user_msg = prev
                    user_query = str(prev.content).strip()
                    break
        if not user_query:
            return api_error(status.HTTP_400_BAD_REQUEST, 'Cannot locate user query for this message.')

        if user_msg and user_msg.to_dict().get('attachments'):
            return api_error(
                status.HTTP_400_BAD_REQUEST,
                'Cannot export chat turn with attachments: evaluation replay currently supports text-only conversations.',
            )
        if export_type == 'chat':
            if not getattr(assistant_msg, 'as_context', True):
                return api_error(
                    status.HTTP_400_BAD_REQUEST,
                    'Cannot export chat turn from before a context reset: original conversation history boundary is no longer available.',
                )
            for prev in messages[:assistant_idx]:
                if prev.message_id == assistant_msg.message_id:
                    continue
                if not getattr(prev, 'as_context', True):
                    continue
                if prev.to_dict().get('attachments'):
                    return api_error(
                        status.HTTP_400_BAD_REQUEST,
                        'Cannot export chat turn whose conversation history contains attachments: '
                        'evaluation replay currently supports text-only conversations.',
                    )

        msg_dict = assistant_msg.to_dict()
        thought_process = ChatMessageThoughtProcess.objects.get_thought_process_from_session_uuid_and_message_id(
            session_uuid, assistant_msg.message_id
        )
        identities = _extract_record_identities_from_chat(msg_dict.get('sources'), thought_process)

        try:
            writer = SeafileEvalWriter()
        except ValueError as e:
            return api_error(status.HTTP_400_BAD_REQUEST, str(e))

        try:
            existing_corpus_meta = _validate_corpus_project_binding(writer, corpus_id, project)
            existing_dataset_meta = _validate_existing_dataset_meta(writer, dataset_id, corpus_id, export_type)
        except ValueError as e:
            return api_error(status.HTTP_409_CONFLICT, str(e))

        overwrite = bool(request.data.get('overwrite', False))
        proj_part = _readable_filename_part(project.project_name, max_len=20)
        query_part = _readable_filename_part(user_query or getattr(session, 'session_name', ''), max_len=40)
        session_title = str(getattr(session, 'session_name', '') or '').strip()
        case_prefix = 'chat' if export_type == 'chat' else 'ret'
        fname_parts = [p for p in (case_prefix, proj_part, query_part, session_uuid[:8], str(assistant_msg.message_id)) if p]
        case_filename = '_'.join(fname_parts) + '.json'
        case_rel = f'datasets/{dataset_id}/{case_filename}'
        if not overwrite and writer.read_json_if_exists(case_rel) is not None:
            return api_error(
                status.HTTP_409_CONFLICT,
                f'Case "{case_filename}" already exists in dataset "{dataset_id}". '
                'Pass overwrite=true to explicitly overwrite reviewed case.',
            )

        seadb_api = SeaDBAPI()
        grouped = {}
        for source_type, conn_id, rec_id in identities:
            grouped.setdefault((source_type, conn_id), []).append(rec_id)

        connections_used = []
        resolved_groups = []
        expected_doc_ids = []
        uploaded_record_paths = []
        skipped_doc_ids = []
        missing_references = []
        for (source_type, conn_id), rec_ids in grouped.items():
            unique_rec_ids = list(dict.fromkeys(rec_ids))
            conn = None
            if conn_id is not None:
                conn = ProjectConnections.objects.get_connection_in_project_by_id(project_uuid, conn_id)
                if not conn:
                    for rid in unique_rec_ids:
                        missing_references.append({
                            'source_type': source_type,
                            'connection_id': conn_id,
                            'record_id': rid,
                            'reason': 'connection_not_found',
                        })
                    continue
                connections_used.append(conn)
            resolved_groups.append((source_type, conn_id, conn, unique_rec_ids))

        if export_type == 'retrieval' and not resolved_groups:
            return api_error(
                status.HTTP_400_BAD_REQUEST,
                'None of the referenced source records could be exported; cannot create an empty retrieval case.',
            )

        _upsert_corpus_meta(
            writer, corpus_id, project, seadb_api, connections_used,
            existing_meta=existing_corpus_meta,
        )

        for source_type, conn_id, conn, unique_rec_ids in resolved_groups:
            paths, doc_ids, skipped, _ = _export_records(
                writer, seadb_api, corpus_id, project.uuid, source_type, conn,
                overwrite=overwrite, record_ids=unique_rec_ids,
            )
            found_count = len(doc_ids) + len(skipped)
            if found_count < len(unique_rec_ids):
                missing_references.append({
                    'source_type': source_type,
                    'connection_id': conn_id,
                    'requested_record_ids': unique_rec_ids,
                    'exported_or_existing_count': found_count,
                    'missing_count': len(unique_rec_ids) - found_count,
                    'reason': 'record_not_found',
                })
            skipped_doc_ids.extend(skipped)
            expected_doc_ids.extend(skipped)
            expected_doc_ids.extend(doc_ids)
            uploaded_record_paths.extend(paths)

        if export_type == 'retrieval' and not expected_doc_ids:
            return api_error(
                status.HTTP_400_BAD_REQUEST,
                'None of the referenced source records could be exported; cannot create an empty retrieval case.',
            )

        dataset_meta_rel = f'datasets/{dataset_id}/_dataset_meta.json'
        if not existing_dataset_meta:
            writer.write_json(dataset_meta_rel, {
                'dataset_id': dataset_id,
                'corpus_id': corpus_id,
                'eval_type': export_type,
                'description': f'{export_type.capitalize()} evaluation cases exported from {project.project_name}',
            })

        if export_type == 'chat':
            assistant_idx = messages.index(assistant_msg)
            history = []
            for prev in messages[:assistant_idx]:
                if prev.message_id == assistant_msg.message_id:
                    continue
                if not getattr(prev, 'as_context', True):
                    continue
                if prev.role in ('user', 'assistant') and prev.content:
                    history.append({
                        'role': prev.role,
                        'content': str(prev.content).strip(),
                    })
            case_id = f"chat_{session_uuid[:8]}_{assistant_msg.message_id}"
            case_payload = {
                'case_id': case_id,
                'corpus_id': corpus_id,
                'enabled': False,
                'mode': 'internal',
                'conversation_history': history,
                'query': user_query,
                'expected_doc_ids': expected_doc_ids,
                'reference_answer': str(assistant_msg.content or '').strip(),
                'must_mention': [],
                'must_not_mention': [],
                'notes': (
                    f'Exported from project "{project.project_name}" | chat "{session_title}" '
                    f'(session={session_uuid}, message={assistant_msg.message_id}). '
                    'Review reference_answer and expected_doc_ids then set enabled=true.'
                ),
            }
        else:
            case_id = f"ret_{session_uuid[:8]}_{assistant_msg.message_id}"
            case_payload = {
                'case_id': case_id,
                'corpus_id': corpus_id,
                'enabled': False,
                'search_scope': search_scope,
                'query': user_query,
                'expected_doc_ids': expected_doc_ids,
                'match_mode': 'any',
                'notes': (
                    f'Exported from project "{project.project_name}" | chat "{session_title}" '
                    f'(session={session_uuid}, message={assistant_msg.message_id}). '
                    'Review expected_doc_ids then set enabled=true.'
                ),
            }
        case_path = writer.write_json(case_rel, case_payload)

        return Response({
            'success': True,
            'export_type': export_type,
            'case_id': case_id,
            'case_filename': case_filename,
            'case_path': case_path,
            'exported_records_count': len(uploaded_record_paths),
            'skipped_existing_count': len(skipped_doc_ids),
            'exported_doc_ids': expected_doc_ids,
            'missing_references': missing_references,
        }, status=status.HTTP_200_OK)


class EvalExportRecordsView(APIView):
    """Batch-export records to a Seafile corpus. Filenames retain the first exported title.

    A repeat export of the same logical ID skips the record or updates it in place with overwrite=true.
    """

    authentication_classes = (TokenAuthentication, SessionAuthentication)
    permission_classes = (IsAuthenticated, IsOrgAdmin)
    throttle_classes = (UserRateThrottle,)

    @require_org_context
    def post(self, request, project_uuid):
        project = Projects.objects.get_project_by_uuid(project_uuid)
        if not project:
            return api_error(status.HTTP_404_NOT_FOUND, 'Project not found.')
        if not check_project_permission(request.user.username, project.workspace.owner):
            return api_error(status.HTTP_403_FORBIDDEN, 'Permission denied.')

        try:
            corpus_id = _safe_identifier(request.data.get('corpus_id'), 'corpus_id')
        except ValueError as e:
            return api_error(status.HTTP_400_BAD_REQUEST, str(e))

        source_type = str(request.data.get('source_type') or '').strip()
        connection_id = request.data.get('connection_id')
        record_ids = request.data.get('record_ids')
        raw_limit = request.data.get('limit', 20)
        if isinstance(raw_limit, (bool, float)):
            return api_error(status.HTTP_400_BAD_REQUEST, 'limit must be a positive integer.')
        try:
            limit = int(raw_limit)
            if limit <= 0:
                raise ValueError()
        except (TypeError, ValueError):
            return api_error(status.HTTP_400_BAD_REQUEST, 'limit must be a positive integer.')
        raw_cursor_pk = request.data.get('cursor_pk')
        cursor_pk = None
        if raw_cursor_pk is not None and str(raw_cursor_pk).strip() != '':
            if not str(raw_cursor_pk).strip().isdigit():
                return api_error(status.HTTP_400_BAD_REQUEST, 'cursor_pk must be a positive integer.')
            cursor_pk = int(str(raw_cursor_pk).strip())

        conn = None
        if connection_id is not None and connection_id != '':
            conn = ProjectConnections.objects.get_connection_in_project_by_id(project_uuid, int(connection_id))
            if not conn:
                return api_error(status.HTTP_404_NOT_FOUND, 'Connection not found.')
            source_type = conn.type

        if source_type not in SUPPORTED_EVAL_SOURCE_TYPES:
            return api_error(
                status.HTTP_400_BAD_REQUEST,
                f'Unsupported source_type: {source_type}. Supported: {sorted(SUPPORTED_EVAL_SOURCE_TYPES)}',
            )
        if source_type in SUPPORTED_EVAL_CONNECTION_TYPES and conn is None:
            return api_error(status.HTTP_400_BAD_REQUEST, 'connection_id is required for this source_type.')

        try:
            writer = SeafileEvalWriter()
        except ValueError as e:
            return api_error(status.HTTP_400_BAD_REQUEST, str(e))

        try:
            existing_corpus_meta = _validate_corpus_project_binding(writer, corpus_id, project)
        except ValueError as e:
            return api_error(status.HTTP_409_CONFLICT, str(e))

        overwrite = bool(request.data.get('overwrite', False))
        seadb_api = SeaDBAPI()
        _upsert_corpus_meta(
            writer, corpus_id, project, seadb_api, [conn] if conn else [],
            existing_meta=existing_corpus_meta,
        )
        uploaded_paths, doc_ids, skipped_doc_ids, scan_state = _export_records(
            writer, seadb_api, corpus_id, project.uuid, source_type, conn,
            overwrite=overwrite, record_ids=record_ids, limit=limit, cursor_pk=cursor_pk,
        )

        return Response({
            'success': True,
            'corpus_id': corpus_id,
            'source_type': source_type,
            'exported_records_count': len(uploaded_paths),
            'skipped_existing_count': len(skipped_doc_ids),
            'exported_doc_ids': doc_ids,
            'has_more': scan_state['has_more'],
            'scan_limit_reached': scan_state['scan_limit_reached'],
            'next_cursor_pk': scan_state['next_cursor_pk'],
        }, status=status.HTTP_200_OK)


def _parse_iso_dt(value):
    if not value or not isinstance(value, str):
        return None
    s = value.strip()
    if s.endswith('Z'):
        s = s[:-1] + '+00:00'
    try:
        dt = datetime.datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt
    except Exception:
        return None


def _parse_source_identity(source_type, source_id):
    st = str(source_type or '').strip()
    sid = str(source_id or '').strip()
    if st not in SUPPORTED_EVAL_SOURCE_TYPES or not sid:
        return None, None, None
    if st in SUPPORTED_EVAL_EXTRA_TYPES:
        return (st, None, int(sid)) if sid.isdigit() else (None, None, None)
    if '_' in sid:
        c_part, r_part = sid.split('_', 1)
        if c_part.isdigit() and r_part.isdigit():
            return st, int(c_part), int(r_part)
    return None, None, None


def _extract_record_identities_from_agent_actions(actions):
    identities = []
    seen = set()

    def _add(source_type, connection_id, record_id):
        if source_type not in SUPPORTED_EVAL_SOURCE_TYPES or record_id is None:
            return
        try:
            rec_id = int(record_id)
        except (TypeError, ValueError):
            return
        if source_type in SUPPORTED_EVAL_EXTRA_TYPES:
            conn_id = None
        else:
            try:
                conn_id = int(connection_id)
            except (TypeError, ValueError):
                return
        key = (source_type, conn_id, rec_id)
        if key not in seen:
            seen.add(key)
            identities.append(key)

    for act in (actions or []):
        if not isinstance(act, dict):
            continue
        raw_refs = act.get('references')
        if isinstance(raw_refs, str) and raw_refs.strip():
            try:
                raw_refs = json.loads(raw_refs)
            except Exception:
                raw_refs = []
        if isinstance(raw_refs, list):
            for ref in raw_refs:
                if isinstance(ref, dict):
                    _add(ref.get('type') or ref.get('source_type'), ref.get('connection_id'), ref.get('_id') or ref.get('record_id'))

        raw_args = act.get('tool_arguments')
        if isinstance(raw_args, str) and raw_args.strip():
            try:
                raw_args = json.loads(raw_args)
            except Exception:
                raw_args = {}
        if isinstance(raw_args, dict):
            for target in raw_args.get('targets') or []:
                if isinstance(target, dict):
                    _add(target.get('source_type') or target.get('type'), target.get('connection_id'), target.get('record_id') or target.get('_id'))
    return identities


class EvalExportAgentRunView(APIView):
    """Org Admin endpoint: export an Agent Run as an AgentCase with time-truncated comments & human feedback."""

    authentication_classes = (TokenAuthentication, SessionAuthentication)
    permission_classes = (IsAuthenticated, IsOrgAdmin)
    throttle_classes = (UserRateThrottle,)

    @require_org_context
    def post(self, request, project_uuid):
        project = Projects.objects.get_project_by_uuid(project_uuid)
        if not project:
            return api_error(status.HTTP_404_NOT_FOUND, 'Project not found.')
        if not check_project_permission(request.user.username, project.workspace.owner):
            return api_error(status.HTTP_403_FORBIDDEN, 'Permission denied.')

        run_id = request.data.get('run_id')
        if run_id is None or not str(run_id).strip().isdigit():
            return api_error(status.HTTP_400_BAD_REQUEST, 'Valid integer run_id is required.')
        run_id = int(run_id)

        try:
            corpus_id = _safe_identifier(request.data.get('corpus_id'), 'corpus_id')
            dataset_id = _safe_identifier(request.data.get('dataset_id'), 'dataset_id')
        except ValueError as e:
            return api_error(status.HTTP_400_BAD_REQUEST, str(e))

        seadb_api = SeaDBAPI()
        runs_table = SchemaTables.AGENT_RUNS.table_name()
        actions_table = SchemaTables.AGENT_ACTIONS.table_name()

        run_rows = (
            seadb_api.query_rows(project.uuid, f"SELECT * FROM `{runs_table}` WHERE `_pk` = {run_id} LIMIT 0, 1", convert_keys=True) or {}
        ).get('results') or []
        if not run_rows:
            return api_error(status.HTTP_404_NOT_FOUND, 'Agent run not found.')
        run_row = run_rows[0]

        action_rows = (
            seadb_api.query_rows(
                project.uuid,
                f"SELECT * FROM `{actions_table}` WHERE `run_id` = {run_id} ORDER BY `_pk` ASC LIMIT 0, 500",
                convert_keys=True,
            ) or {}
        ).get('results') or []

        raw_event = run_row.get('event')
        if isinstance(raw_event, str):
            try:
                event_dict = json.loads(raw_event)
            except Exception:
                event_dict = {}
        elif isinstance(raw_event, dict):
            event_dict = dict(raw_event)
        else:
            event_dict = {}

        trigger_source = event_dict.get('trigger_source') if isinstance(event_dict.get('trigger_source'), dict) else {}
        trig_type = trigger_source.get('type') or run_row.get('owner_source_type')
        trig_sid = trigger_source.get('id') or run_row.get('owner_source_id')
        source_type, conn_id, rec_id = _parse_source_identity(trig_type, trig_sid)
        if not source_type or rec_id is None:
            return api_error(status.HTTP_400_BAD_REQUEST, f'Unsupported or invalid trigger source: {trig_type}:{trig_sid}')

        trigger_conn = None
        if conn_id is not None:
            trigger_conn = ProjectConnections.objects.get_connection_in_project_by_id(project_uuid, conn_id)
            if not trigger_conn:
                return api_error(status.HTTP_404_NOT_FOUND, 'Trigger connection not found.')

        trig_records, _ = _fetch_seadb_records(
            seadb_api, project.uuid, source_type, trigger_conn, record_ids=[rec_id]
        )
        if not trig_records:
            return api_error(status.HTTP_404_NOT_FOUND, 'Trigger record not found in SeaDB.')
        _, trigger_record_payload = trig_records[0]

        # Truncate post-run comments using run.started_at to avoid time-travel leakage
        run_started_dt = _parse_iso_dt(run_row.get('started_at'))
        event_type_str = str(event_dict.get('type') or '').strip()
        truncated_comments = 0
        if isinstance(trigger_record_payload.get('sub_records'), dict):
            for sub_key, items in list(trigger_record_payload['sub_records'].items()):
                if not isinstance(items, list):
                    continue
                kept = []
                for item in items:
                    # For Discourse forums, post_number == 1 is the opening topic body itself: always keep it.
                    if source_type == ConnectionType.DISCOURSE_FORUM.value and item.get('post_number') == 1:
                        kept.append(item)
                        continue
                    # For topic-added events, no follow-up replies existed yet at trigger time.
                    if source_type == ConnectionType.DISCOURSE_FORUM.value and event_type_str == 'discourse_topic_added':
                        truncated_comments += 1
                        continue
                    if run_started_dt is not None:
                        item_dts = [
                            dt for ts_col in ('created_at', 'created_time', 'date', 'updated_at', 'modified_time')
                            if (dt := _parse_iso_dt(item.get(ts_col))) is not None
                        ]
                        if item_dts and max(item_dts) > run_started_dt:
                            truncated_comments += 1
                            continue
                    kept.append(item)
                trigger_record_payload['sub_records'][sub_key] = kept

        try:
            writer = SeafileEvalWriter()
        except ValueError as e:
            return api_error(status.HTTP_400_BAD_REQUEST, str(e))

        try:
            existing_corpus_meta = _validate_corpus_project_binding(writer, corpus_id, project)
            existing_dataset_meta = _validate_existing_dataset_meta(writer, dataset_id, corpus_id, 'agent')
        except ValueError as e:
            return api_error(status.HTTP_409_CONFLICT, str(e))

        overwrite = bool(request.data.get('overwrite', False))
        case_id = f'agent_run_{run_id}'
        trigger_title = str(
            trigger_record_payload['fields'].get('title')
            or run_row.get('owner_source_title')
            or ''
        ).strip()
        proj_part = _readable_filename_part(project.project_name, max_len=20)
        title_part = _readable_filename_part(trigger_title, max_len=40)
        case_filename = '_'.join(
            p for p in ('agent', proj_part, source_type, title_part, f'run{run_id}') if p
        ) + '.json'
        case_rel = f'datasets/{dataset_id}/{case_filename}'
        if not overwrite and writer.read_json_if_exists(case_rel) is not None:
            return api_error(
                status.HTTP_409_CONFLICT,
                f'Case "{case_filename}" already exists in dataset "{dataset_id}". '
                'Pass overwrite=true to explicitly overwrite reviewed case.',
            )

        # Export referenced supporting documents to Corpus (skipping trigger record itself)
        identities = _extract_record_identities_from_agent_actions(action_rows)

        # Preserve linked_ticket as a portable logical_doc_id unless it was created/linked by this run's confirmed suggestion
        created_or_linked_ticket_post_run = any(
            act.get('action_type') == 'suggestion'
            and str(act.get('tool_name') or '').strip() in (
                'suggest_create_ticket', 'suggest_link_ticket', 'suggest_link_existing_ticket',
            )
            and str(act.get('status') or '').strip().lower() in ('confirmed', 'executed')
            for act in action_rows
        )
        extra_non_analysis_doc_ids = set()
        for act in action_rows:
            if (
                act.get('action_type') == 'suggestion'
                and str(act.get('tool_name') or '').strip() == 'suggest_link_existing_ticket'
                and str(act.get('status') or '').strip().lower() in ('confirmed', 'executed')
            ):
                raw_p = act.get('suggestion_payload')
                if isinstance(raw_p, str) and raw_p.strip():
                    try:
                        p_obj = json.loads(raw_p)
                    except Exception:
                        p_obj = {}
                elif isinstance(raw_p, dict):
                    p_obj = raw_p
                else:
                    p_obj = {}
                rel_t = p_obj.get('related_ticket') if isinstance(p_obj, dict) else None
                if isinstance(rel_t, dict):
                    rel_t = rel_t.get('record_id') or rel_t.get('_pk') or rel_t.get('id')
                if rel_t is not None and str(rel_t).strip().isdigit():
                    target_pk = int(str(rel_t).strip())
                    target_key = (ExtraSourceType.TICKET.value, None, target_pk)
                    if target_key not in identities:
                        identities.append(target_key)
                        extra_non_analysis_doc_ids.add(f'ticket:{target_pk}')
        linked_ticket_doc_id = None
        raw_linked_ticket = (trigger_record_payload.get('fields') or {}).get('linked_ticket')
        if created_or_linked_ticket_post_run:
            if isinstance(trigger_record_payload.get('fields'), dict) and 'linked_ticket' in trigger_record_payload['fields']:
                trigger_record_payload['fields']['linked_ticket'] = None
        elif raw_linked_ticket is not None and str(raw_linked_ticket).strip().isdigit():
            lt_pk = int(raw_linked_ticket)
            linked_ticket_doc_id = f'ticket:{lt_pk}'
            trigger_record_payload['fields']['linked_ticket'] = None
            lt_key = (ExtraSourceType.TICKET.value, None, lt_pk)
            if lt_key not in identities:
                identities.append(lt_key)

        # Revert post-run field mutations (issue_type / labels) applied by confirmed
        # suggest_modify_type / suggest_assign_labels actions so the exported fixture
        # reflects the pre-run trigger state instead of the already-handled state.
        trigger_fields = trigger_record_payload.get('fields')
        if isinstance(trigger_fields, dict):
            has_confirmed_modify_type = any(
                act.get('action_type') == 'suggestion'
                and str(act.get('tool_name') or '').strip() == 'suggest_modify_type'
                and str(act.get('status') or '').strip().lower() in ('confirmed', 'executed')
                for act in action_rows
            )
            if has_confirmed_modify_type:
                for type_col in ('issue_type', 'type'):
                    if type_col in trigger_fields:
                        trigger_fields[type_col] = None

            confirmed_added_labels = set()
            for act in action_rows:
                if (
                    act.get('action_type') == 'suggestion'
                    and str(act.get('tool_name') or '').strip() == 'suggest_assign_labels'
                    and str(act.get('status') or '').strip().lower() in ('confirmed', 'executed')
                ):
                    raw_p = act.get('suggestion_payload')
                    if isinstance(raw_p, str) and raw_p.strip():
                        try:
                            p_obj = json.loads(raw_p)
                        except Exception:
                            p_obj = {}
                    elif isinstance(raw_p, dict):
                        p_obj = raw_p
                    else:
                        p_obj = {}
                    for lb in (p_obj.get('suggested_labels') or []):
                        if isinstance(lb, str) and lb.strip():
                            confirmed_added_labels.add(lb.strip().casefold())
            if confirmed_added_labels:
                for label_col in ('labels', 'tags'):
                    if isinstance(trigger_fields.get(label_col), list):
                        trigger_fields[label_col] = [
                            lb for lb in trigger_fields[label_col]
                            if not (isinstance(lb, str) and lb.strip().casefold() in confirmed_added_labels)
                        ]

        grouped = {}
        for st, cid, rid in identities:
            if (st, cid, rid) == (source_type, conn_id, rec_id):
                continue
            grouped.setdefault((st, cid), []).append(rid)

        connections_used = [trigger_conn] if trigger_conn else []
        resolved_groups = []
        missing_references = []
        for (st, cid), rids in grouped.items():
            unique_rids = list(dict.fromkeys(rids))
            conn = None
            if cid is not None:
                conn = ProjectConnections.objects.get_connection_in_project_by_id(project_uuid, cid)
                if not conn:
                    for rid in unique_rids:
                        missing_references.append({
                            'source_type': st,
                            'connection_id': cid,
                            'record_id': rid,
                            'reason': 'connection_not_found',
                        })
                    continue
                connections_used.append(conn)
            resolved_groups.append((st, cid, conn, unique_rids))

        _upsert_corpus_meta(
            writer, corpus_id, project, seadb_api, connections_used,
            existing_meta=existing_corpus_meta,
        )

        ref_doc_ids = []
        uploaded_record_paths = []
        skipped_doc_ids = []
        for st, cid, conn, unique_rids in resolved_groups:
            paths, doc_ids, skipped, _ = _export_records(
                writer, seadb_api, corpus_id, project.uuid, st, conn,
                overwrite=overwrite, record_ids=unique_rids,
            )
            found_count = len(doc_ids) + len(skipped)
            if found_count < len(unique_rids):
                missing_references.append({
                    'source_type': st,
                    'connection_id': cid,
                    'requested_record_ids': unique_rids,
                    'exported_or_existing_count': found_count,
                    'missing_count': len(unique_rids) - found_count,
                    'reason': 'record_not_found',
                })
            skipped_doc_ids.extend(skipped)
            ref_doc_ids.extend(skipped)
            ref_doc_ids.extend(doc_ids)
            uploaded_record_paths.extend(paths)

        # Convert human-confirmed / canceled suggestions into assertion drafts
        expected_tools = []
        forbidden_tools = []
        tool_assertions = {}
        for act in action_rows:
            if act.get('action_type') != 'suggestion':
                continue
            tname = str(act.get('tool_name') or '').strip()
            if not tname:
                continue
            act_status = str(act.get('status') or '').strip().lower()
            raw_payload = act.get('suggestion_payload')
            if isinstance(raw_payload, str) and raw_payload.strip():
                try:
                    payload_obj = json.loads(raw_payload)
                except Exception:
                    payload_obj = {}
            elif isinstance(raw_payload, dict):
                payload_obj = raw_payload
            else:
                payload_obj = {}

            if act_status in ('confirmed', 'executed'):
                if tname not in expected_tools:
                    expected_tools.append(tname)
                if tname == 'suggest_assign_labels':
                    labels = payload_obj.get('suggested_labels') or []
                    if labels:
                        tool_assertions[tname] = {'must_include_all': labels}
                elif tname == 'suggest_modify_type':
                    tval = payload_obj.get('suggested_type')
                    if tval:
                        tool_assertions[tname] = {'expected_type': str(tval)}
                elif tname == 'suggest_link_existing_ticket':
                    rel_t = payload_obj.get('related_ticket')
                    if isinstance(rel_t, dict):
                        rel_t = rel_t.get('record_id') or rel_t.get('_pk') or rel_t.get('id')
                    if rel_t is not None and str(rel_t).strip().isdigit():
                        tool_assertions[tname] = {'expected_ticket_doc_id': f'ticket:{int(str(rel_t).strip())}'}
                elif tname == 'suggest_reply':
                    content_preview = str(act.get('suggestion_content') or '').strip()
                    tool_assertions[tname] = {
                        'reference_reply': content_preview,
                        'criteria': (
                            'Evaluate the customer-support communication quality of Actual Output in response to Input: '
                            'it should maintain a polite, empathetic, and professional tone, present clear and actionable '
                            'troubleshooting steps (or ask targeted clarifying questions when diagnostic details are missing), '
                            'and avoid speculative promises or raw internal jargon.'
                        ),
                    }
            elif act_status == 'cancelled':
                if tname not in forbidden_tools:
                    forbidden_tools.append(tname)

        forbidden_tools = [t for t in forbidden_tools if t not in expected_tools]

        clean_event = {k: v for k, v in event_dict.items() if k != 'trigger_source'}
        if not clean_event.get('type'):
            clean_event['type'] = f'{source_type}_added'

        dataset_meta_rel = f'datasets/{dataset_id}/_dataset_meta.json'
        if not existing_dataset_meta:
            writer.write_json(dataset_meta_rel, {
                'dataset_id': dataset_id,
                'corpus_id': corpus_id,
                'eval_type': 'agent',
                'description': f'Agent evaluation cases exported from {project.project_name}',
            })

        expected_skip_handling = None
        if isinstance(run_row.get('skip_handling'), bool):
            expected_skip_handling = run_row['skip_handling']
        else:
            for act in action_rows:
                payload_obj = act.get('payload')
                if isinstance(payload_obj, str):
                    try:
                        payload_obj = json.loads(payload_obj)
                    except Exception:
                        payload_obj = None
                if isinstance(payload_obj, dict) and isinstance(payload_obj.get('skip_handling'), bool):
                    expected_skip_handling = payload_obj['skip_handling']
                    break

        case_payload = {
            'case_id': case_id,
            'corpus_id': corpus_id,
            'enabled': False,
            'fixture': {
                'incoming_record': {
                    'source_type': trigger_record_payload['source_type'],
                    'connection_key': trigger_record_payload['connection_key'],
                    'fields': trigger_record_payload['fields'],
                    'sub_records': trigger_record_payload['sub_records'],
                },
                'event': clean_event,
                'exclude_doc_ids': [trigger_record_payload['logical_doc_id']],
                **({'linked_ticket_doc_id': linked_ticket_doc_id} if linked_ticket_doc_id else {}),
            },
            'expected': {
                **({'skip_handling': expected_skip_handling} if expected_skip_handling is not None else {}),
                'expected_reference_doc_ids': [
                    d for d in dict.fromkeys(ref_doc_ids)
                    if d != linked_ticket_doc_id and d not in extra_non_analysis_doc_ids
                ],
                'expected_tools': expected_tools,
                'forbidden_tools': forbidden_tools,
                'tool_assertions': tool_assertions,
            },
            'notes': (
                f'Exported from project "{project.project_name}" | {source_type} "{trigger_title}" '
                f'(record_id={rec_id}, event={clean_event.get("type")}, run_id={run_id}, '
                f'started_at={run_row.get("started_at")}, truncated_post_run_comments={truncated_comments}, '
                f'missing_references={len(missing_references)}). '
                'Review expected assertions then set enabled=true.'
            ),
        }
        case_path = writer.write_json(case_rel, case_payload)

        return Response({
            'success': True,
            'case_id': case_id,
            'case_filename': case_filename,
            'case_path': case_path,
            'exported_records_count': len(uploaded_record_paths),
            'skipped_existing_count': len(skipped_doc_ids),
            'truncated_comments_count': truncated_comments,
            'missing_references': missing_references,
        }, status=status.HTTP_200_OK)
