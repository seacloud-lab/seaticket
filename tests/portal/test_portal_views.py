import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.contrib.auth.models import AnonymousUser
from django.contrib.sessions.middleware import SessionMiddleware
from django.http import HttpResponse
from django.test import RequestFactory, override_settings
from django.core.files.uploadedfile import SimpleUploadedFile

from seahub.portal.middleware import PortalDomainMiddleware
from seahub.portal.files import GetPortalUploadFileView, PortalUploadFileView
from seahub.portal.models import PortalCustomer, PortalCustomDomain, PortalDomainAlias, ProjectExternalUser
from seahub.portal.permissions import (
    PortalAnonymousAccessPermission,
    PortalChatPermission,
    PortalIssuePermission,
    PortalKnowledgeBasePermission,
)
from seahub.portal.utils import (
    PORTAL_DOMAIN_TYPE_CUSTOM,
    PORTAL_DOMAIN_TYPE_SERVICE_ALIAS,
    can_preview_portal,
    set_portal_preview_session,
    get_request_project_and_portal_settings,
)
from seahub.utils.storage import get_tmp_upload_owner_key
from seahub.portal.views import (
    _get_portal_login_context,
    portal_accounts_login_view,
    portal_external_logout_view,
    portal_view,
)
from seahub.settings import LOGIN_REMEMBER_DAYS


def process_portal_domain_request(request):
    return PortalDomainMiddleware(lambda _request: None).process_request(request)


@pytest.mark.django_db
@pytest.mark.parametrize('cached_project', [False, True])
def test_deleted_project_is_not_available_to_portal(factory, real_project, cached_project):
    real_project.deleted = True
    real_project.save(update_fields=['deleted'])
    request = factory.get('/')
    if cached_project:
        request.project = real_project
        request.portal_settings = {'enable_portal': True}

    assert get_request_project_and_portal_settings(request, str(real_project.uuid)) == (None, None)
    with patch('seahub.portal.views.render_error', return_value=HttpResponse(status=404)) as render_error:
        response = portal_view(request, str(real_project.uuid))
    assert response.status_code == 404
    render_error.assert_called_once()


@pytest.mark.django_db
def test_portal_upload_read_returns_404_for_invalid_path(factory, real_project):
    request = factory.get(
        f'/upload-file/portal/{real_project.uuid}/2026-11//missing.txt'
    )

    with patch('seahub.portal.files.PortalUploadPermission.has_permission', return_value=True), \
            patch(
                'seahub.portal.utils._get_request_identity',
                return_value=({'username': 'portal-user', 'is_anonymous': False}, None),
            ):
        response = GetPortalUploadFileView.as_view()(
            request,
            project_uuid=str(real_project.uuid),
            file_path='2026-11//missing.txt',
        )

    assert response.status_code == 404


@pytest.mark.django_db
def test_portal_upload_read_hides_file_from_another_anonymous_visitor(factory, real_project):
    owner_key = get_tmp_upload_owner_key('portal', 'visitor:visitor-a')
    request = factory.get(f'/upload-file/portal/{real_project.uuid}/{owner_key}/file.png')

    with patch('seahub.portal.files.PortalUploadPermission.has_permission', return_value=True), \
            patch(
                'seahub.portal.utils._get_request_identity',
                return_value=({'username': 'visitor-b', 'visitor_uuid': 'visitor-b', 'is_anonymous': True}, None),
            ):
        response = GetPortalUploadFileView.as_view()(
            request,
            project_uuid=str(real_project.uuid),
            file_path=f'{owner_key}/file.png',
        )

    assert response.status_code == 404


