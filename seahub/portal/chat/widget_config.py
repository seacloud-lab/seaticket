import re
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit
from uuid import uuid4

from django.conf import settings
from django.templatetags.static import static
from django.urls import reverse
from django.utils.html import format_html
from django.utils.translation import gettext as _

from seahub.portal.custom_domain import normalize_portal_custom_domain
from seahub.portal.models import PortalDomainAlias, get_preferred_portal_domain


WIDGET_ID_PATTERN = r'w_[A-Za-z0-9_-]{8,64}'
WIDGET_ROUTE_NAMES = ('portal-chat-widget', 'portal-chat-widget-bootstrap')
LEGACY_SOURCE_FIELDS = frozenset(('approval_revision', 'approved_sources'))
MAX_INSTALLATIONS = 20
_DEFAULT_ORIGIN_PORTS = {'http': 80, 'https': 443}


@dataclass(frozen=True)
class WidgetInstall:
    widget_id: str
    project_uuid: str
    allowed_origin: str


def _allowed_origin(value):
    if not isinstance(value, str) or len(value) > 270:
        return ''
    try:
        origin = urlsplit(value)
        host = normalize_portal_custom_domain(origin.hostname, check_reserved=False)
        port = origin.port
    except ValueError:
        return ''
    canonical = f'https://{host}' + (f':{port}' if port and port != 443 else '')
    return canonical if host and value == canonical else ''


def _installations(portal):
    rows = portal.get('chat_widgets')
    return rows if isinstance(rows, dict) else {}


def get_install(project_uuid, portal, widget_id):
    row = _installations(portal).get(widget_id)
    if not isinstance(row, dict) or row.get('enabled') is not True or LEGACY_SOURCE_FIELDS.intersection(row):
        return None
    origin = _allowed_origin(row.get('allowed_origin'))
    if not origin or not re.fullmatch(WIDGET_ID_PATTERN, widget_id):
        return None
    return WidgetInstall(widget_id, str(project_uuid), origin)


def normalize_widget_origin(value, *, origin_only=True):
    if not isinstance(value, str):
        return ''
    try:
        url = urlsplit(value)
        port = url.port
    except ValueError:
        return ''

    default_port = _DEFAULT_ORIGIN_PORTS.get(url.scheme)
    if default_port is None or not url.hostname or url.username is not None:
        return ''

    netloc = url.netloc.lower()
    prefix = f'{url.scheme}://'
    if origin_only and value.lower() != prefix + netloc:
        return ''
    if port is not None:
        host = netloc.rsplit(':', 1)[0]
        netloc = host if port == default_port else f'{host}:{port}'
    return prefix + netloc


def widget_portal_origin(project_uuid):
    if settings.ENABLE_PORTAL_DOMAIN:
        domain = get_preferred_portal_domain(project_uuid)
        return normalize_widget_origin(f'https://{domain}') if domain else ''
    return normalize_widget_origin(settings.SEAQA_WEB_SERVICE_URL, origin_only=False)


def widget_host_matches(request, install):
    origin = widget_portal_origin(install.project_uuid)
    if not origin or origin == install.allowed_origin:
        return False
    if normalize_widget_origin(f'{request.scheme}://{request.get_host()}') != origin:
        return False
    if not settings.ENABLE_PORTAL_DOMAIN:
        return True
    domain = getattr(request, 'portal_domain', None)
    return bool(settings.IS_PORTAL_MODE and domain and str(domain.binding.project_uuid) == install.project_uuid)


def widget_policy_allows(portal):
    return bool(portal.get('enable_portal') and portal.get('allow_anonymous') and not portal.get('enable_password_protection'))


def list_chat_widgets(project_uuid, portal):
    rows = _installations(portal)
    if not rows:
        return []
    alias = PortalDomainAlias.objects.get_by_project_uuid(project_uuid)
    origin = widget_portal_origin(project_uuid)
    results = []
    for widget_id, row in rows.items():
        if not isinstance(row, dict):
            continue
        install = get_install(project_uuid, portal, widget_id)
        embed_code = ''
        if install and origin and alias and origin != install.allowed_origin and widget_policy_allows(portal):
            frame = origin + reverse(WIDGET_ROUTE_NAMES[0], kwargs={'portal_alias': alias.prefix, 'widget_id': widget_id})
            loader = urljoin(origin + '/', static('widget/v1/loader.js'))
            embed_code = format_html('<script defer src="{}" data-frame-url="{}"></script>', loader, frame)
        results.append({
            'id': widget_id,
            'allowed_origin': row.get('allowed_origin', ''),
            'enabled': install is not None,
            'embed_code': str(embed_code),
        })
    return results


def update_chat_widgets(project_uuid, portal, data):
    rows = _installations(portal).copy()
    if isinstance(data, dict) and set(data) == {'allowed_origin'}:
        origin = _allowed_origin(data['allowed_origin'])
        if not origin or origin == widget_portal_origin(project_uuid):
            raise ValueError(_('Enter a different HTTPS origin without a path, such as https://www.example.com.'))
        if len(rows) >= MAX_INSTALLATIONS:
            raise ValueError(_('The widget installation limit has been reached.'))
        if any(isinstance(row, dict) and row.get('allowed_origin') == origin for row in rows.values()):
            raise ValueError(_('This website is already configured.'))
        PortalDomainAlias.objects.ensure_alias(project_uuid)
        rows[f'w_{uuid4().hex}'] = {'allowed_origin': origin, 'enabled': True}
    elif isinstance(data, dict) and set(data) == {'id', 'enabled'} and type(data['enabled']) is bool:
        widget_id = data['id']
        row = rows.get(widget_id) if isinstance(widget_id, str) else None
        if not isinstance(row, dict) or LEGACY_SOURCE_FIELDS.intersection(row):
            raise ValueError(_('Widget installation not found.'))
        rows[widget_id] = {**row, 'enabled': data['enabled']}
    elif isinstance(data, dict) and set(data) == {'remove'} and isinstance(data['remove'], str):
        rows.pop(data['remove'], None)
    else:
        raise ValueError(_('Invalid widget settings.'))
    portal['chat_widgets'] = rows
