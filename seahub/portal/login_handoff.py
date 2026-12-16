import hmac
import re
import secrets
from urllib.parse import urlencode, urlsplit

from django.conf import settings
from django.core.cache import cache
from django.shortcuts import redirect
from django.utils.translation import gettext as _
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_GET

from seahub.auth import REDIRECT_FIELD_NAME, SESSION_KEY
from seahub.auth import login as auth_login
from seahub.auth.decorators import login_required
from seahub.base.accounts import AuthBackend, User
from seahub.portal.utils import get_request_project_and_portal_settings, resolve_portal_domain
from seahub.settings import LOGIN_REMEMBER_DAYS
from seahub.utils import normalize_cache_key, render_error

PORTAL_LOGIN_STATE_TTL = 15 * 60
PORTAL_LOGIN_TOKEN_TTL = 2 * 60
PORTAL_LOGIN_HANDOFF_CACHE_PREFIX = 'portal_login_handoff_'
PORTAL_LOGIN_CALLBACK_PATH = '/accounts/portal-login/callback/'
PORTAL_LOGIN_NONCE_COOKIE_PREFIX = 'portal_login_nonce_'
PORTAL_LOGIN_NONCE_COOKIE_PATH = '/accounts/'

PORTAL_SESSION_KEYS_TO_CLEAR = (
    'portal_external_username',
    'portal_external_project_uuid',
    'portal_preview_username',
    'portal_preview_project_uuid',
)


def _handoff_key(stage, value):
    return normalize_cache_key(value, prefix=f'{PORTAL_LOGIN_HANDOFF_CACHE_PREFIX}{stage}_')


def get_portal_login_next_path(value):
    if (
        isinstance(value, str)
        and value.startswith('/')
        and url_has_allowed_host_and_scheme(value, allowed_hosts=())
    ):
        return value
    return ''


