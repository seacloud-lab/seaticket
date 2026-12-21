from django.http import HttpResponseNotFound, JsonResponse
from django.shortcuts import render
from django.urls import re_path, reverse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from seahub.portal.chat.widget_auth import IDLE_TIMEOUT, issue_widget_token, widget_rate_limited
from seahub.portal.chat.widget_config import (
    WIDGET_ID_PATTERN, WIDGET_ROUTE_NAMES, get_install, widget_host_matches, widget_policy_allows, widget_portal_origin,
)
from seahub.portal.utils import get_request_project_and_portal_settings


def _no_store(response):
    response['Cache-Control'] = 'no-store'
    response['Referrer-Policy'] = 'no-referrer'
    return response


def _resolve_widget(request, widget_id):
    install = get_install(widget_id)
    if not install or not widget_host_matches(request, install):
        return None, None, None
    project, portal = get_request_project_and_portal_settings(request, install.project_uuid)
    if not project or not portal.get('enable_portal'):
        return None, None, None
    return install, project, portal


@require_GET
def widget_page(request, widget_id):
    install, project, portal = _resolve_widget(request, widget_id)
    if not install:
        return _no_store(HttpResponseNotFound())
    response = render(request, 'portal/chat_widget.html', {
        'host_origin': install.allowed_origin,
        'portal_name': portal['portal_name'] or project.name,
        'bootstrap_url': reverse(WIDGET_ROUTE_NAMES[1], kwargs={'widget_id': widget_id}),
    })
    response['Content-Security-Policy'] = (
        f'frame-ancestors {install.allowed_origin}; base-uri \'none\'; object-src \'none\'; form-action \'none\''
    )
    response.xframe_options_exempt = True
    return _no_store(response)


@csrf_exempt
@require_POST
def widget_bootstrap(request, widget_id):
    install, project, portal = _resolve_widget(request, widget_id)
    if not install:
        return _no_store(JsonResponse({'error_code': 'widget_unavailable'}, status=404))
    # A browser sends its own origin here, not the embedding site's origin.
    if request.headers.get('Origin') != widget_portal_origin(install) or not widget_policy_allows(portal):
        return _no_store(JsonResponse({'error_code': 'widget_unavailable'}, status=403))
    if widget_rate_limited('bootstrap', request, install):
        return _no_store(JsonResponse({'error_code': 'rate_limited'}, status=429))
    project_args = {'project_uuid': install.project_uuid}
    return _no_store(JsonResponse({
        'token': issue_widget_token(install, project),
        'idle_timeout_seconds': IDLE_TIMEOUT,
        'chat_url': reverse('api-v1-portal-chat', kwargs=project_args),
        'sessions_url': reverse('api-v1-portal-chat-sessions', kwargs=project_args),
        'image_url': reverse('api-v1-portal-chat-image', kwargs=project_args),
        'streaming_response': portal['streaming_response'],
    }))


widget_urlpatterns = [
    re_path(rf'^widget/v1/(?P<widget_id>{WIDGET_ID_PATTERN})/$', widget_page, name=WIDGET_ROUTE_NAMES[0]),
    re_path(rf'^widget/v1/(?P<widget_id>{WIDGET_ID_PATTERN})/bootstrap/$', widget_bootstrap, name=WIDGET_ROUTE_NAMES[1]),
]
