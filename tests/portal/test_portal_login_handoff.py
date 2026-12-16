from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest
from django.contrib.auth.models import AnonymousUser
from django.contrib.sessions.middleware import SessionMiddleware
from django.core.cache import cache
from django.test import Client, RequestFactory, override_settings

from seahub.auth import BACKEND_SESSION_KEY, SESSION_KEY
from seahub.auth.models import EmailUser
from seahub.base.accounts import AuthBackend, User
from seahub.organizations.models import OrgUser
from seahub.portal.apis import PortalExternalLoginSendCodeView
from seahub.portal.login_handoff import (
    PORTAL_LOGIN_NONCE_COOKIE_PREFIX,
    _handoff_key,
    create_portal_login_state,
    get_portal_login_next_path,
    get_portal_service_url,
    portal_login_callback_view,
    portal_login_complete_view,
)
from seahub.portal.models import PortalCustomDomain
from seahub.portal.views import portal_accounts_login_view
from seahub.settings import LOGIN_REMEMBER_DAYS

PORTAL_HOST = 'support.local.test'
SERVICE_URL = 'https://main.example.test'
MEMBER_EMAIL = 'member@example.com'
ISSUE_PATH = '/my-issues/42/?source=mail&filter=new+reply'


@pytest.fixture(autouse=True)
def isolated_cache(settings):
    settings.CACHES = {
        'default': {
            'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
            'LOCATION': __name__,
        },
    }
    yield
    cache.clear()


@pytest.fixture
def portal_domain(real_project):
    return PortalCustomDomain.objects.create(
        domain=PORTAL_HOST,
        project_uuid=str(real_project.uuid),
        verified=True,
    )


@pytest.fixture
def member_user(db):
    return EmailUser.objects.add_emailuser(MEMBER_EMAIL, 'secret', False, True)


def build_request(path, host=PORTAL_HOST, user=None, secure=True):
    request = RequestFactory().get(path, HTTP_HOST=host, secure=secure)
    SessionMiddleware(lambda _request: None).process_request(request)
    request.session.save()
    request.user = user if user is not None else AnonymousUser()
    request.is_mobile = False
    request.is_tablet = False
    return request


def set_portal_domain(request, project_uuid):
    request.portal_domain = SimpleNamespace(
        binding=SimpleNamespace(project_uuid=str(project_uuid))
    )


@pytest.fixture
def portal_state(portal_domain, real_project, settings):
    settings.SEAQA_WEB_SERVICE_URL = SERVICE_URL
    request = build_request('/accounts/login/')
    _, state, nonce = create_portal_login_state(request, real_project.uuid)
    return state, nonce


def seed_token(real_project, **overrides):
    token = uuid4().hex
    payload = {
        'username': MEMBER_EMAIL,
        'portal_host': PORTAL_HOST,
        'scheme': 'https',
        'project_uuid': str(real_project.uuid),
        'nonce': 'nonce-1',
        'next_path': '',
        'remember_me': False,
    }
    payload.update(overrides)
    cache.set(_handoff_key('token', token), payload, 120)
    return token


def call_callback(token, nonce='nonce-1', host=PORTAL_HOST):
    request = build_request(
        f'/accounts/portal-login/callback/?token={token}', host=host, secure=True
    )
    if nonce is not None:
        request.COOKIES[PORTAL_LOGIN_NONCE_COOKIE_PREFIX + token] = nonce
    return request, portal_login_callback_view(request)


@pytest.mark.parametrize('service_url, expected', [
    ('', ''),
    ('cloud.example.com', ''),
    ('ftp://cloud.example.com', ''),
    ('https://user:pass@cloud.example.com', ''),
    ('https://cloud.example.com?foo=1', ''),
    ('https://cloud.example.com#frag', ''),
    ('https://cloud.example.com', 'https://cloud.example.com'),
    ('https://cloud.example.com/', 'https://cloud.example.com'),
])
def test_get_portal_service_url(settings, service_url, expected):
    settings.SEAQA_WEB_SERVICE_URL = service_url

    assert get_portal_service_url() == expected


@pytest.mark.parametrize('next_path', [
    None,
    'my-issues/42/',
    'https://other.example.test/my-issues/42/',
    '//other.example.test/my-issues/42/',
])
def test_portal_login_rejects_non_local_next(next_path):
    assert get_portal_login_next_path(next_path) == ''