@pytest.mark.django_db
def test_portal_upload_url_is_scoped_to_anonymous_visitor(factory, real_project, monkeypatch):
    request = factory.post(
        f'/api/v1/portal/{real_project.uuid}/upload-file/',
        data={'file': SimpleUploadedFile('image.png', b'image', content_type='image/png')},
        format='multipart',
    )
    visitor = {'username': 'visitor-a', 'visitor_uuid': 'visitor-a', 'is_anonymous': True}
    monkeypatch.setattr('seahub.portal.files.get_portal_tmp_upload_owner_id', lambda *_args: 'visitor:visitor-a')
    monkeypatch.setattr('seahub.portal.files.upload_file_to_tmp_dir', lambda *_args, **_kwargs: '/tmp/owned-image.png')
    monkeypatch.setattr('seahub.portal.files.get_tmp_upload_url_path', lambda *_args: 'owner/image.png')

    with patch('seahub.portal.files.PortalUploadPermission.has_permission', return_value=True), \
            patch('seahub.portal.utils._get_request_identity', return_value=(visitor, None)):
        response = PortalUploadFileView.as_view()(request, project_uuid=str(real_project.uuid))

    assert response.status_code == 201
    assert response.data['url'] == f'/upload-file/portal/{real_project.uuid}/owner/image.png'


def build_session_request(path):
    request = RequestFactory().get(path)
    SessionMiddleware(lambda _request: None).process_request(request)
    request.session.save()
    request.is_mobile = False
    request.is_tablet = False
    return request


def enable_portal(project, allow_anonymous=False):
    settings_dict = json.loads(project.settings) if project.settings else {}
    portal = settings_dict.get('portal', {})
    portal['enable_portal'] = True
    portal['allow_anonymous'] = allow_anonymous
    settings_dict['portal'] = portal
    project.settings = json.dumps(settings_dict)
    project.save(update_fields=['settings'])


@pytest.mark.django_db
def test_portal_login_context_includes_remember_days(real_project):
    context = _get_portal_login_context(None, real_project, {})

    assert context['remember_days'] == LOGIN_REMEMBER_DAYS


@pytest.mark.django_db
@override_settings(
    IS_PORTAL_MODE=True,
    ENABLE_SIGNUP=True,
    MULTI_TENANCY=True,
    ENABLE_SAML=True,
    ENABLE_MULTI_SAML=True,
    ROOT_URLCONF='seahub.utils.rooturl',
    SITE_ROOT_URLCONF='seahub.portal_site_urls',
)
def test_portal_accounts_login_hides_main_site_entry_points():
    request = build_session_request('/accounts/login/')
    request.user = AnonymousUser()

    response = portal_accounts_login_view(request)

    assert response.status_code == 200
    assert b'id="sign-up"' not in response.content
    assert b'id="sso"' not in response.content
    assert b'id="multi_saml_sso"' not in response.content


@pytest.mark.django_db
def test_portal_view_treats_cross_org_authenticated_external_user_as_external(factory, real_project):
    ext_username = 'virtual-ext-user'
    ProjectExternalUser.objects.create(
        email='external@example.com',
        username=ext_username,
        project_uuid=str(real_project.uuid),
        activated=True,
    )

    request = factory.get(f'/portal/{real_project.uuid}/')
    request.user = SimpleNamespace(
        username='other-org@example.com',
        is_authenticated=True,
        org=SimpleNamespace(org_id=999),
    )
    request.session['portal_external_username'] = ext_username
    request.session['portal_external_project_uuid'] = str(real_project.uuid)

    captured = {}

    def fake_render(_request, template, context):
        captured['template'] = template
        captured['context'] = context
        return HttpResponse('ok')

    import seahub.portal.views as portal_views

    original_render = portal_views.render
    portal_views.render = fake_render
    try:
        response = portal_view(request, str(real_project.uuid))
    finally:
        portal_views.render = original_render

    assert response.status_code == 200
    assert captured['template'] == 'portal_view_react.html'
    assert captured['context']['is_external_user'] is True
    assert captured['context']['is_anonymous'] is False
    assert captured['context']['username'] == ext_username


