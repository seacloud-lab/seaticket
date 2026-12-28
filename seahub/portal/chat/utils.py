import uuid
import json
import logging
import os
import re
import time
from datetime import timezone as datetime_timezone
from urllib.parse import quote, unquote

import jwt
from django.conf import settings

from django.core.cache import cache
from django.db.models import Sum, Value
from django.db.models.functions import Coalesce
from django.http import StreamingHttpResponse
from django.urls import reverse
from django.utils import timezone
from rest_framework.response import Response

from seahub.project.constants import AIScenario
from seahub.project.constants import IMAGE_EXTS
from seahub.project.models import AIUsageStatistics
from seahub.project.utils import convert_cost_to_credit
from seahub.portal.models import PortalChatMessages, PortalChatAnalysis, ProjectExternalUser
from seahub.utils import normalize_cache_key, uuid_str_to_32_chars
from seahub.chats.utils import strip_content_details_from_attachments
from seahub.chats.constants import CHAT_IMAGE_MAX_COUNT

logger = logging.getLogger(__name__)

from .constants import (
    PORTAL_EXTERNAL_CHAT_USER_RATE_WINDOW,
    PORTAL_ANON_CHAT_DAILY_TTL,
    PORTAL_CHAT_LIMIT_DEFAULTS,
    PORTAL_CHAT_ADMIN_IMAGE_TOKEN_TYPE,
    PORTAL_CHAT_IMAGE_TOKEN_AUDIENCE,
    PORTAL_CHAT_IMAGE_TOKEN_TTL,
    PORTAL_CHAT_PROXY_IMAGE_ATTACHMENT_PREFIXES,
)


def get_portal_external_username(request, project_uuid):
    ext_username = request.session.get('portal_external_username')
    ext_project_uuid = request.session.get('portal_external_project_uuid')
    if not ext_username or ext_project_uuid != project_uuid:
        return ''
    exists = ProjectExternalUser.objects.filter(
        project_uuid=project_uuid, username=ext_username, activated=True
    ).exists()
    return ext_username if exists else ''


def _get_counter_cache_key(prefix, *parts):
    return normalize_cache_key(':'.join(str(part) for part in parts), prefix=prefix)


def _get_cached_counter(key):
    return cache.get(key, 0) or 0


def _increase_cached_counter(key, timeout):
    try:
        return cache.incr(key)
    except ValueError:
        cache.set(key, 1, timeout)
        return 1


def _get_external_user_rate_limit_key(project_uuid, username):
    return _get_counter_cache_key('portal_ext_chat_user_', project_uuid, username)


def check_external_chat_rate_limit(project_uuid, username, chat_settings=None):
    chat_settings = chat_settings or PORTAL_CHAT_LIMIT_DEFAULTS
    user_key = _get_external_user_rate_limit_key(project_uuid, username)
    if _get_cached_counter(user_key) >= chat_settings['external_chat_user_rate_limit']:
        return 'Too many requests, please try again later.'

    return None


def mark_external_chat_rate_limit(project_uuid, username):
    _increase_cached_counter(
        _get_external_user_rate_limit_key(project_uuid, username),
        PORTAL_EXTERNAL_CHAT_USER_RATE_WINDOW
    )


def get_portal_chat_utc_date():
    """Use the same UTC day for Portal limits and usage statistics."""
    return timezone.now().astimezone(datetime_timezone.utc).date()


def get_project_portal_chat_credit_used(project_uuid):
    today = get_portal_chat_utc_date()
    total_cost = AIUsageStatistics.objects.filter(
        date=today,
        project_uuid=uuid_str_to_32_chars(project_uuid),
        scenario=AIScenario.PORTAL_CHAT.value,
    ).aggregate(
        total_cost=Coalesce(Sum('cost'), Value(0.0))
    )['total_cost']

    return convert_cost_to_credit(total_cost or 0)


def _get_anon_session_rate_limit_key(visitor_uuid, date_str):
    return _get_counter_cache_key('portal_anon_chat_session_daily_utc_', visitor_uuid, date_str)


def _get_anon_ip_rate_limit_key(ip, date_str):
    return _get_counter_cache_key('portal_anon_chat_ip_daily_utc_', ip, date_str)