def get_portal_service_url():
    service_url = (getattr(settings, 'SEAQA_WEB_SERVICE_URL', '') or '').strip().rstrip('/')
    if not service_url:
        return ''
    parsed = urlsplit(service_url)
    if (
        parsed.scheme not in ('http', 'https')
        or not parsed.netloc
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        return ''
    return service_url


def _split_host(host):
    try:
        parsed = urlsplit('//' + (host or '').strip())
        port = parsed.port
    except ValueError:
        return None
    hostname = (parsed.hostname or '').lower().rstrip('.')
    if (
        not hostname
        or parsed.username
        or parsed.password
        or parsed.path
        or parsed.query
        or parsed.fragment
    ):
        return None
    return (hostname if port is None else '%s:%d' % (hostname, port)), hostname


def _resolve_portal_target(request, hostname, project_uuid=None):
    if not hostname or not getattr(settings, 'ENABLE_PORTAL_DOMAIN', False):
        return None
    portal_domain = resolve_portal_domain(hostname)
    if not portal_domain:
        return None
    binding_project_uuid = str(portal_domain.binding.project_uuid)
    if project_uuid is not None and binding_project_uuid != str(project_uuid):
        return None
    project, portal_settings = get_request_project_and_portal_settings(request, binding_project_uuid)
    if not project or not portal_settings.get('enable_portal'):
        return None
    return binding_project_uuid


def create_portal_login_state(request, project_uuid, next_path=''):
    """Create a handoff state and return (main_site_login_url, state, nonce)."""
    service_url = get_portal_service_url()
    scheme = request.scheme
    if not service_url or scheme not in ('http', 'https'):
        return None
    parsed_host = _split_host(request.get_host())
    if not parsed_host:
        return None
    host_with_port, hostname = parsed_host
    resolved_project_uuid = _resolve_portal_target(request, hostname, project_uuid=project_uuid)
    if not resolved_project_uuid:
        return None

    state = secrets.token_urlsafe(24)
    nonce = secrets.token_urlsafe(24)
    cache.set(_handoff_key('state', state), {
        'portal_host': host_with_port,
        'scheme': scheme,
        'project_uuid': resolved_project_uuid,
        'nonce': nonce,
        'next_path': get_portal_login_next_path(next_path),
    }, PORTAL_LOGIN_STATE_TTL)

    login_path = getattr(settings, 'LOGIN_URL', '/accounts/login/')
    login_url = '%s%s?%s' % (
        service_url,
        login_path,
        urlencode({REDIRECT_FIELD_NAME: '/portal-login/%s/' % state}),
    )
    return login_url, state, nonce


def set_portal_login_nonce_cookie(response, request, state, nonce):
    response.set_cookie(
        PORTAL_LOGIN_NONCE_COOKIE_PREFIX + state,
        nonce,
        max_age=PORTAL_LOGIN_STATE_TTL,
        path=PORTAL_LOGIN_NONCE_COOKIE_PATH,
        secure=request.is_secure(),
        httponly=True,
        samesite='Lax',
    )


def _login_error(request):
    return render_error(request, _('Login link is invalid or expired.'))


@login_required
@require_GET
def portal_login_complete_view(request, state):
    state_key = _handoff_key('state', state)
    payload = cache.get(state_key)
    if not payload or not cache.delete(state_key):
        return _login_error(request)
    parsed_host = _split_host(payload.get('portal_host'))
    if not parsed_host or not _resolve_portal_target(
        request, parsed_host[1], project_uuid=payload['project_uuid']
    ):
        return _login_error(request)

    cache.set(_handoff_key('token', state), {
        **payload,
        'username': request.user.username,
        'remember_me': bool(request.session.get('remember_me', False)),
    }, PORTAL_LOGIN_TOKEN_TTL)

    callback_url = '%s://%s%s?%s' % (
        payload['scheme'],
        parsed_host[0],
        PORTAL_LOGIN_CALLBACK_PATH,
        urlencode({'token': state}),
    )
    response = redirect(callback_url)
    response['Cache-Control'] = 'no-store'
    response['Referrer-Policy'] = 'no-referrer'
    return response


@require_GET
def portal_login_callback_view(request):
    token = request.GET.get('token', '')
    if not re.fullmatch(r'[A-Za-z0-9_-]{32}', token):
        return _login_error(request)
    token_key = _handoff_key('token', token)
    payload = cache.get(token_key)
    if not payload:
        return _login_error(request)

    parsed_host = _split_host(request.get_host())
    if not parsed_host or parsed_host[0] != payload['portal_host']:
        return _login_error(request)
    hostname = parsed_host[1]

    cookie_name = PORTAL_LOGIN_NONCE_COOKIE_PREFIX + token
    nonce = request.COOKIES.get(cookie_name, '')
    if not nonce or not hmac.compare_digest(nonce.encode(), payload['nonce'].encode()):
        return _login_error(request)

    if not _resolve_portal_target(request, hostname, project_uuid=payload['project_uuid']):
        return _login_error(request)

    try:
        user = User.objects.get(email=payload['username'])
    except User.DoesNotExist:
        return _login_error(request)
    if not user.is_active or not cache.delete(token_key):
        return _login_error(request)

    for key in PORTAL_SESSION_KEYS_TO_CLEAR:
        request.session.pop(key, None)
    # auth_login already rotates or replaces anonymous and different-user sessions.
    if request.session.get(SESSION_KEY) == user.username:
        request.session.cycle_key()
    user.backend = AuthBackend.__module__ + '.AuthBackend'
    auth_login(request, user)
    if payload.get('remember_me'):
        request.session['remember_me'] = True
        request.session.set_expiry(LOGIN_REMEMBER_DAYS * 24 * 60 * 60)
    else:
        request.session.pop('remember_me', None)
        request.session.set_expiry(None)

    response = redirect(payload['next_path'] or '/')
    response.delete_cookie(cookie_name, path=PORTAL_LOGIN_NONCE_COOKIE_PATH)
    return response
