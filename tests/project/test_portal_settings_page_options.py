import json

import pytest
from django.http import HttpResponse
from django.template.loader import render_to_string
from django.urls import resolve
from webpack_loader.utils import get_loader

from seahub.portal import views as portal_views
from seahub.project import views as project_views


@pytest.mark.django_db
@pytest.mark.parametrize('enabled', [False, True])
@pytest.mark.parametrize('entry', ['project', 'portal_edit'])
def test_portal_domain_option_is_only_rendered_on_project_page(factory, real_project, project_creator, settings, monkeypatch, request, enabled, entry):
    settings.ENABLE_PORTAL_DOMAIN = enabled
    real_project.settings = json.dumps({'portal': {'enable_portal': True}})
    real_project.save(update_fields=['settings'])
    captured = {}

    # Keep the real template without requiring frontend build artifacts.
    settings.WEBPACK_LOADER = {
        **settings.WEBPACK_LOADER,
        'DEFAULT': {
            **settings.WEBPACK_LOADER['DEFAULT'],
            'LOADER_CLASS': 'webpack_loader.loaders.FakeWebpackLoader',
        },
    }
    get_loader.cache_clear()
    request.addfinalizer(get_loader.cache_clear)

    def render_page(request, template, context):
        captured.update(context)
        return HttpResponse(render_to_string(template, dict(context, request=request)))

    if entry == 'project':
        path = '/workspace/%s/project/%s/' % (real_project.workspace_id, real_project.name)
        http_request = factory.get(path)
        http_request.resolver_match = resolve(path, urlconf='seahub.project.urls')
        http_request.user = project_creator
        monkeypatch.setattr(project_views, 'render', render_page)
        response = project_views.project_view(http_request, real_project.workspace_id, real_project.name)
    else:
        http_request = factory.get('/portal-edit/%s/' % real_project.uuid)
        http_request.user = project_creator
        monkeypatch.setattr(portal_views, 'render', render_page)
        response = portal_views.portal_edit_view(http_request, str(real_project.uuid))

    assert response.status_code == 200
    if entry == 'project':
        assert captured['enable_portal_domain'] is enabled
        expected = 'enablePortalDomain: %s,' % ('true' if enabled else 'false')
        assert expected.encode() in response.content
    else:
        assert 'enable_portal_domain' not in captured
        assert b'enablePortalDomain' not in response.content
        assert captured['portal_base_url'] == '/portal-edit/%s' % real_project.uuid