@pytest.mark.django_db
def test_portal_external_logout_clears_session_and_redirects_to_login(real_project, project_creator):
    request = build_session_request(f'/portal-external/logout/{real_project.uuid}/')
    request.user = project_creator
    request.session['portal_external_username'] = 'virtual-ext-user'
    request.session['portal_external_project_uuid'] = str(real_project.uuid)
    request.session['portal_preview_project_uuid'] = str(real_project.uuid)
    request.session['portal_preview_username'] = project_creator.username

    response = portal_external_logout_view(request, str(real_project.uuid))

    assert response.status_code == 302
    assert response['Location'] == f'/portal/{real_project.uuid}/login/'
    assert 'portal_external_username' not in request.session
    assert 'portal_external_project_uuid' not in request.session
    assert 'portal_preview_project_uuid' not in request.session
    assert 'portal_preview_username' not in request.session


@pytest.mark.django_db
def test_portal_view_allows_preview_session_when_anonymous_disabled(factory, real_project, project_creator):
    enable_portal(real_project, allow_anonymous=False)
    request = factory.get(f'/portal/{real_project.uuid}/')
    request.session = {}
    request.user = SimpleNamespace(username='', is_authenticated=False)
    set_portal_preview_session(request, str(real_project.uuid), project_creator.username)

    captured = {}

    def fake_render(_request, template, context):
        captured['template'] = template
        captured['context'] = context
        return HttpResponse('ok')

    import seahub.portal.views as portal_views

    original_render = portal_views.render
    portal_views.render = fake_render
    try:
        response = portal_view(request, str(real_project.uuid))
    finally:
        portal_views.render = original_render

    assert response.status_code == 200
    assert captured['template'] == 'portal_view_react.html'
    assert captured['context']['username'] == project_creator.username
    assert captured['context']['is_external_user'] is False
    assert captured['context']['is_anonymous'] is False
    assert captured['context']['is_preview_user'] is True


@pytest.mark.django_db
def test_portal_view_allows_preview_session_when_password_protected(factory, real_project, project_creator):
    settings_dict = json.loads(real_project.settings) if real_project.settings else {}
    portal = settings_dict.get('portal', {})
    portal['enable_portal'] = True
    portal['allow_anonymous'] = True
    portal['enable_password_protection'] = True
    portal['password'] = 'encoded-password'
    settings_dict['portal'] = portal
    real_project.settings = json.dumps(settings_dict)
    real_project.save(update_fields=['settings'])

    request = factory.get(f'/portal/{real_project.uuid}/')
    request.session = {}
    request.user = SimpleNamespace(username='', is_authenticated=False)
    set_portal_preview_session(request, str(real_project.uuid), project_creator.username)

    captured = {}

    def fake_render(_request, template, context):
        captured['template'] = template
        captured['context'] = context
        return HttpResponse('ok')

    import seahub.portal.views as portal_views

    original_render = portal_views.render
    portal_views.render = fake_render
    try:
        response = portal_view(request, str(real_project.uuid))
    finally:
        portal_views.render = original_render

    assert response.status_code == 200
    assert captured['template'] == 'portal_view_react.html'
    assert captured['context']['username'] == project_creator.username
    assert captured['context']['is_preview_user'] is True
    assert 'need_password' not in captured['context']


@pytest.mark.django_db
@override_settings(IS_PORTAL_MODE=True)
def test_portal_anonymous_permission_allows_preview_session(factory, real_project, project_creator):
    enable_portal(real_project, allow_anonymous=False)
    request = factory.get(f'/api/v1/portal/{real_project.uuid}/tags/')
    request.session = {}
    request.user = SimpleNamespace(username='', is_authenticated=False)
    set_portal_preview_session(request, str(real_project.uuid), project_creator.username)
    view = SimpleNamespace(kwargs={'project_uuid': str(real_project.uuid)})

    assert PortalAnonymousAccessPermission().has_permission(request, view) is True


@pytest.mark.django_db
@override_settings(IS_PORTAL_MODE=True, ENABLE_PORTAL_DOMAIN=False)
def test_same_org_non_member_cannot_use_internal_portal_access(factory, auth_user, project_creator, real_project):
    request = factory.get(f'/api/v1/portal/{real_project.uuid}/issues/')
    request.user = auth_user
    view = SimpleNamespace(kwargs={'project_uuid': str(real_project.uuid)})

    assert PortalIssuePermission().has_permission(request, view) is False
    assert PortalChatPermission().has_permission(request, view) is False
    assert PortalKnowledgeBasePermission().has_permission(request, view) is False
    assert can_preview_portal(auth_user.username, real_project) is False
    assert can_preview_portal(project_creator.username, real_project) is True


