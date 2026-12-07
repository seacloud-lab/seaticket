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


@pytest.mark.parametrize('service_url, expected_scheme', [
    ('', 'https'),
    ('https://tickets.example.com', 'https'),
    ('https://tickets.example.com:invalid', 'https'),
    ('http://seaticket.internal', 'http'),
])
def test_reply_notification_links_to_verified_custom_domain(
        real_project, submitter, settings, mailoutbox, service_url, expected_scheme):
    settings.ENABLE_PORTAL_DOMAIN = True
    settings.SEAQA_WEB_SERVICE_URL = service_url
    PortalCustomDomain.objects.create(
        project_uuid=str(real_project.uuid), domain='support.example.com', verified=True,
    )
    issue = {'_pk': 42, 'creator': submitter.username, 'customer_id': submitter.customer_id}

    with patch('seahub.portal.portal_utils.IS_EMAIL_CONFIGURED', True):
        send_portal_issue_reply_notification(real_project, issue, 'Agent')

    assert len(mailoutbox) == 1
    assert f'href="{expected_scheme}://support.example.com/my-issues/42/"' in mailoutbox[0].body


@pytest.mark.parametrize('service_url, expected_origin', [
    ('https://tickets.example.com', 'https://tickets.example.com'),
    ('https://tickets.example.com:8443', 'https://tickets.example.com:8443'),
])
def test_path_reply_notification_uses_shared_public_base(
        real_project, submitter, settings, mailoutbox, service_url, expected_origin):
    settings.ENABLE_PORTAL_DOMAIN = False
    settings.SEAQA_WEB_SERVICE_URL = service_url
    settings.SITE_ROOT = '/support/'
    alias = PortalDomainAlias.objects.ensure_alias(str(real_project.uuid))
    issue = {'_pk': 42, 'creator': submitter.username, 'customer_id': submitter.customer_id}

    with patch('seahub.portal.portal_utils.IS_EMAIL_CONFIGURED', True):
        send_portal_issue_reply_notification(real_project, issue, 'operator')

    assert len(mailoutbox) == 1
    assert f'href="{expected_origin}/support/portals/{alias.prefix}/my-issues/42/"' in mailoutbox[0].body


@pytest.mark.parametrize('service_url', [
    '',
    'https://[invalid',
    'https://tickets.example.com:invalid',
    'http://127.0.0.1',
    'http://10.0.0.1',
    'http://ticket-service.internal',
])
def test_path_reply_notification_omits_link_without_trusted_public_base(
        real_project, submitter, settings, mailoutbox, caplog, service_url):
    settings.ENABLE_PORTAL_DOMAIN = False
    settings.SEAQA_WEB_SERVICE_URL = service_url
    settings.SERVICE_URL = 'https://unused.example.com'
    settings.SITE_ROOT = '/support/'
    PortalDomainAlias.objects.ensure_alias(str(real_project.uuid))
    issue = {'_pk': 42, 'creator': submitter.username, 'customer_id': submitter.customer_id}

    with patch('seahub.portal.portal_utils.IS_EMAIL_CONFIGURED', True):
        send_portal_issue_reply_notification(real_project, issue, 'operator')

    assert len(mailoutbox) == 1
    assert '/my-issues/42/' not in mailoutbox[0].body
    assert 'Portal issue reply notification has no issue link.' in caplog.messages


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