@pytest.mark.django_db
def test_send_code_team_member_falls_back_without_service_url(
        factory, real_project, portal_domain, settings):
    settings.SEAQA_WEB_SERVICE_URL = ''
    request = factory.post(
        f'/api/v1/portal/{real_project.uuid}/external-login/send-code/',
        data={'email': MEMBER_EMAIL},
        format='json',
        HTTP_HOST=PORTAL_HOST,
        secure=True,
    )
    set_portal_domain(request, real_project.uuid)

    with patch('seahub.portal.apis.is_user_in_the_same_team', return_value=True):
        response = PortalExternalLoginSendCodeView.as_view()(
            request, project_uuid=str(real_project.uuid)
        )

    assert response.status_code == 200
    assert response.data['redirect_url'] == '/accounts/login/?next=/'
    assert not response.cookies


@pytest.mark.django_db
@pytest.mark.parametrize('next_path', [None, ISSUE_PATH])
def test_send_code_team_member_without_portal_domain_keeps_relative_login(
        factory, real_project, settings, next_path):
    settings.SEAQA_WEB_SERVICE_URL = SERVICE_URL
    request = factory.post(
        f'/api/v1/portal/{real_project.uuid}/external-login/send-code/',
        data={'email': MEMBER_EMAIL, 'next': next_path},
        format='json',
    )

    with patch('seahub.portal.apis.is_user_in_the_same_team', return_value=True):
        response = PortalExternalLoginSendCodeView.as_view()(
            request, project_uuid=str(real_project.uuid)
        )

    assert response.status_code == 200
    location = urlsplit(response.data['redirect_url'])
    assert not location.netloc
    assert location.path == '/accounts/login/'
    assert parse_qs(location.query)['next'] == [next_path or f'/portal/{real_project.uuid}/']


@pytest.mark.django_db
def test_portal_accounts_login_redirects_to_main_login(
        real_project, portal_domain, settings):
    settings.SEAQA_WEB_SERVICE_URL = SERVICE_URL
    request = build_request('/accounts/login/?next=%2Fmy-issues%2F42%2F%3Fsource%3Dmail')
    set_portal_domain(request, real_project.uuid)

    response = portal_accounts_login_view(request)

    assert response.status_code == 302
    location = urlsplit(response['Location'])
    assert location.scheme == 'https'
    assert location.netloc == 'main.example.test'
    assert location.path == '/accounts/login/'
    next_path = parse_qs(location.query)['next'][0]
    assert next_path.startswith('/portal-login/')
    state = next_path.strip('/').split('/')[-1]
    payload = cache.get(_handoff_key('state', state))
    assert payload['next_path'] == '/my-issues/42/?source=mail'
    nonce_cookie = response.cookies[PORTAL_LOGIN_NONCE_COOKIE_PREFIX + state]
    assert nonce_cookie.value == payload['nonce']
    assert nonce_cookie['path'] == '/accounts/'


@pytest.mark.django_db
def test_create_portal_login_state_rejects_invalid_scheme(
        real_project, portal_domain, settings):
    settings.SEAQA_WEB_SERVICE_URL = SERVICE_URL
    request = build_request('/accounts/login/')
    request.META['wsgi.url_scheme'] = 'ftp'
    set_portal_domain(request, real_project.uuid)

    assert create_portal_login_state(request, real_project.uuid) is None


@pytest.mark.django_db
def test_main_complete_requires_login_and_keeps_state(portal_state):
    state, _ = portal_state
    request = build_request(f'/portal-login/{state}/', host='main.example.test')

    response = portal_login_complete_view(request, state=state)

    assert response.status_code == 302
    assert response['Location'].startswith('/accounts/login/')
    assert f'/portal-login/{state}/' in response['Location']
    assert cache.get(_handoff_key('state', state)) is not None