@pytest.mark.django_db
def test_portal_view_sets_portal_domain_context(factory, real_project):
    enable_portal(real_project, allow_anonymous=True)
    request = factory.get(f'/portal/{real_project.uuid}/')
    request.session = {}
    request.user = SimpleNamespace(username='', is_authenticated=False)
    request.portal_domain = SimpleNamespace(
        binding=SimpleNamespace(project_uuid=str(real_project.uuid)),
    )

    captured = {}

    def fake_render(_request, template, context):
        captured['template'] = template
        captured['context'] = context
        return HttpResponse('ok')

    import seahub.portal.views as portal_views

    original_render = portal_views.render
    portal_views.render = fake_render
    try:
        response = portal_view(request, str(real_project.uuid))
    finally:
        portal_views.render = original_render

    assert response.status_code == 200
    assert captured['template'] == 'portal_view_react.html'
    assert captured['context']['is_portal_domain'] is True


@pytest.mark.django_db
def test_portal_view_passes_external_link_context(factory, real_project):
    enable_portal(real_project, allow_anonymous=True)
    settings_dict = json.loads(real_project.settings)
    settings_dict['portal']['portal_external_link'] = ' https://example.com/help '
    real_project.settings = json.dumps(settings_dict)
    real_project.save(update_fields=['settings'])
    request = factory.get(f'/portal/{real_project.uuid}/')
    request.session = {}
    request.user = SimpleNamespace(username='', is_authenticated=False)

    captured = {}

    def fake_render(_request, template, context):
        captured['template'] = template
        captured['context'] = context
        return HttpResponse('ok')

    import seahub.portal.views as portal_views

    original_render = portal_views.render
    portal_views.render = fake_render
    try:
        response = portal_view(request, str(real_project.uuid))
    finally:
        portal_views.render = original_render

    assert response.status_code == 200
    assert captured['template'] == 'portal_view_react.html'
    assert captured['context']['portal']['portal_external_link'] == 'https://example.com/help'


@pytest.mark.django_db
@pytest.mark.parametrize(
    ('customer_status', 'expected_can_access_issues'),
    [
        (PortalCustomer.STATUS_ACTIVE, True),
        (PortalCustomer.STATUS_DISABLED, False),
        (None, False),
    ],
    ids=['active-customer', 'disabled-customer', 'no-customer'],
)
def test_portal_view_bootstraps_issue_access_for_external_user(
    factory, real_project, customer_status, expected_can_access_issues
):
    project_uuid = str(real_project.uuid)
    customer = None
    if customer_status:
        customer = PortalCustomer.objects.create(
            project_uuid=project_uuid,
            name='Acme',
            status=customer_status,
        )
    external_user = ProjectExternalUser.objects.create(
        email='external@example.com',
        username='external-user',
        project_uuid=project_uuid,
        activated=True,
        customer_id=customer.id if customer else None,
    )
    request = factory.get(f'/portal/{project_uuid}/team-issues/10/')
    request.user = AnonymousUser()
    request.session['portal_external_username'] = external_user.username
    request.session['portal_external_project_uuid'] = project_uuid

    captured = {}

    def fake_render(_request, template, context):
        captured['template'] = template
        captured['context'] = context
        return HttpResponse('ok')

    import seahub.portal.views as portal_views

    original_render = portal_views.render
    portal_views.render = fake_render
    try:
        response = portal_view(
            request,
            project_uuid,
            issue_id=10,
        )
    finally:
        portal_views.render = original_render

    assert response.status_code == 200
    assert captured['template'] == 'portal_view_react.html'
    assert captured['context']['is_external_user'] is True
    assert captured['context']['can_access_issues'] is expected_can_access_issues


