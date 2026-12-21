import json
import logging
import time
from uuid import UUID, uuid4

from django.core.cache import cache
from django.db import transaction
from django.http import StreamingHttpResponse
from rest_framework.response import Response

from seahub.chats.constants import AI_REPLY_TIMEOUT
from seahub.portal.chat.utils import (
    build_portal_message_result, iter_portal_chat_stream_data, rewrite_portal_chat_image_urls, serialize_portal_chat_message,
)
from seahub.portal.chat.widget_auth import widget_policy_is_current
from seahub.portal.models import PortalChatMessages, PortalChatSessions
from seahub.portal.utils import get_portal_settings
from seahub.project.models import Projects


logger = logging.getLogger(__name__)
LEASE_SECONDS = AI_REPLY_TIMEOUT * 2 + 30
HEARTBEAT_SECONDS = 10
MAX_QUERY_CHARS = 4000
MAX_EVENT_BYTES = 1024 * 1024
WIDGET_SOURCE_FIELDS = ('title', 'url', 'ai_summary', 'type')
WIDGET_SOURCE_TIME_FIELDS = ('bumped_at', 'mtime', 'updated_at', 'modified_time')


def widget_error(status, code):
    return Response({'error_code': code}, status=status)


def widget_send_fields(data):
    if not isinstance(data, dict) or set(data) - {'query', 'session_uuid', 'stream'}:
        return None
    query, session_uuid = data.get('query'), data.get('session_uuid')
    if not isinstance(query, str) or not query.strip() or len(query) > MAX_QUERY_CHARS:
        return None
    if 'stream' in data and type(data['stream']) is not bool:
        return None
    try:
        if not isinstance(session_uuid, str) or str(UUID(session_uuid)) != session_uuid:
            return None
    except ValueError:
        return None
    return query, session_uuid, data.get('stream')


def _lease_key(session_uuid):
    return f'portal:widget:run:{session_uuid}'


class WidgetRunLost(Exception):
    pass


class WidgetRun:
    """Serialize cache lease transitions and commits on the same session row."""

    def __init__(self, session):
        self.session_uuid = session.session_uuid
        self.session_pk = session.pk
        self.key = _lease_key(self.session_uuid)
        self.run_id = uuid4().hex
        self.renewed_at = 0
        self.released = False

    def _lock_session(self):
        return PortalChatSessions.objects.select_for_update().filter(pk=self.session_pk).values_list('pk', flat=True).first()

    def acquire(self):
        with transaction.atomic():
            if not self._lock_session() or not cache.add(self.key, self.run_id, LEASE_SECONDS):
                return False
            self.renewed_at = time.monotonic()
            return True

    def _check_owner(self):
        if not self._lock_session() or cache.get(self.key) != self.run_id:
            raise WidgetRunLost

    def renew(self, force=False):
        if not force and time.monotonic() - self.renewed_at < HEARTBEAT_SECONDS:
            return False
        with transaction.atomic():
            self._check_owner()
            if not cache.touch(self.key, LEASE_SECONDS):
                raise WidgetRunLost
            self.renewed_at = time.monotonic()
            return True

    def save(self, visitor, query, message_id, reply, sources):
        with transaction.atomic():
            self._check_owner()
            project = Projects.objects.select_for_update().get(uuid=visitor.install.project_uuid, deleted=False)
            if not widget_policy_is_current(visitor, project, get_portal_settings(project)):
                raise WidgetRunLost
            return build_portal_message_result(
                {'ai_reply': reply, 'sources': sources}, visitor.install.project_uuid,
                self.session_uuid, message_id, query, visitor.uuid, raise_on_save_error=True,
            )

    def release(self):
        if self.released:
            return
        try:
            with transaction.atomic():
                self._check_owner()
                cache.delete(self.key)
        except WidgetRunLost:
            pass
        except Exception:
            logger.warning('Could not release Widget chat lease; it will expire.')
        self.released = True


def _widget_source(source):
    if not isinstance(source, dict):
        return {}
    public = {key: source[key] for key in WIDGET_SOURCE_FIELDS if isinstance(source.get(key), str)}
    for key in WIDGET_SOURCE_TIME_FIELDS:
        value = source.get(key)
        if isinstance(value, str) and value:
            public['updated_at'] = value
            break
    return public


def _widget_message(entry, project_uuid, username):
    data = serialize_portal_chat_message(entry, project_uuid, username)
    return {
        'id': data['id'],
        'role': data['role'],
        'content': data['content'],
        # Keep source slots aligned with numbered references in the answer.
        'sources': [_widget_source(source) for source in data['sources']],
    }