@pytest.mark.django_db
def test_main_complete_issues_one_time_token_for_portal_callback(
        real_project, member_user, portal_state):
    state, nonce = portal_state
    user = User.objects.get(email=MEMBER_EMAIL)
    request = build_request(f'/portal-login/{state}/', host='main.example.test', user=user)
    request.session['remember_me'] = True

    response = portal_login_complete_view(request, state=state)

    assert response.status_code == 302
    assert response['Cache-Control'] == 'no-store'
    assert response['Referrer-Policy'] == 'no-referrer'
    location = urlsplit(response['Location'])
    assert location.scheme == 'https'
    assert location.netloc == PORTAL_HOST
    assert location.path == '/accounts/portal-login/callback/'
    token = parse_qs(location.query)['token'][0]
    assert token == state
    assert cache.get(_handoff_key('state', state)) is None
    payload = cache.get(_handoff_key('token', token))
    assert payload['username'] == MEMBER_EMAIL
    assert payload['portal_host'] == PORTAL_HOST
    assert payload['project_uuid'] == str(real_project.uuid)
    assert payload['nonce'] == nonce
    assert payload['remember_me'] is True

    replay = portal_login_complete_view(
        build_request(f'/portal-login/{state}/', host='main.example.test', user=user),
        state=state,
    )
    assert 'Location' not in replay
    assert cache.get(_handoff_key('token', token)) == payload


@pytest.mark.django_db
def test_portal_callback_logs_user_in_and_redirects_to_portal_home(
        real_project, portal_domain, member_user):
    token = seed_token(real_project)
    request, response = call_callback(token)

    assert response.status_code == 302
    assert response['Location'] == '/'
    assert request.session[SESSION_KEY] == MEMBER_EMAIL
    assert request.session[BACKEND_SESSION_KEY] == (
        AuthBackend.__module__ + '.AuthBackend'
    )
    assert cache.get(_handoff_key('token', token)) is None
    assert response.cookies[PORTAL_LOGIN_NONCE_COOKIE_PREFIX + token]['max-age'] == 0


@pytest.mark.django_db
def test_portal_callback_replay_is_rejected(
        real_project, portal_domain, member_user):
    token = seed_token(real_project)
    call_callback(token)

    request, response = call_callback(token)

    assert 'Location' not in response
    assert SESSION_KEY not in request.session


@pytest.mark.django_db
@pytest.mark.parametrize('overrides, nonce, host', [
    ({'portal_host': 'other.local.test'}, 'nonce-1', PORTAL_HOST),
    ({'project_uuid': str(uuid4())}, 'nonce-1', PORTAL_HOST),
    ({}, None, PORTAL_HOST),
    ({}, 'wrong-nonce', PORTAL_HOST),
    ({}, 'nonce-1', 'other.local.test'),
])
def test_portal_callback_rejects_invalid_handoff(
        real_project, portal_domain, member_user, overrides, nonce, host):
    token = seed_token(real_project, **overrides)

    request, response = call_callback(token, nonce=nonce, host=host)

    assert 'Location' not in response
    assert SESSION_KEY not in request.session
    assert not response.cookies


@pytest.mark.django_db
def test_portal_callback_rejects_missing_inactive_user_and_disabled_portal(
        real_project, portal_domain):
    token = seed_token(real_project, username='missing@example.com')
    request, response = call_callback(token)
    assert 'Location' not in response
    assert SESSION_KEY not in request.session

    EmailUser.objects.add_emailuser('inactive@example.com', 'secret', False, False)
    token = seed_token(real_project, username='inactive@example.com')
    request, response = call_callback(token)
    assert 'Location' not in response
    assert SESSION_KEY not in request.session

    EmailUser.objects.add_emailuser(MEMBER_EMAIL, 'secret', False, True)
    real_project.settings = '{"portal": {"enable_portal": false}}'
    real_project.save(update_fields=['settings'])
    token = seed_token(real_project)
    request, response = call_callback(token)
    assert 'Location' not in response
    assert SESSION_KEY not in request.session


@pytest.mark.django_db
def test_portal_callback_clears_stale_identity_and_rotates_session_key(
        real_project, portal_domain, member_user):
    token = seed_token(real_project)
    request = build_request(
        f'/accounts/portal-login/callback/?token={token}', host=PORTAL_HOST, secure=True
    )
    request.COOKIES[PORTAL_LOGIN_NONCE_COOKIE_PREFIX + token] = 'nonce-1'
    request.session[SESSION_KEY] = MEMBER_EMAIL
    request.session['portal_external_username'] = 'external-user'
    request.session['portal_external_project_uuid'] = str(real_project.uuid)
    request.session['portal_preview_username'] = MEMBER_EMAIL
    request.session['portal_preview_project_uuid'] = str(real_project.uuid)
    request.session.save()
    old_session_key = request.session.session_key

    response = portal_login_callback_view(request)

    assert response.status_code == 302
    assert request.session.session_key != old_session_key
    assert request.session[SESSION_KEY] == MEMBER_EMAIL
    for key in (
        'portal_external_username',
        'portal_external_project_uuid',
        'portal_preview_username',
        'portal_preview_project_uuid',
    ):
        assert key not in request.session


