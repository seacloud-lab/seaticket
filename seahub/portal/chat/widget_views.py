import logging

from django.http import HttpResponseNotFound, JsonResponse
from django.shortcuts import render
from django.urls import re_path, reverse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from seahub.portal.chat.widget_auth import IDLE_TIMEOUT, issue_widget_token, widget_rate_limit_response
from seahub.portal.chat.widget_config import (
    WIDGET_ID_PATTERN, WIDGET_ROUTE_NAMES, get_install, normalize_widget_origin, widget_host_matches,
    widget_policy_allows, widget_portal_origin,
)
from seahub.portal.models import PortalDomainAlias
from seahub.portal.utils import get_request_project_and_portal_settings


logger = logging.getLogger(__name__)


def _no_store(response):
    response['Cache-Control'] = 'no-store'
    response['Referrer-Policy'] = 'no-referrer'
    return response


def _resolve_widget(request, portal_alias, widget_id):
    alias = PortalDomainAlias.objects.get_by_prefix(portal_alias)
    if not alias or alias.prefix != portal_alias:
        return None, None, None
    project, portal = get_request_project_and_portal_settings(request, alias.project_uuid)
    if not project or not portal.get('enable_portal'):
        return None, None, None
    install = get_install(project.uuid, portal, widget_id)
    if not install or not widget_host_matches(request, install):
        return None, None, None
    return install, project, portal


@require_GET
def widget_page(request, portal_alias, widget_id):
    install, project, portal = _resolve_widget(request, portal_alias, widget_id)
    if not install:
        return _no_store(HttpResponseNotFound())
    available = widget_policy_allows(portal)
    response = render(request, 'portal/chat_widget.html', {
        'host_origin': install.allowed_origin,
        'portal_name': portal['portal_name'] or project.name,
        'bootstrap_url': reverse(WIDGET_ROUTE_NAMES[1], kwargs={
            'portal_alias': portal_alias, 'widget_id': widget_id,
        }) if available else '',
    }, status=200 if available else 403)
    response['Content-Security-Policy'] = (
        f'frame-ancestors {install.allowed_origin}; base-uri \'none\'; object-src \'none\'; form-action \'none\''
    )
    response.xframe_options_exempt = True
    return _no_store(response)


@csrf_exempt
@require_POST
def widget_bootstrap(request, portal_alias, widget_id):
    install, project, portal = _resolve_widget(request, portal_alias, widget_id)
    if not install:
        logger.info('Widget bootstrap rejected: install=%s reason=unavailable', widget_id)
        return _no_store(JsonResponse({'error_code': 'widget_unavailable'}, status=404))
    # A browser sends its own origin here, not the embedding site's origin.
    origin = normalize_widget_origin(request.headers.get('Origin'))
    reason = None
    if not widget_policy_allows(portal):
        reason = 'portal_policy'
    elif not origin or origin != widget_portal_origin(install.project_uuid):
        reason = 'origin'
    if reason:
        logger.info('Widget bootstrap rejected: install=%s project=%s reason=%s', widget_id, install.project_uuid, reason)
        return _no_store(JsonResponse({'error_code': 'widget_unavailable'}, status=403))
    limit_response = widget_rate_limit_response('bootstrap', request, install)
    if limit_response is not None:
        return _no_store(limit_response)
    project_args = {'project_uuid': install.project_uuid}
    token = issue_widget_token(install, project)
    logger.info('Widget token issued: install=%s project=%s', widget_id, install.project_uuid)
    return _no_store(JsonResponse({
        'token': token,
        'idle_timeout_seconds': IDLE_TIMEOUT,
        'chat_url': reverse('api-v1-portal-chat', kwargs=project_args),
        'sessions_url': reverse('api-v1-portal-chat-sessions', kwargs=project_args),
        'image_url': reverse('api-v1-portal-chat-image', kwargs=project_args),
        'streaming_response': portal['streaming_response'],
    }))


WIDGET_PATH = rf'^widget/v1/(?P<portal_alias>[a-z0-9-]{{1,63}})/(?P<widget_id>{WIDGET_ID_PATTERN})/'
widget_urlpatterns = [
    re_path(WIDGET_PATH + '$', widget_page, name=WIDGET_ROUTE_NAMES[0]),
    re_path(WIDGET_PATH + 'bootstrap/$', widget_bootstrap, name=WIDGET_ROUTE_NAMES[1]),
]