@pytest.mark.django_db
def test_custom_domain_root_path_rewrites_to_bound_portal(factory, real_project):
    PortalCustomDomain.objects.create(
        domain='support.local.test',
        project_uuid=str(real_project.uuid),
        verified=True,
    )
    request = factory.get('/', HTTP_HOST='support.local.test')

    response = process_portal_domain_request(request)

    assert response is None
    assert request.path_info == f'/portal/{real_project.uuid}/'
    assert request.portal_domain.domain_type == PORTAL_DOMAIN_TYPE_CUSTOM
    assert not hasattr(request.portal_domain, 'project_uuid')
    assert request.portal_domain.binding.project_uuid == str(real_project.uuid)
    assert request.portal_domain.binding.domain == 'support.local.test'


@pytest.mark.django_db
def test_custom_domain_external_accept_path_rewrites_to_bound_invitation(factory, real_project):
    PortalCustomDomain.objects.create(
        domain='support.local.test',
        project_uuid=str(real_project.uuid),
        verified=True,
    )
    token = 'a' * 32
    request = factory.get(f'/external/accept/{token}/', HTTP_HOST='support.local.test')

    response = process_portal_domain_request(request)

    assert response is None
    assert request.path_info == f'/portal-external/accept/{token}/{real_project.uuid}/'
    assert request.portal_domain.domain_type == PORTAL_DOMAIN_TYPE_CUSTOM
    assert not hasattr(request.portal_domain, 'project_uuid')
    assert request.portal_domain.binding.project_uuid == str(real_project.uuid)
    assert request.portal_domain.binding.domain == 'support.local.test'


@pytest.mark.django_db
def test_custom_domain_portal_chat_image_path_passes_through(factory, real_project):
    PortalCustomDomain.objects.create(
        domain='support.local.test',
        project_uuid=str(real_project.uuid),
        verified=True,
    )
    request = factory.get(f'/file/portal-chat-image/{real_project.uuid}/?token=abc', HTTP_HOST='support.local.test')

    response = process_portal_domain_request(request)

    assert response is None
    assert request.path_info == f'/file/portal-chat-image/{real_project.uuid}/'
    assert request.portal_domain.domain_type == PORTAL_DOMAIN_TYPE_CUSTOM
    assert request.portal_domain.binding.project_uuid == str(real_project.uuid)


@pytest.mark.django_db
def test_service_domain_alias_root_path_rewrites_to_bound_portal(factory, real_project, settings):
    settings.PORTAL_SERVICE_ROOT_DOMAIN = 'seaticket-portal.test'
    PortalDomainAlias.objects.create(
        prefix='my-brand',
        project_uuid=str(real_project.uuid),
    )
    request = factory.get('/', HTTP_HOST='my-brand.seaticket-portal.test')

    response = process_portal_domain_request(request)

    assert response is None
    assert request.path_info == f'/portal/{real_project.uuid}/'
    assert request.portal_domain.domain_type == PORTAL_DOMAIN_TYPE_SERVICE_ALIAS
    assert not hasattr(request.portal_domain, 'project_uuid')
    assert request.portal_domain.binding.project_uuid == str(real_project.uuid)


@pytest.mark.django_db
def test_service_domain_alias_redirects_to_verified_custom_domain(factory, real_project, settings):
    settings.PORTAL_SERVICE_ROOT_DOMAIN = 'seaticket-portal.test'
    project_uuid = str(real_project.uuid)
    project_cache_key = PortalCustomDomain.objects._verified_project_cache_key(project_uuid)
    cache.delete(project_cache_key)
    PortalDomainAlias.objects.create(
        prefix='my-brand',
        project_uuid=project_uuid,
    )
    PortalCustomDomain.objects.create(
        domain='support.local.test',
        project_uuid=project_uuid,
        verified=True,
    )
    request = factory.get('/my-issues/?page=1', HTTP_HOST='my-brand.seaticket-portal.test')

    response = process_portal_domain_request(request)

    assert response.status_code == 302
    assert response['Location'] == 'http://support.local.test/my-issues/?page=1'
    assert cache.get(project_cache_key) == {
        'domain': 'support.local.test',
        'project_uuid': project_uuid,
        'verified': True,
    }
