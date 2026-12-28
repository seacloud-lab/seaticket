import hashlib
import json
import logging
import re
import secrets
import time
from dataclasses import dataclass
from functools import wraps
from ipaddress import ip_address
from uuid import uuid4

from django.core.cache import cache
from django.http import JsonResponse
from rest_framework.authentication import BaseAuthentication, get_authorization_header
from rest_framework.exceptions import AuthenticationFailed, PermissionDenied

from seahub.auth.models import AnonymousUser
from seahub.portal.chat.utils import get_portal_chat_settings
from seahub.portal.chat.widget_config import get_install, widget_host_matches, widget_policy_allows
from seahub.portal.permissions import PortalChatPermission
from seahub.portal.utils import get_request_project_and_portal_settings, portal_endpoint
from seahub.utils.ip import get_remote_ip


logger = logging.getLogger(__name__)
IDLE_TIMEOUT = 30 * 60
ABSOLUTE_TIMEOUT = 8 * 60 * 60
RATE_LIMITS = {'bootstrap': (10, 60, 120), 'create': (12, 100, 200), 'send': (20, 120, 240)}


@dataclass(frozen=True)
class WidgetVisitor:
    uuid: str
    install: object
    policy: str


def widget_ip(request):
    try:
        return str(ip_address(get_remote_ip(request).strip()))
    except (AttributeError, TypeError, ValueError):
        return '-'


def _increment_widget_counter(key):
    for _ in range(2):
        if cache.add(key, 1, 120):
            return 1
        try:
            return cache.incr(key)
        except ValueError:
            # The key may expire or be evicted between add and incr.
            continue
    return None


def widget_rate_limit_response(action, request, install):
    slot = int(time.time()) // 60
    for dimension, value, limit in zip(
        ('ip', 'install', 'project'),
        (widget_ip(request), install.widget_id, install.project_uuid),
        RATE_LIMITS[action],
    ):
        key = f'portal:widget:rate:{action}:{slot}:{dimension}:{value}'
        count = _increment_widget_counter(key)
        if count is None:
            logger.warning(
                'Widget rate counter unavailable: install=%s project=%s action=%s scope=%s',
                install.widget_id, install.project_uuid, action, dimension,
            )
            return JsonResponse({'error_code': 'rate_limit_unavailable'}, status=503)
        if count > limit:
            logger.info(
                'Widget rate limited: install=%s project=%s action=%s scope=%s count=%d limit=%d',
                install.widget_id, install.project_uuid, action, dimension, count, limit,
            )
            return JsonResponse({'error_code': 'rate_limited'}, status=429)
    return None


def _policy_digest(install, project):
    sources = get_portal_chat_settings(project)['chat_allowed_sources']
    value = ('portal-chat', install.project_uuid, install.allowed_origin, sources)
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def widget_policy_is_current(visitor, project, portal):
    install = get_install(project.uuid, portal, visitor.install.widget_id)
    return (
        install is not None
        and str(project.uuid) == install.project_uuid
        and widget_policy_allows(portal)
        and _policy_digest(install, project) == visitor.policy
    )


def _token_key(token):
    return 'portal:widget:token:' + hashlib.sha256(token.encode()).hexdigest()


def issue_widget_token(install, project):
    token = secrets.token_urlsafe(32)
    cache.set(_token_key(token), {
        'install': install.widget_id,
        'project': install.project_uuid,
        'policy': _policy_digest(install, project),
        'visitor': uuid4().hex,
        'expires_at': int(time.time()) + ABSOLUTE_TIMEOUT,
    }, IDLE_TIMEOUT)
    return token


def _widget_header(request):
    parts = get_authorization_header(request).split()
    return parts if parts and parts[0].lower() == b'widget' else []


class WidgetAuthentication(BaseAuthentication):
    def authenticate(self, request):
        parts = _widget_header(request)
        if not parts:
            return None
        if len(parts) != 2 or not re.fullmatch(rb'[A-Za-z0-9_-]{43}', parts[1]):
            raise AuthenticationFailed('Widget session expired.')
        view = request.parser_context['view']
        if request.method != view.widget_method:
            raise PermissionDenied('This operation is not available to Widget visitors.')
        key = _token_key(parts[1].decode('ascii'))
        data = cache.get(key)
        project_uuid = view.kwargs.get('project_uuid')
        if not data or data['project'] != project_uuid:
            raise AuthenticationFailed('Widget session expired.')
        request.widget_install_id = data['install']
        remaining = data['expires_at'] - int(time.time())
        if remaining <= 0:
            raise AuthenticationFailed('Widget session expired.')
        project, portal = get_request_project_and_portal_settings(request, project_uuid)
        install = get_install(project_uuid, portal, data['install']) if project else None
        if not install:
            raise AuthenticationFailed('Widget session expired.')
        if not widget_host_matches(request, install):
            raise PermissionDenied('Widget is not available here.')
        visitor = WidgetVisitor(data['visitor'], install, data['policy'])
        if not widget_policy_is_current(visitor, project, portal):
            raise AuthenticationFailed('Widget session expired.')
        if not cache.touch(key, min(remaining, IDLE_TIMEOUT)):
            raise AuthenticationFailed('Widget session expired.')
        return AnonymousUser(), visitor


class WidgetChatPermission(PortalChatPermission):
    def has_permission(self, request, view):
        return isinstance(request.auth, WidgetVisitor) or super().has_permission(request, view)


class WidgetChatAuthenticationMixin:
    def get_authenticate_header(self, request):
        if _widget_header(request):
            return 'Widget'
        return super().get_authenticate_header(request)

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        if _widget_header(request):
            response['Cache-Control'] = 'no-store'
            if response.status_code == 401 and hasattr(response, 'data') and isinstance(response.data, dict):
                response.data['error_code'] = 'widget_session_expired'
            if response.status_code in (401, 403):
                logger.info(
                    'Widget access rejected: install=%s project=%s view=%s status=%d',
                    getattr(request, 'widget_install_id', '-'), self.kwargs.get('project_uuid'),
                    type(self).__name__, response.status_code,
                )
        return response


def widget_chat_endpoint(func):
    ordinary_portal = portal_endpoint(func)

    @wraps(func)
    def wrapped(view, request, *args, **kwargs):
        if not isinstance(request.auth, WidgetVisitor):
            return ordinary_portal(view, request, *args, **kwargs)
        request.identity = {
            'username': request.auth.uuid,
            'visitor_uuid': request.auth.uuid,
            'is_anonymous': True,
            'is_external_user': False,
        }
        return func(view, request, *args, **kwargs)

    return wrapped
