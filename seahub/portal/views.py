# -*- coding: utf-8 -*-
import json
import logging

from django.conf import settings as django_settings
from django.contrib.auth import logout
from django.shortcuts import render, redirect
from django.http import HttpResponse
from django.db import transaction
from django.utils.translation import gettext as _
from django.http import HttpResponseRedirect, Http404
from django.utils import timezone
from django.urls import Resolver404, resolve

from seahub.auth import REDIRECT_FIELD_NAME
from seahub.auth import views as auth_views
from seahub.portal.models import PortalCustomer, PortalDomainAlias, PortalExternalInvitation, ProjectExternalUser
from seahub.portal.paths import get_internal_portal_path
from seahub.portal.permissions import is_project_user
from seahub.portal.visitor_session import ensure_visitor_cookie
from seahub.portal.utils import can_preview_portal, get_portal_preview_username, load_portal_preview_token, portal_path, \
    set_portal_preview_session, get_request_project_and_portal_settings
from seahub.portal.login_handoff import create_portal_login_state, get_portal_login_next_path, set_portal_login_nonce_cookie
from seahub.portal.custom_domain import is_request_using_portal_domain
from seahub import settings
from seahub.project.utils import check_project_admin_permission
from seahub.utils import render_error
from seahub.auth.decorators import login_required
from seahub.settings import LOGIN_REMEMBER_DAYS, MEDIA_URL
from seahub.avatar.templatetags.avatar_tags import api_avatar_url

SEAQA_VERSION = getattr(settings, 'SEAQA_VERSION', 'Dev')

logger = logging.getLogger(__name__)


def portal_path_view(request, portal_token, portal_page):
    if django_settings.ENABLE_PORTAL_DOMAIN:
        raise Http404

    alias = PortalDomainAlias.objects.get_by_prefix(portal_token)
    if not alias:
        raise Http404
    project, portal_settings = get_request_project_and_portal_settings(request, alias.project_uuid)
    if not project or not portal_settings.get('enable_portal'):
        raise Http404
    if portal_page.startswith('preview/'):
        token = portal_page[len('preview/'):].rstrip('/')
        return portal_preview_view(request, token)

    internal_path = get_internal_portal_path(alias.project_uuid, '/%s' % portal_page)
    if not internal_path:
        raise Http404
    # Resolve only public routes, including when the main application serves the portal.
    internal_path = internal_path[len(django_settings.SITE_ROOT.rstrip('/')):]
    try:
        match = resolve(internal_path, urlconf='seahub.portal_site_urls')
    except Resolver404:
        raise Http404
    return match.func(request, *match.args, **match.kwargs)


def _get_external_session_user(request, project_uuid):
    ext_username = request.session.get('portal_external_username')
    ext_project = request.session.get('portal_external_project_uuid')
    if not (ext_username and ext_project == project_uuid):
        return '', False
    ext_is_valid = ProjectExternalUser.objects.filter(
        project_uuid=project_uuid, username=ext_username, activated=True
    ).exists()
    return ext_username, ext_is_valid


def _get_portal_login_context(request, project, portal_settings):
    return {
        'project_uuid': str(project.uuid),
        'project_name': project.name,
        'portal_name': portal_settings.get('portal_name', ''),
        'portal_logo': portal_settings.get('portal_logo', ''),
        'media_url': MEDIA_URL,
        'remember_days': LOGIN_REMEMBER_DAYS,
    }


def portal_accounts_login_view(request):
    redirect_to = request.GET.get(REDIRECT_FIELD_NAME, '') or request.POST.get(REDIRECT_FIELD_NAME, '')
    if getattr(request.user, 'is_authenticated', False):
        return redirect(redirect_to or '/')

    portal_domain = getattr(request, 'portal_domain', None)
    if portal_domain:
        binding = getattr(portal_domain, 'binding', None)
        project_uuid = getattr(binding, 'project_uuid', '')
        handoff = create_portal_login_state(request, project_uuid, redirect_to) if project_uuid else None
        if handoff:
            login_url, state, nonce = handoff
            response = redirect(login_url)
            set_portal_login_nonce_cookie(response, request, state, nonce)
            return response

    if getattr(settings, 'ENABLE_CUSTOM_AUTH', False):
        return auth_views.custom_login(request, template_name='registration/login.html')

    return auth_views.login(request, template_name='registration/login.html')