def check_anonymous_chat_rate_limit(visitor_uuid, ip, chat_settings=None):
    chat_settings = chat_settings or PORTAL_CHAT_LIMIT_DEFAULTS
    today_str = get_portal_chat_utc_date().strftime('%Y%m%d')

    session_key = _get_anon_session_rate_limit_key(visitor_uuid, today_str)
    if _get_cached_counter(session_key) >= chat_settings['anonymous_chat_session_daily_limit']:
        return 'Anonymous chat daily limit exceeded. Please try again tomorrow or log in.'

    ip_key = _get_anon_ip_rate_limit_key(ip, today_str)
    if _get_cached_counter(ip_key) >= chat_settings['anonymous_chat_ip_daily_limit']:
        return 'Too many requests from this IP. Please try again tomorrow.'

    return None


def mark_anonymous_chat_rate_limit(visitor_uuid, ip):
    today_str = get_portal_chat_utc_date().strftime('%Y%m%d')

    _increase_cached_counter(
        _get_anon_session_rate_limit_key(visitor_uuid, today_str),
        PORTAL_ANON_CHAT_DAILY_TTL
    )
    _increase_cached_counter(
        _get_anon_ip_rate_limit_key(ip, today_str),
        PORTAL_ANON_CHAT_DAILY_TTL
    )


def get_portal_chat_settings(project):
    settings = project.settings or '{}'
    if isinstance(settings, str):
        try:
            settings = json.loads(settings)
        except:
            settings = {}
    portal_settings = settings.get('portal', {})
    chat_allowed_sources = portal_settings.get('chat_allowed_sources')
    if not isinstance(chat_allowed_sources, dict):
        chat_allowed_sources = {}
    chat_limits = {}
    for key, default in PORTAL_CHAT_LIMIT_DEFAULTS.items():
        value = portal_settings.get(key, default)
        try:
            value = int(value)
        except (TypeError, ValueError):
            value = default
        chat_limits[key] = value if value >= 0 else default
    chat_prompt = portal_settings.get('chat_prompt', '')
    if not isinstance(chat_prompt, str):
        chat_prompt = ''
    return {
        'chat_allowed_sources': {
            'connection_ids': chat_allowed_sources.get('connection_ids') or [],
            'extra_sources': chat_allowed_sources.get('extra_sources') or [],
        },
        'chat_prompt': chat_prompt,
        **chat_limits,
    }


def gen_portal_message_id(session_uuid, max_try=5):
    trying = 0
    new_message_id = ''
    while not new_message_id and trying < max_try:
        try_message_id = uuid.uuid4().hex[:4]
        if not PortalChatMessages.objects.filter(session_uuid=session_uuid, message_id=try_message_id).exists():
            new_message_id = try_message_id
        trying += 1

    if trying == max_try:
        raise Exception('Failure to generate message_id')

    return new_message_id


def gen_portal_chat_task_id(session_uuid):
    return f"portal_chat_{session_uuid.replace('-', '')}"


def _get_portal_chat_image_jwt_secret():
    return getattr(settings, 'JWT_PRIVATE_KEY', '')


def _split_url_suffix(file_path):
    suffix_index = len(file_path)
    for sep in ('?', '#'):
        index = file_path.find(sep)
        if index != -1:
            suffix_index = min(suffix_index, index)
    return file_path[:suffix_index], file_path[suffix_index:]


def normalize_portal_chat_image_file_path(file_path):
    if not isinstance(file_path, str) or not file_path:
        return ''
    file_path, _ = _split_url_suffix(file_path)
    file_path = unquote(file_path).lstrip('/')
    if not file_path.startswith(PORTAL_CHAT_PROXY_IMAGE_ATTACHMENT_PREFIXES):
        return ''
    if any(part == '..' for part in file_path.split('/')):
        return ''
    return file_path


def is_portal_chat_proxy_image_file_path(file_path):
    if not isinstance(file_path, str) or not file_path:
        return False
    ext = os.path.splitext(file_path)[1].lstrip('.').lower()
    return ext in IMAGE_EXTS


def encode_portal_chat_image_token(project_uuid, file_path, session_uuid, message_id, username):
    now = int(time.time())
    payload = {
        'aud': PORTAL_CHAT_IMAGE_TOKEN_AUDIENCE,
        'project_uuid': str(project_uuid),
        'file_path': file_path,
        'session_uuid': session_uuid,
        'message_id': message_id,
        'username': username,
        'iat': now,
        'exp': now + PORTAL_CHAT_IMAGE_TOKEN_TTL,
    }
    return jwt.encode(payload, _get_portal_chat_image_jwt_secret(), algorithm='HS256')


