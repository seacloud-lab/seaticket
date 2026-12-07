import json
from unittest.mock import patch

import pytest

from seahub.portal.models import PortalCustomer, PortalCustomDomain, PortalDomainAlias, ProjectExternalUser
from seahub.portal.portal_utils import send_portal_issue_reply_notification


@pytest.fixture
def submitter(real_project):
    project_uuid = str(real_project.uuid)
    customer = PortalCustomer.objects.create(project_uuid=project_uuid, name='Acme')
    return ProjectExternalUser.objects.create(
        project_uuid=project_uuid, customer_id=customer.id, activated=True,
        username='portal-submitter', email='submitter@example.com',
    )


@pytest.mark.parametrize('service_url', ['https://tickets.example.com', 'https://tickets.example.com:invalid'])
def test_reply_notification_links_to_verified_custom_domain(real_project, submitter, settings, mailoutbox, service_url):
    settings.ENABLE_PORTAL_DOMAIN = True
    settings.SEAQA_WEB_SERVICE_URL = service_url
    PortalCustomDomain.objects.create(
        project_uuid=str(real_project.uuid), domain='support.example.com', verified=True,
    )
    issue = {'_pk': 42, 'creator': submitter.username, 'customer_id': submitter.customer_id}

    with patch('seahub.portal.portal_utils.IS_EMAIL_CONFIGURED', True):
        send_portal_issue_reply_notification(real_project, issue, 'Agent')

    assert len(mailoutbox) == 1
    assert 'href="https://support.example.com/my-issues/42/"' in mailoutbox[0].body


@pytest.mark.parametrize('service_url, host, allowed_hosts, expected_origin', [
    ('https://tickets.example.com:8443', None, ['*'], 'https://tickets.example.com:8443'),
    ('https://tickets.example.com', 'support.example.com', ['support.example.com'], 'https://tickets.example.com'),
    ('https://[invalid', 'support.example.com', ['support.example.com'], 'https://support.example.com'),
    ('', None, ['*'], ''),
    ('https://tickets.example.com:invalid', None, ['*'], ''),
    ('http://127.0.0.1', None, ['*'], ''),
    ('http://10.0.0.1', None, ['*'], ''),
    ('http://ticket-service.internal', None, ['*'], ''),
    ('', 'support.example.com', ['*'], ''),
    ('', 'other.example.com', ['*', 'support.example.com'], ''),
    ('', 'other.example.com', ['support.example.com'], ''),
    ('', '127.0.0.1', ['127.0.0.1'], ''),
])
def test_path_reply_notification_uses_trusted_public_origin(
        real_project, submitter, settings, mailoutbox, factory, service_url, host, allowed_hosts, expected_origin):
    settings.ENABLE_PORTAL_DOMAIN = False
    settings.SEAQA_WEB_SERVICE_URL = service_url
    settings.SERVICE_URL = 'https://unused.example.com'
    settings.SITE_ROOT = '/support/'
    settings.ALLOWED_HOSTS = allowed_hosts
    settings.USE_X_FORWARDED_HOST = False
    alias = PortalDomainAlias.objects.ensure_alias(str(real_project.uuid))
    issue = {'_pk': 42, 'creator': submitter.username, 'customer_id': submitter.customer_id}
    request = factory.get('/', secure=True, HTTP_HOST=host, HTTP_X_FORWARDED_HOST='support.example.com') if host else None

    with patch('seahub.portal.portal_utils.IS_EMAIL_CONFIGURED', True):
        send_portal_issue_reply_notification(real_project, issue, 'operator', request=request)

    assert len(mailoutbox) == 1
    if expected_origin:
        assert f'href="{expected_origin}/support/portals/{alias.prefix}/my-issues/42/"' in mailoutbox[0].body
    else:
        assert '/my-issues/42/' not in mailoutbox[0].body


@pytest.mark.parametrize('reason', [
    'own_reply', 'portal_disabled', 'reply_emails_disabled', 'deleted_issue', 'unassigned_issue',
    'disabled_customer', 'inactive_submitter', 'reassigned_submitter',
])
def test_reply_notification_skips_ineligible_submitter(real_project, submitter, reason):
    issue = {'_pk': 42, 'creator': submitter.username, 'customer_id': submitter.customer_id}
    reply_author = 'operator'
    if reason == 'own_reply':
        reply_author = submitter.username
    elif reason == 'portal_disabled':
        real_project.settings = json.dumps({'portal': {'enable_portal': False}})
    elif reason == 'reply_emails_disabled':
        real_project.settings = json.dumps({
            'portal': {'enable_portal': True, 'enable_send_email': True, 'enable_issue_reply_email': False},
        })
    elif reason == 'deleted_issue':
        issue['deleted'] = True
    elif reason == 'unassigned_issue':
        issue['customer_id'] = None
    elif reason == 'disabled_customer':
        PortalCustomer.objects.filter(id=submitter.customer_id).update(status=PortalCustomer.STATUS_DISABLED)
    elif reason == 'inactive_submitter':
        submitter.activated = False
        submitter.save(update_fields=['activated'])
    elif reason == 'reassigned_submitter':
        other_customer = PortalCustomer.objects.create(project_uuid=str(real_project.uuid), name='Other')
        submitter.customer_id = other_customer.id
        submitter.save(update_fields=['customer_id'])

    with patch('seahub.portal.portal_utils.IS_EMAIL_CONFIGURED', True), \
            patch('seahub.portal.portal_utils.send_html_email_with_dj_template') as send:
        send_portal_issue_reply_notification(real_project, issue, reply_author)

    send.assert_not_called()