def portal_view(
    request, project_uuid, children_id=None, session_uuid=None, issue_id=None, connection_id=None, thread_id=None,
    *, is_my_issue_detail=False,
):
    project, portal_settings = get_request_project_and_portal_settings(request, project_uuid)
    if not project:
        return render_error(request, _('This project does not exist'))
    allow_anonymous = portal_settings['allow_anonymous']
    enable_password_protection = portal_settings['enable_password_protection']
    enable_portal = portal_settings['enable_portal']
    streaming_response = portal_settings['streaming_response']
    
    if not enable_portal:
        return render_error(request, _('Portal is not enabled'))

    ext_username, ext_is_valid = _get_external_session_user(request, project_uuid)
    preview_username = get_portal_preview_username(request, project_uuid)
    is_authenticated_user = bool(getattr(request, 'user', None) and request.user.is_authenticated)

    is_internal_project_user = is_project_user(request, project)

    has_ticket_access = bool(preview_username) or ext_is_valid or is_internal_project_user
    # Treat invited users without project membership as external portal users,
    # even when they also have a normal site login in the current browser.
    is_external_user = bool(ext_is_valid and not is_internal_project_user)

    if is_my_issue_detail and not has_ticket_access:
        next_url = portal_path(request, project_uuid, 'my-issues', issue_id)
        query = request.GET.urlencode()
        if query:
            next_url = f'{next_url}?{query}'
        return auth_views.redirect_to_login(next_url, portal_path(request, project_uuid, 'login'))

    if not allow_anonymous and not has_ticket_access:
        return render(request, 'portal_login.html', _get_portal_login_context(request, project, portal_settings))

    is_anonymous = allow_anonymous and (not has_ticket_access)
    can_access_issues = not is_anonymous
    can_access_emails = False
    if is_external_user:
        external_user = ProjectExternalUser.objects.filter(
            project_uuid=project_uuid, username=ext_username, activated=True
        ).first()
        active_customer = PortalCustomer.objects.filter(
            id=external_user.customer_id,
            project_uuid=project_uuid,
            status=PortalCustomer.STATUS_ACTIVE,
        ).first() if external_user and external_user.customer_id else None
        can_access_issues = bool(active_customer)
        can_access_emails = bool(active_customer)

    avatar_url = ''
    if has_ticket_access:
        if preview_username:
            username = preview_username
            avatar_url, is_default, date_uploaded = api_avatar_url(username)
        elif is_external_user:
            username = ext_username
        elif is_authenticated_user:
            username = request.user.username
            avatar_url, is_default, date_uploaded  = api_avatar_url(username)
        else:
            username = ext_username
    else:
        username = ''

    return_dict = {
        'version': SEAQA_VERSION,
        'project_name': project.name,
        'project_uuid': project_uuid,
        'media_url': MEDIA_URL,
        'is_edit_mode': False,
        'workspace_id': project.workspace_id,
        'is_anonymous': is_anonymous,
        'is_external_user': is_external_user,
        'is_preview_user': bool(preview_username),
        'can_access_issues': can_access_issues,
        'can_access_emails': can_access_emails,
        'username': username,
        'portal': {
            'allow_anonymous': allow_anonymous,
            'enable_password_protection': enable_password_protection,
            'streaming_response': streaming_response,
            'portal_name': portal_settings.get('portal_name', ''),
            'portal_logo': portal_settings.get('portal_logo', ''),
            'portal_theme_color': portal_settings.get('portal_theme_color', '#ff8000'),
            'portal_home_settings': portal_settings.get('portal_home_settings', {}),
        },
        'portal_home_settings_json': json.dumps(portal_settings.get('portal_home_settings', {})),
        'is_portal_domain': is_request_using_portal_domain(request, project_uuid),
        'portal_base_url': portal_path(request, project_uuid).rstrip('/') or '/',
    }

    if avatar_url:
        return_dict['avatar_url'] = avatar_url

    if not has_ticket_access:
        need_password = False
        if enable_password_protection and allow_anonymous:
            encoded_password = portal_settings.get('password')
            verified_token = request.session.get(f'portal_verified_token_{project_uuid}')
            need_password = not (verified_token and encoded_password and verified_token == encoded_password)

        if need_password:
            return redirect(portal_path(request, project_uuid, 'anonymous-validate'))

        return_dict['need_password'] = need_password

    response = render(request, 'portal_view_react.html', return_dict)
    if is_anonymous:
        response = ensure_visitor_cookie(request, response)
    return response