def encode_portal_chat_admin_image_token(project_uuid, file_path, session_uuid, message_id, admin_username, session_username):
    now = int(time.time())
    payload = {
        'aud': PORTAL_CHAT_IMAGE_TOKEN_AUDIENCE,
        'token_type': PORTAL_CHAT_ADMIN_IMAGE_TOKEN_TYPE,
        'project_uuid': str(project_uuid),
        'file_path': file_path,
        'session_uuid': session_uuid,
        'message_id': message_id,
        'username': admin_username,
        'session_username': session_username,
        'iat': now,
        'exp': now + PORTAL_CHAT_IMAGE_TOKEN_TTL,
    }
    return jwt.encode(payload, _get_portal_chat_image_jwt_secret(), algorithm='HS256')


def decode_portal_chat_image_token(token):
    return jwt.decode(
        token,
        _get_portal_chat_image_jwt_secret(),
        algorithms=['HS256'],
        audience=PORTAL_CHAT_IMAGE_TOKEN_AUDIENCE,
    )


def build_portal_chat_image_url(project_uuid, file_path, session_uuid, message_id, username):
    token = encode_portal_chat_image_token(project_uuid, file_path, session_uuid, message_id, username)
    path = reverse('api-v1-portal-chat-image', kwargs={'project_uuid': project_uuid})
    return f'{path}?token={quote(token, safe="")}'


def build_portal_chat_admin_image_url(project_uuid, file_path, session_uuid, message_id, admin_username, session_username):
    token = encode_portal_chat_admin_image_token(
        project_uuid, file_path, session_uuid, message_id,
        admin_username, session_username,
    )
    return f'/file/portal-chat-image/{project_uuid}/?token={quote(token, safe="")}'


def rewrite_portal_chat_image_urls(project_uuid, value, session_uuid, message_id, username):
    if not isinstance(value, str) or not value:
        return value
    if not session_uuid or not message_id or not username:
        return value

    project_uuid = str(project_uuid)
    pattern = re.compile(
        r'/file/project/%s/'
        r'(?P<file_path>(?:attachments|portal/portal-issues)/[^\s\)\\\]"\']+)' % re.escape(project_uuid)
    )

    def replace(match):
        file_path = normalize_portal_chat_image_file_path(match.group('file_path'))
        if not file_path or not is_portal_chat_proxy_image_file_path(file_path):
            return match.group(0)
        return build_portal_chat_image_url(project_uuid, file_path, session_uuid, message_id, username)

    return pattern.sub(replace, value)


def rewrite_portal_chat_admin_image_urls(project_uuid, value, session_uuid, message_id, admin_username, session_username):
    if not isinstance(value, str) or not value:
        return value
    if not session_uuid or not message_id or not admin_username or not session_username:
        return value

    project_uuid = str(project_uuid)
    pattern = re.compile(
        r'/file/project/%s/'
        r'(?P<file_path>attachments/[^\s\)\\\]"\']+)' % re.escape(project_uuid)
    )

    def replace(match):
        file_path = normalize_portal_chat_image_file_path(match.group('file_path'))
        if not file_path or not is_portal_chat_proxy_image_file_path(file_path):
            return match.group(0)
        return build_portal_chat_admin_image_url(
            project_uuid, file_path, session_uuid, message_id,
            admin_username, session_username,
        )

    return pattern.sub(replace, value)


def serialize_portal_chat_message(message, project_uuid, username):
    data = message.to_dict()
    if data['role'] == 'assistant':
        data['content'] = rewrite_portal_chat_image_urls(
            project_uuid, data['content'], message.session_uuid, message.message_id, username,
        )
    return data