def widget_history(project_uuid, session_uuid, username):
    with transaction.atomic():
        # Read running state and history under the same lock used by the writer.
        if not PortalChatSessions.objects.select_for_update().filter(session_uuid=session_uuid).exists():
            return widget_error(404, 'session_not_found')
        running = cache.get(_lease_key(session_uuid)) is not None
        messages = [
            _widget_message(entry, project_uuid, username)
            for entry in PortalChatMessages.objects.filter(session_uuid=session_uuid, role__in=('user', 'assistant')).order_by('id')
        ]
    return Response({'messages': messages, 'running_task': running})


def _sse(payload):
    return f'data: {json.dumps(payload)}\n\n'


class WidgetReplyStream:
    def __init__(self, run, visitor, params, fetch_reply):
        self.run = run
        self.events = self._events(visitor, params, fetch_reply)

    def __iter__(self):
        return self.events

    def close(self):
        try:
            self.events.close()
        finally:
            self.run.release()

    def _events(self, visitor, params, fetch_reply):
        started = time.monotonic()
        first_answer_ms = None
        outcome = 'closed'
        try:
            self.run.renew(force=True)
            yield _sse({'status': {'type': 'processing'}})
            result = None
            project_uuid = visitor.install.project_uuid
            with fetch_reply() as upstream:
                upstream.raise_for_status()
                for content in iter_portal_chat_stream_data(upstream, chunk_size=128, max_line_bytes=MAX_EVENT_BYTES):
                    if self.run.renew() and not _widget_portal_is_current(visitor):
                        raise WidgetRunLost
                    if not content or content.startswith((':', 'event:', 'id:', 'retry:')):
                        continue
                    if content == '[DONE]':
                        break
                    if content.startswith('[ERROR'):
                        raise ValueError('AI stream did not complete')
                    data = json.loads(content)
                    if isinstance(data.get('results'), dict):
                        result = data['results']
                        break
                    if isinstance(data.get('answer'), str) and data['answer']:
                        answer = rewrite_portal_chat_image_urls(
                            project_uuid, data['answer'], params['session_uuid'], params['message_id'], visitor.uuid,
                        )
                        if first_answer_ms is None:
                            first_answer_ms = round((time.monotonic() - started) * 1000)
                        yield _sse({'answer': answer})
            if result is None:
                raise ValueError('Missing final Widget reply')
            saved, error = _save_reply(self.run, visitor, params, result)
            outcome = error or 'saved'
            yield _sse({'error': {'code': error}} if error else {'results': saved})
            yield 'data: [DONE]\n\n'
        except WidgetRunLost:
            outcome = 'reply_not_saved'
            yield _sse({'error': {'code': 'reply_not_saved'}})
            yield 'data: [DONE]\n\n'
        except Exception:
            outcome = 'upstream_unavailable'
            yield _sse({'error': {'code': 'upstream_unavailable'}})
            yield 'data: [DONE]\n\n'
        finally:
            self.run.release()
            logger.log(
                logging.INFO if outcome in ('saved', 'closed') else logging.WARNING,
                'Widget stream finished: install=%s project=%s outcome=%s first_answer_ms=%s duration_ms=%d',
                visitor.install.widget_id, visitor.install.project_uuid, outcome, first_answer_ms,
                round((time.monotonic() - started) * 1000),
            )


def _save_reply(run, visitor, params, result):
    reply = result.get('ai_reply', result.get('answer')) if isinstance(result, dict) else None
    if not isinstance(reply, str) or not reply.strip():
        return None, 'upstream_unavailable'
    sources = result.get('sources')
    if not isinstance(sources, list):
        sources = []
    try:
        saved = run.save(visitor, params['query'], params['message_id'], reply, sources)
    except Exception:
        return None, 'reply_not_saved'
    return {
        'ai_reply': saved['ai_reply'],
        'user_message_id': saved['user_message_id'],
        'ai_reply_message_id': saved['ai_reply_message_id'],
        'sources': [_widget_source(source) for source in sources],
    }, None


def _widget_portal_is_current(visitor):
    project = Projects.objects.get_project_by_uuid(visitor.install.project_uuid, include_deleted=False)
    return project is not None and widget_policy_is_current(visitor, project, get_portal_settings(project))


def build_widget_reply_response(run, visitor, params, fetch_reply):
    if not _widget_portal_is_current(visitor):
        return widget_error(401, 'widget_session_expired')
    run.renew(force=True)
    if params['stream']:
        return StreamingHttpResponse(
            WidgetReplyStream(run, visitor, params, fetch_reply), content_type='text/event-stream',
            headers={'Cache-Control': 'no-store', 'X-Accel-Buffering': 'no'},
        )
    result, error = _save_reply(run, visitor, params, fetch_reply())
    if error:
        logger.warning(
            'Widget reply failed: install=%s project=%s reason=%s',
            visitor.install.widget_id, visitor.install.project_uuid, error,
        )
        return widget_error(503 if error == 'reply_not_saved' else 502, error)
    return Response(result)