def portal_login_view(request, project_uuid):
    project, portal_settings = get_request_project_and_portal_settings(request, project_uuid)
    if not project:
        return render_error(request, _('This project does not exist'))
    if not portal_settings.get('enable_portal'):
        return render_error(request, _('Portal is not enabled'))

    context = _get_portal_login_context(request, project, portal_settings)
    next_url = get_portal_login_next_path(request.GET.get(REDIRECT_FIELD_NAME))
    if next_url:
        context['next_url'] = next_url
    return render(request, 'portal_login.html', context)


def portal_preview_view(request, token):
    payload = load_portal_preview_token(token)
    if not payload:
        return render_error(request, _('Preview link is invalid or expired.'))

    project_uuid = payload['project_uuid']
    project, portal_settings = get_request_project_and_portal_settings(request, project_uuid)
    if not project:
        return render_error(request, _('This project does not exist'))
    if not portal_settings.get('enable_portal'):
        return render_error(request, _('Portal is not enabled'))
    if not can_preview_portal(payload['username'], project):
        return render_error(request, _('Permission denied'))

    set_portal_preview_session(request, project_uuid, payload['username'])
    return redirect(portal_path(request, project_uuid))


def portal_external_logout_view(request, project_uuid):
    logout(request)
    return redirect(portal_path(request, project_uuid, 'login'))

def portal_anonymous_validate(request, project_uuid):
    project, portal_settings = get_request_project_and_portal_settings(request, project_uuid)
    if not project:
        return render_error(request, _('This project does not exist'))
    allow_anonymous = portal_settings['allow_anonymous']
    enable_password_protection = portal_settings['enable_password_protection']
    enable_portal = portal_settings['enable_portal']
    
    if not enable_portal:
        return render_error(request, _('Portal is not enabled'))

    # Only meaningful when anonymous and password protection is on
    if not (allow_anonymous and enable_password_protection):
        return redirect(portal_path(request, project_uuid))

    # Determine if password is still needed based on session token
    encoded_password = portal_settings.get('password')
    verified_token = request.session.get(f'portal_verified_token_{project_uuid}')
    need_password = not (verified_token and encoded_password and verified_token == encoded_password)

    if request.method == 'GET':
        if not need_password:
            return redirect(portal_path(request, project_uuid))
        return_dict = {
            'version': SEAQA_VERSION,
            'project_name': project.name,
            'project_uuid': project_uuid,
            'media_url': MEDIA_URL,
            'is_edit_mode': False,
            'username': '',
            'portal': {
                'allow_anonymous': allow_anonymous,
                'enable_password_protection': enable_password_protection,
                'portal_name': portal_settings.get('portal_name', ''),
                'portal_logo': portal_settings.get('portal_logo', ''),
                'portal_theme_color': portal_settings.get('portal_theme_color', '#ff8000'),
                'portal_home_settings': portal_settings.get('portal_home_settings', {}),
            },
            'portal_home_settings_json': json.dumps(portal_settings.get('portal_home_settings', {})),
            'need_password': True,
            'is_portal_domain': is_request_using_portal_domain(request, project_uuid),
            'portal_base_url': portal_path(request, project_uuid).rstrip('/') or '/',
        }
        return render(request, 'portal_view_react.html', return_dict)

    password = request.POST.get('password', '')
    if not encoded_password or not password:
        return HttpResponse(_('Password invalid'), status=400)

    from seahub.utils.hasher import AESPasswordHasher
    cryptor = AESPasswordHasher()
    if not cryptor.verify(password, encoded_password):
        return HttpResponse(_('Password invalid'), status=400)

    request.session[f'portal_verified_token_{project_uuid}'] = encoded_password
    return redirect(portal_path(request, project_uuid))