def build_portal_message_result(ai_result, project_uuid, session_uuid, message_id, query, username,
                                attachments=None, user_evaluation=None, raise_on_save_error=False):
    if 'ai_reply' not in ai_result:
        ai_result['ai_reply'] = ai_result.get('answer', '')

    ai_result.pop('answer', None)
    stripped_attachments = strip_content_details_from_attachments(attachments or [])
    ai_result.update({
        'session_uuid': session_uuid,
        'attachments': stripped_attachments,
    })

    sources = ai_result.get('sources') or []
    if not isinstance(sources, list):
        sources = []

    try:
        user_message = PortalChatMessages.objects.create_message(
            session_uuid, message_id, 'user', query, attachments=stripped_attachments,
        )
        ai_reply_message = PortalChatMessages.objects.create_message(
            session_uuid, message_id, 'assistant', ai_result['ai_reply'],
            sources=json.dumps(sources, default=str),
        )
        if user_evaluation and message_id:
            PortalChatAnalysis.objects.upsert(
                session_uuid,
                message_id,
                evaluation=user_evaluation,
                evaluated_at=timezone.now(),
            )
        ai_result.update({
            'user_message_id': user_message.id,
            'ai_reply_message_id': ai_reply_message.id
        })
        ai_result.pop('thought_process', None)
    except Exception as e:
        if raise_on_save_error:
            raise
        logger.warning(f'Failure to record portal messages to db: {e}')

    ai_result['ai_reply'] = rewrite_portal_chat_image_urls(
        project_uuid, ai_result['ai_reply'], session_uuid, message_id, username
    )
    return ai_result


def build_portal_chat_error_response(stream, ai_result, project_uuid, session_uuid, message_id, query, username, attachments=None, user_evaluation=None):
    result = build_portal_message_result(
        ai_result, project_uuid, session_uuid, message_id, query, username, attachments,
        user_evaluation=user_evaluation,
    )
    if not stream:
        return Response(result)

    def event_stream():
        yield f'data: {json.dumps({"results": result})}\n\n'
        yield 'data: [DONE]\n\n'

    return StreamingHttpResponse(
        event_stream(),
        content_type='text/event-stream',
        headers={
            'Cache-Control': 'no-cache',
            'X-Accel-Buffering': 'no',
        },
    )


def iter_portal_chat_stream_data(ai_response, *, chunk_size=None, max_line_bytes=None):
    lines = ai_response.iter_lines() if chunk_size is None else ai_response.iter_lines(chunk_size=chunk_size)
    for line in lines:
        if max_line_bytes is not None and len(line) > max_line_bytes:
            raise ValueError('Portal chat event exceeds limit.')
        content = line.decode('utf-8')
        yield content[5:].lstrip() if content.startswith('data:') else content


def process_portal_stream_ai_reply(chat_task_id_info, ai_response, project_uuid, session_uuid, message_id, query, username, attachments=None):
    has_recorded_result = False
    error_msg = None
    try:
        for content in iter_portal_chat_stream_data(ai_response):
            if not content:
                continue
            # use if - else instead of json.loads() to avoid performance issues
            if content.startswith('{"results": ') and content.endswith('}'):
                results = json.loads(content)['results']
                item = f'data: {json.dumps({"results": build_portal_message_result(results, project_uuid, session_uuid, message_id, query, username, attachments)})}\n\n'
                has_recorded_result = True
            elif content.startswith('[ERROR: ') and content.endswith(']'):
                error_msg = content[1:-1]
                item = f'data: {json.dumps({"results": build_portal_message_result({"ai_reply": error_msg, "sources": []}, project_uuid, session_uuid, message_id, query, username, attachments)})}\n\n'
                has_recorded_result = True
            else:
                line = rewrite_portal_chat_image_urls(project_uuid, f'data: {content}', session_uuid, message_id, username)
                item = line if line.endswith('\n\n') else line + '\n\n'
            try:
                yield item
            except:  # continues to receive data even client interrupts the stream
                continue
            if error_msg:
                raise ConnectionError(error_msg)
    except Exception as e:
        logger.exception(f'Portal streaming response is interrupted: {e}')
        if not has_recorded_result:
            item = f'data: {json.dumps({"results": build_portal_message_result({"ai_reply": "There is an issue with the AI server or web server (LLM or internal server error), please try again later", "sources": []}, project_uuid, session_uuid, message_id, query, username, attachments)})}\n\n'
            try:
                yield item
            except:
                pass
        try:
            yield 'data: [DONE]\n\n'
        except:
            pass
    cache.delete(chat_task_id_info)


def extract_portal_chat_image_urls(project_uuid, attachments):
    if not isinstance(attachments, list):
        return []
    portal_prefix = f'/upload-file/portal/{project_uuid}/'
    urls = []
    for a in attachments:
        if isinstance(a, dict) and a.get('type') == 'image':
            path = a.get('path')
            if isinstance(path, str) and path.startswith(portal_prefix):
                urls.append(path)
    return urls[:CHAT_IMAGE_MAX_COUNT]
