import re
from dataclasses import dataclass
from urllib.parse import urlsplit
from uuid import UUID

from django.conf import settings

from seahub.portal.custom_domain import normalize_portal_custom_domain
from seahub.portal.models import get_preferred_portal_domain


WIDGET_ID_PATTERN = r'w_[A-Za-z0-9_-]{8,64}'
WIDGET_ROUTE_NAMES = ('portal-chat-widget', 'portal-chat-widget-bootstrap')
LEGACY_SOURCE_FIELDS = frozenset(('approval_revision', 'approved_sources'))


@dataclass(frozen=True)
class WidgetInstall:
    widget_id: str
    project_uuid: str
    allowed_origin: str
    access_version: int


def get_install(widget_id):
    installs = settings.PORTAL_CHAT_WIDGETS
    row = installs.get(widget_id) if isinstance(installs, dict) else None
    if not isinstance(row, dict) or row.get('enabled') is not True:
        return None
    # Do not silently widen the scope of a previously restricted installation.
    if LEGACY_SOURCE_FIELDS.intersection(row):
        return None
    try:
        project_uuid = str(UUID(str(row.get('project_uuid', ''))))
        origin = urlsplit(row['allowed_origin'])
        host = normalize_portal_custom_domain(origin.hostname, check_reserved=False)
        port = origin.port
    except (TypeError, AttributeError, KeyError, ValueError):
        return None
    canonical_origin = f'https://{host}' + (f':{port}' if port and port != 443 else '')
    version = row.get('access_version')
    if (not host or row['allowed_origin'] != canonical_origin or type(version) is not int or version < 1
            or not re.fullmatch(WIDGET_ID_PATTERN, widget_id)):
        return None
    return WidgetInstall(widget_id, project_uuid, canonical_origin, version)


def widget_portal_origin(install):
    if settings.ENABLE_PORTAL_DOMAIN:
        domain = get_preferred_portal_domain(install.project_uuid)
        return f'https://{domain}' if domain else ''
    url = urlsplit(settings.SEAQA_WEB_SERVICE_URL)
    return f'{url.scheme}://{url.netloc}' if url.scheme in ('http', 'https') and url.hostname else ''


def widget_host_matches(request, install):
    origin = widget_portal_origin(install)
    if not origin or origin == install.allowed_origin or f'{request.scheme}://{request.get_host().lower()}' != origin:
        return False
    if not settings.ENABLE_PORTAL_DOMAIN:
        return True
    domain = getattr(request, 'portal_domain', None)
    return bool(settings.IS_PORTAL_MODE and domain and str(domain.binding.project_uuid) == install.project_uuid)


def widget_policy_allows(portal):
    return bool(portal.get('enable_portal') and portal.get('allow_anonymous') and not portal.get('enable_password_protection'))