def portal_external_invitation_accept_view(request, token, project_uuid):

    invitation = PortalExternalInvitation.objects.get_by_token(token)
    if not invitation or invitation.project_uuid != project_uuid:
        return render_error(request, _('Invitation link is invalid or expired.'))
    if invitation.accepted_at:
        redirect_url = portal_path(request, project_uuid, 'login')
        return HttpResponseRedirect(redirect_url)
    if invitation.is_expired():
        return render_error(request, _('Invitation link is invalid or expired.'))

    project, portal_settings = get_request_project_and_portal_settings(request, project_uuid)
    if not project:
        raise Http404
    if not portal_settings.get('enable_portal'):
        return render_error(request, _('Portal is not enabled'))

    try:
        with transaction.atomic():
            ext_user = ProjectExternalUser.objects.select_for_update().filter(email=invitation.email, project_uuid=project_uuid).first()
            if not ext_user:
                return render_error(request, _('Invitation link is invalid or expired.'))
            if ext_user.customer_id and not PortalCustomer.objects.filter(
                id=ext_user.customer_id,
                project_uuid=project_uuid,
                status=PortalCustomer.STATUS_ACTIVE,
            ).exists():
                return render_error(request, _('Invitation link is invalid or expired.'))

            update_fields = []
            if not ext_user.activated:
                ext_user.activated = True
                update_fields.append('activated')
            if update_fields:
                ext_user.save(update_fields=update_fields)

            invitation.accepted_at = timezone.now()
            invitation.save(update_fields=['accepted_at'])
    except Exception:
        logger.exception('Failed to accept portal invitation: project=%s', project_uuid)
        return render_error(request, _('Invitation link is invalid or expired.'))

    if ext_user and getattr(ext_user, 'username', None):
        request.session['portal_external_username'] = ext_user.username
        request.session['portal_external_project_uuid'] = project_uuid
        redirect_url = portal_path(request, project_uuid)
    else:
        redirect_url = portal_path(request, project_uuid, 'login')

    return HttpResponseRedirect(redirect_url)


@login_required
def portal_edit_view(request, project_uuid, page=None, children_id=None, session_uuid=None, connection_id=None, thread_id=None):
    project, portal_settings = get_request_project_and_portal_settings(request, project_uuid)
    if not project:
        return render_error(request, _('This project does not exist'))

    # permission check - only admins can access edit mode
    username = request.user.username
    workspace = project.workspace
    if not check_project_admin_permission(username, workspace.owner):
        return render_error(request, _('Permission denied'))

    streaming_response = portal_settings['streaming_response']
    allow_anonymous = portal_settings['allow_anonymous']
    enable_password_protection = portal_settings['enable_password_protection']
    enable_portal = portal_settings['enable_portal']
    
    if not enable_portal:
        return render_error(request, _('Portal is not enabled'))

    if allow_anonymous and enable_password_protection:
        encoded_password = portal_settings.get('password')
        if encoded_password:
            request.session[f'portal_verified_token_{project_uuid}'] = encoded_password

    return_dict = {
        'version': SEAQA_VERSION,
        'project_name': project.name,
        'project_uuid': project_uuid,
        'media_url': MEDIA_URL,
        'is_edit_mode': True,
        'workspace_id': project.workspace_id,
        'username': request.user.username,
        'is_external_user': False,
        'can_access_issues': True,
        'can_access_emails': False,
        'portal': {
            'streaming_response': streaming_response,
            'portal_name': portal_settings.get('portal_name', ''),
            'portal_logo': portal_settings.get('portal_logo', ''),
            'portal_theme_color': portal_settings.get('portal_theme_color', '#ff8000'),
            'portal_home_settings': portal_settings.get('portal_home_settings', {}),
        },
        'portal_home_settings_json': json.dumps(portal_settings.get('portal_home_settings', {})),
        'is_portal_domain': False,
        'portal_base_url': portal_path(request, project_uuid, is_edit_mode=True).rstrip('/'),
    }
    return render(request, 'portal_view_react.html', return_dict)