@pytest.mark.django_db
@pytest.mark.parametrize('remember_me', [True, False])
def test_portal_callback_applies_remember_me_expiry(
        real_project, portal_domain, member_user, remember_me):
    token = seed_token(real_project, remember_me=remember_me)
    request, response = call_callback(token)

    assert response.status_code == 302
    if remember_me:
        assert request.session['remember_me'] is True
        assert request.session['_session_expiry'] == LOGIN_REMEMBER_DAYS * 24 * 60 * 60
    else:
        assert 'remember_me' not in request.session
        assert request.session.get('_session_expiry') is None


@pytest.mark.django_db
def test_portal_callback_clears_only_its_own_nonce(real_project, portal_domain, member_user):
    first = seed_token(real_project)
    second = seed_token(real_project, nonce='nonce-2')
    first_cookie = PORTAL_LOGIN_NONCE_COOKIE_PREFIX + first
    second_cookie = PORTAL_LOGIN_NONCE_COOKIE_PREFIX + second
    request = build_request(f'/accounts/portal-login/callback/?token={first}')
    request.COOKIES.update({first_cookie: 'nonce-1', second_cookie: 'nonce-2'})

    response = portal_login_callback_view(request)

    assert response.status_code == 302
    assert set(response.cookies) == {first_cookie}
    assert response.cookies[first_cookie]['max-age'] == 0
    assert call_callback(second, nonce='nonce-2')[1].status_code == 302


@pytest.mark.django_db
def test_team_login_returns_to_issue_with_query_string(real_project, portal_domain, settings):
    settings.SEAQA_WEB_SERVICE_URL = SERVICE_URL
    settings.SEATICKET_SERVER_HOSTNAME = 'main.example.test'
    email = real_project.creator
    EmailUser.objects.add_emailuser(email, 'secret', False, True)
    OrgUser.objects.create_org_user(real_project.workspace.org_id, email)

    portal_middleware = list(settings.MIDDLEWARE)
    portal_middleware.insert(0, 'seahub.portal.host_middleware.PortalHostValidationMiddleware')
    portal_middleware.insert(
        portal_middleware.index('django.middleware.csrf.CsrfViewMiddleware'),
        'seahub.portal.middleware.PortalDomainMiddleware',
    )
    portal_mode = {
        'ROOT_URLCONF': 'seahub.portal_site_urls',
        'MIDDLEWARE': portal_middleware,
        'IS_PORTAL_MODE': True,
    }
    portal_client = Client(HTTP_HOST=PORTAL_HOST)
    main_client = Client(HTTP_HOST='main.example.test')

    with override_settings(**portal_mode):
        issue = portal_client.get(ISSUE_PATH, secure=True)
        assert issue.status_code == 302
        login = portal_client.get(issue.url, secure=True)
        assert login.context['next_url'] == ISSUE_PATH
        send_code = portal_client.post(
            f'/api/v1/portal/{real_project.uuid}/external-login/send-code/',
            {'email': email, 'next': login.context['next_url']},
            content_type='application/json',
            secure=True,
        )
        assert send_code.status_code == 200
        assert send_code.json()['login_type'] == 'team'

    main_url = urlsplit(send_code.json()['redirect_url'])
    assert f'{main_url.scheme}://{main_url.netloc}' == SERVICE_URL
    with override_settings(ROOT_URLCONF='seahub.urls', IS_PORTAL_MODE=False):
        login = main_client.get(main_url.geturl(), secure=True)
        assert login.status_code == 200
        signed_in = main_client.post(
            main_url.path, {'login': email, 'password': 'secret', 'next': login.context['next']},
            secure=True,
        )
        assert signed_in.status_code == 302
        callback_redirect = main_client.get(signed_in.url, secure=True)
        assert callback_redirect.status_code == 302
        assert urlsplit(callback_redirect.url).netloc == PORTAL_HOST

    with override_settings(**portal_mode):
        callback = portal_client.get(callback_redirect.url, secure=True)
        assert callback.status_code == 302
        assert callback.url == ISSUE_PATH
        issue = portal_client.get(callback.url, secure=True)
        assert issue.status_code == 200
        assert issue.context['username'] == email
