import json
from io import BytesIO
from datetime import datetime, timezone
from unittest.mock import Mock, patch

import pytest
import pytz
from django.contrib.auth.models import AnonymousUser
from django.core.cache import cache
from requests.exceptions import ReadTimeout

from seahub.portal.apis import PortalCustomerMemberView, PortalCustomerMembersView, PortalCustomerView, PortalCustomersView, PortalCustomerEmailsView, PortalExternalInvitationsView, \
    PortalExternalLoginSendCodeView, PortalExternalUsersView, PortalIssueCommentsView, PortalIssueView, PortalIssuesView, PortalMyIssuesView, \
    PortalTeamIssuesView, PortalTeamEmailsView, PortalEmailThreadView, PortalEmailAttachmentView, \
    PortalEmailAttachmentsZipView, PortalEmailAttachmentsZipStatusView, PortalEmailAttachmentsZipDownloadView
from seahub.portal.files import PortalFileView
from seahub.portal.models import PortalCustomer, PortalExternalInvitation, ProjectExternalUser
from seahub.portal.views import portal_external_invitation_accept_view
from seahub.project.models import ProjectConnections
from seahub.project.view_utils import view_data_2_sql
from seahub.seadb_models.utils import list_my_portal_issues


def _external_request_user():
    return AnonymousUser()


def _set_external_session(request, project_uuid, username):
    request.session['portal_external_username'] = username
    request.session['portal_external_project_uuid'] = str(project_uuid)


def _mock_customer_email_queries(connection_id, threads, emails=(), *, run_rows=(), run_query_error=None):
    participant_pages = set()

    def query_rows(_project_uuid, sql, *, convert_keys=True, params=None):
        if f'FROM `email_thread_{connection_id}` AS email_thread' in sql:
            limit = int(sql.rsplit(' LIMIT ', 1)[1])
            return {'results': threads[:limit]}
        if f'FROM `email_{connection_id}` ' in sql:
            assert convert_keys is True
            assert sql not in participant_pages, f'Repeated participant page: {sql}'
            participant_pages.add(sql)
            offset, limit = map(int, sql.rsplit(' LIMIT ', 1)[1].split(','))
            thread_ids = set(map(int, sql.split(' IN (', 1)[1].split(')', 1)[0].split(',')))
            matching_emails = [email for email in emails if email['thread_id'] in thread_ids]
            return {'results': matching_emails[offset:offset + limit]}
        if 'FROM `agent_runs`' in sql:
            if run_query_error is not None:
                raise run_query_error
            return {'results': run_rows}
        raise AssertionError(f'Unexpected SQL: {sql}')

    seadb_api = Mock()
    seadb_api.query_rows.side_effect = query_rows
    return seadb_api


@pytest.mark.django_db
class TestPortalCustomersView:

    def test_project_member_can_create_and_list_customer(self, factory, group_project, group_project_member):
        project, _ = group_project
        project_uuid = str(project.uuid)
        request = factory.post(
            f'/api/v1/portal/{project_uuid}/customers/',
            data={'name': 'Acme'},
            format='json',
        )
        request.user = group_project_member

        response = PortalCustomersView.as_view()(request, project_uuid=project_uuid)

        assert response.status_code == 201

        list_request = factory.get(f'/api/v1/portal/{project_uuid}/customers/')
        list_request.user = group_project_member
        list_response = PortalCustomersView.as_view()(list_request, project_uuid=project_uuid)

        assert list_response.status_code == 200
        assert list_response.data['customers'][0]['name'] == 'Acme'

    def test_non_member_cannot_create_customer(self, factory, group_project, auth_user):
        project, _ = group_project
        project_uuid = str(project.uuid)
        request = factory.post(
            f'/api/v1/portal/{project_uuid}/customers/',
            data={'name': 'Acme'},
            format='json',
        )
        request.user = auth_user

        response = PortalCustomersView.as_view()(request, project_uuid=project_uuid)

        assert response.status_code == 403

    def test_create_and_list_customer(self, factory, project_creator, real_project):
        project_uuid = str(real_project.uuid)
        created_at = datetime(2026, 9, 15, 1, 2, 3, tzinfo=timezone.utc)
        updated_at = datetime(2026, 9, 15, 4, 5, 6, tzinfo=timezone.utc)
        expected_created_at = '2026-09-15T01:02:03+00:00'
        expected_updated_at = '2026-09-15T04:05:06+00:00'
        request = factory.post(
            f'/api/v1/portal/{project_uuid}/customers/',
            data={'name': 'Acme', 'email_domain': ' Acme.COM '},
            format='json',
        )
        request.user = project_creator

        with patch('django.db.models.fields.timezone.now', return_value=created_at), \
                patch('seahub.utils.timeutils.current_timezone', pytz.timezone('Asia/Shanghai')):
            response = PortalCustomersView.as_view()(request, project_uuid=project_uuid)

        assert response.status_code == 201
        assert response.data['customer']['name'] == 'Acme'
        assert response.data['customer']['email_domain'] == 'acme.com'
        assert response.data['customer']['created_at'] == expected_created_at
        assert response.data['customer']['updated_at'] == expected_created_at
        assert 'code' not in response.data['customer']

        list_request = factory.get(f'/api/v1/portal/{project_uuid}/customers/')
        list_request.user = project_creator
        list_response = PortalCustomersView.as_view()(list_request, project_uuid=project_uuid)

        assert list_response.status_code == 200
        assert list_response.data['customers'][0]['name'] == 'Acme'
        assert list_response.data['customers'][0]['email_domain'] == 'acme.com'
        assert list_response.data['customers'][0]['created_at'] == expected_created_at
        assert list_response.data['customers'][0]['updated_at'] == expected_created_at
        assert 'member_count' not in list_response.data['customers'][0]

        update_request = factory.put(
            f'/api/v1/portal/{project_uuid}/customers/{response.data["customer"]["id"]}/',
            data={'name': 'Acme Updated'},
            format='json',
        )
        update_request.user = project_creator
        with patch('django.db.models.fields.timezone.now', return_value=updated_at), \
                patch('seahub.utils.timeutils.current_timezone', pytz.timezone('Asia/Shanghai')):
            update_response = PortalCustomerView.as_view()(
                update_request,
                project_uuid=project_uuid,
                customer_id=response.data['customer']['id'],
            )

        assert update_response.status_code == 200
        assert update_response.data['customer']['created_at'] == expected_created_at
        assert update_response.data['customer']['updated_at'] == expected_updated_at

    def test_create_customer_without_members(self, factory, project_creator, real_project):
        project_uuid = str(real_project.uuid)
        request = factory.post(
            f'/api/v1/portal/{project_uuid}/customers/',
            data={'name': 'Acme'},
            format='json',
        )
        request.user = project_creator

        response = PortalCustomersView.as_view()(request, project_uuid=project_uuid)

        assert response.status_code == 201
        assert response.data['customer']['name'] == 'Acme'
        assert response.data['customer']['email_domain'] == ''

    def test_create_customer_with_invalid_email_domain(self, factory, project_creator, real_project):
        request = factory.post(
            f'/api/v1/portal/{real_project.uuid}/customers/',
            data={'name': 'Acme', 'email_domain': 'https://acme.com'},
            format='json',
        )
        request.user = project_creator

        response = PortalCustomersView.as_view()(request, project_uuid=str(real_project.uuid))

        assert response.status_code == 400

    def test_duplicate_name_returns_conflict(self, factory, project_creator, real_project):
        PortalCustomer.objects.create(project_uuid=str(real_project.uuid), name='Acme')
        request = factory.post(
            f'/api/v1/portal/{real_project.uuid}/customers/',
            data={'name': 'Acme'},
            format='json',
        )
        request.user = project_creator

        response = PortalCustomersView.as_view()(request, project_uuid=str(real_project.uuid))

        assert response.status_code == 409

    def test_delete_customer_unassigns_users_without_changing_invitations(self, factory, project_creator, real_project):
        project_uuid = str(real_project.uuid)
        customer = PortalCustomer.objects.create(project_uuid=project_uuid, name='Acme')
        member = ProjectExternalUser.objects.create(
            email='member@example.com', username='member', project_uuid=project_uuid,
            customer_id=customer.id, activated=True,
        )
        invitation = PortalExternalInvitation.objects.add(
            project_creator.username, 'invite@example.com', project_uuid,
        )
        request = factory.delete(f'/api/v1/portal/{project_uuid}/customers/{customer.id}/')
        request.user = project_creator

        seadb_api = Mock()
        seadb_api.query_rows.return_value = {'results': []}
        with patch('seahub.portal.apis.SeaDBAPI', return_value=seadb_api):
            response = PortalCustomerView.as_view()(
                request, project_uuid=project_uuid, customer_id=customer.id
            )

        assert response.status_code == 204
        assert not PortalCustomer.objects.filter(id=customer.id).exists()
        member.refresh_from_db()
        assert member.customer_id is None
        assert PortalExternalInvitation.objects.filter(id=invitation.id).exists()

    def test_delete_customer_soft_deletes_customer_issues(self, factory, project_creator, real_project):
        project_uuid = str(real_project.uuid)
        customer = PortalCustomer.objects.create(project_uuid=project_uuid, name='Acme')
        request = factory.delete(f'/api/v1/portal/{project_uuid}/customers/{customer.id}/')
        request.user = project_creator
        seadb_api = Mock()
        seadb_api.query_rows.return_value = {
            'results': [
                {'_pk': 10, 'linked_ticket': None},
                {'_pk': 11, 'linked_ticket': None},
            ],
        }

        with patch('seahub.portal.apis.SeaDBAPI', return_value=seadb_api), \
                patch('seahub.portal.apis.send_portal_issue_update_msg') as notify:
            response = PortalCustomerView.as_view()(
                request, project_uuid=project_uuid, customer_id=customer.id
            )

        assert response.status_code == 204
        seadb_api.query_rows.assert_called_once()
        query_call = seadb_api.query_rows.call_args
        assert query_call[0][0] == project_uuid
        assert '`customer_id` = %s' % customer.id in query_call[0][1]
        assert 'SET `deleted`=true' in query_call[0][1]
        assert seadb_api.query_rows.call_count == 1
        seadb_api.update_rows.assert_not_called()
        seadb_api.delete_rows.assert_not_called()
        notify.assert_not_called()

    def test_rename_to_duplicate_name_returns_conflict(self, factory, project_creator, real_project):
        PortalCustomer.objects.create(project_uuid=str(real_project.uuid), name='Acme')
        customer = PortalCustomer.objects.create(project_uuid=str(real_project.uuid), name='Beta')
        request = factory.put(
            f'/api/v1/portal/{real_project.uuid}/customers/{customer.id}/',
            data={'name': 'Acme'},
            format='json',
        )
        request.user = project_creator

        response = PortalCustomerView.as_view()(
            request, project_uuid=str(real_project.uuid), customer_id=customer.id
        )

        assert response.status_code == 409

    def test_update_customer_name(self, factory, project_creator, real_project):
        project_uuid = str(real_project.uuid)
        customer = PortalCustomer.objects.create(project_uuid=project_uuid, name='Acme')
        request = factory.put(
            f'/api/v1/portal/{project_uuid}/customers/{customer.id}/',
            data={
                'name': 'Renamed customer',
            },
            format='json',
        )
        request.user = project_creator

        response = PortalCustomerView.as_view()(
            request, project_uuid=project_uuid, customer_id=customer.id
        )

        assert response.status_code == 200
        customer.refresh_from_db()
        assert customer.name == 'Renamed customer'

    def test_update_customer_email_domain(self, factory, project_creator, real_project):
        project_uuid = str(real_project.uuid)
        customer = PortalCustomer.objects.create(
            project_uuid=project_uuid,
            name='Acme',
            email_domain='old.example.com',
        )
        request = factory.put(
            f'/api/v1/portal/{project_uuid}/customers/{customer.id}/',
            data={'email_domain': ' New.Example.COM '},
            format='json',
        )
        request.user = project_creator

        response = PortalCustomerView.as_view()(
            request, project_uuid=project_uuid, customer_id=customer.id
        )

        assert response.status_code == 200
        assert response.data['customer']['email_domain'] == 'new.example.com'
        customer.refresh_from_db()
        assert customer.email_domain == 'new.example.com'

    def test_update_customer_with_invalid_email_domain(self, factory, project_creator, real_project):
        project_uuid = str(real_project.uuid)
        customer = PortalCustomer.objects.create(project_uuid=project_uuid, name='Acme')
        request = factory.put(
            f'/api/v1/portal/{project_uuid}/customers/{customer.id}/',
            data={'email_domain': 'https://example.com'},
            format='json',
        )
        request.user = project_creator

        response = PortalCustomerView.as_view()(
            request, project_uuid=project_uuid, customer_id=customer.id
        )

        assert response.status_code == 400

    def test_customer_detail_lists_active_and_inactive_members(self, factory, project_creator, real_project):
        customer = PortalCustomer.objects.create(project_uuid=str(real_project.uuid), name='Acme')
        ProjectExternalUser.objects.create(
            email='active@example.com', username='active-user', project_uuid=str(real_project.uuid),
            customer_id=customer.id, activated=True,
        )
        ProjectExternalUser.objects.create(
            email='inactive@example.com', username='inactive-user', project_uuid=str(real_project.uuid),
            customer_id=customer.id, activated=False,
        )
        request = factory.get(f'/api/v1/portal/{real_project.uuid}/customers/{customer.id}/')
        request.user = project_creator

        response = PortalCustomerMembersView.as_view()(
            request, project_uuid=str(real_project.uuid), customer_id=customer.id
        )

        assert response.status_code == 200
        assert [member['email'] for member in response.data['members']] == [
            'active@example.com', 'inactive@example.com',
        ]
        assert [member['activated'] for member in response.data['members']] == [True, False]
        assert 'joined_at' not in response.data['members'][0]

    def test_add_and_remove_customer_member(self, factory, project_creator, real_project, settings):
        settings.IS_PORTAL_MODE = True
        customer = PortalCustomer.objects.create(
            project_uuid=str(real_project.uuid), name='Acme'
        )
        member = ProjectExternalUser.objects.create(
            email='member@example.com',
            username='member',
            project_uuid=str(real_project.uuid),
            activated=True,
        )
        members_url = f'/api/v1/portal/{real_project.uuid}/customers/{customer.id}/members/'
        add_request = factory.post(members_url, data={'email': member.email}, format='json')
        add_request.user = project_creator
        with patch('seahub.portal.apis.SeaDBAPI') as seadb_api:
            add_response = PortalCustomerMembersView.as_view()(
                add_request, project_uuid=str(real_project.uuid), customer_id=customer.id
            )

        assert add_response.status_code == 200
        member.refresh_from_db()
        assert member.customer_id == customer.id
        seadb_api.assert_not_called()

        remove_url = f'{members_url}{member.id}/'
        remove_request = factory.delete(remove_url, data={'email': member.email}, format='json')
        remove_request.user = project_creator
        remove_response = PortalCustomerMemberView.as_view()(
            remove_request, project_uuid=str(real_project.uuid), customer_id=customer.id, member_id=member.id
        )

        assert remove_response.status_code == 200
        member.refresh_from_db()
        assert member.customer_id is None
        assert member.activated is True

        colleague = ProjectExternalUser.objects.create(
            email='colleague@example.com',
            username='colleague',
            project_uuid=str(real_project.uuid),
            customer_id=customer.id,
            activated=True,
        )
        issue = {'_pk': 10, 'creator': member.username, 'customer_id': customer.id}
        issue_request = factory.get(f'/api/v1/portal/{real_project.uuid}/issues/10/')
        issue_request.user = _external_request_user()
        _set_external_session(issue_request, real_project.uuid, colleague.username)
        with patch('seahub.portal.apis.get_portal_issue', return_value=(issue, [])), \
                patch('seahub.portal.apis.list_portal_issue_comments_records', return_value=(issue, [], '')):
            issue_response = PortalIssueView.as_view()(
                issue_request, project_uuid=str(real_project.uuid), issue_id=10
            )

        assert issue_response.status_code == 200

        customer_b = PortalCustomer.objects.create(project_uuid=str(real_project.uuid), name='Beta')
        reassign_request = factory.post(
            f'/api/v1/portal/{real_project.uuid}/customers/{customer_b.id}/members/',
            data={'email': member.email},
            format='json',
        )
        reassign_request.user = project_creator
        reassign_response = PortalCustomerMembersView.as_view()(
            reassign_request, project_uuid=str(real_project.uuid), customer_id=customer_b.id
        )

        assert reassign_response.status_code == 200
        member.refresh_from_db()
        assert member.customer_id == customer_b.id
        assert member.activated is True

        issue_request = factory.get(f'/api/v1/portal/{real_project.uuid}/issues/10/')
        issue_request.user = _external_request_user()
        _set_external_session(issue_request, real_project.uuid, member.username)
        with patch('seahub.portal.apis.get_portal_issue', return_value=(issue, [])):
            issue_response = PortalIssueView.as_view()(
                issue_request, project_uuid=str(real_project.uuid), issue_id=10
            )

        assert issue_response.status_code == 404

    def test_add_customer_members_in_bulk(self, factory, project_creator, real_project):
        project_uuid = str(real_project.uuid)
        customer = PortalCustomer.objects.create(project_uuid=project_uuid, name='Acme')
        members = [
            ProjectExternalUser.objects.create(
                email=f'member-{index}@example.com', username=f'member-{index}', project_uuid=project_uuid,
                activated=True,
            )
            for index in range(2)
        ]
        request = factory.post(
            f'/api/v1/portal/{project_uuid}/customers/{customer.id}/members/',
            data={'emails': [member.email for member in members] + ['missing@example.com']},
            format='json',
        )
        request.user = project_creator

        response = PortalCustomerMembersView.as_view()(
            request, project_uuid=project_uuid, customer_id=customer.id
        )

        assert response.status_code == 200
        assert {item['email'] for item in response.data['success']} == {
            member.email for member in members
        }
        assert response.data['failed'] == [{
            'email': 'missing@example.com',
            'error_msg': 'External user not found.',
        }]
        assert ProjectExternalUser.objects.filter(
            id__in=[member.id for member in members], customer_id=customer.id
        ).count() == len(members)

    def test_member_cannot_be_assigned_to_another_customer(self, factory, project_creator, real_project):
        customer_a = PortalCustomer.objects.create(project_uuid=str(real_project.uuid), name='Acme')
        customer_b = PortalCustomer.objects.create(project_uuid=str(real_project.uuid), name='Beta')
        member = ProjectExternalUser.objects.create(
            email='member@example.com',
            username='member',
            project_uuid=str(real_project.uuid),
            customer_id=customer_a.id,
            activated=False,
        )
        request = factory.post(
            f'/api/v1/portal/{real_project.uuid}/customers/{customer_b.id}/members/',
            data={'email': member.email},
            format='json',
        )
        request.user = project_creator

        response = PortalCustomerMembersView.as_view()(
            request, project_uuid=str(real_project.uuid), customer_id=customer_b.id
        )

        assert response.status_code == 409
        member.refresh_from_db()
        assert member.customer_id == customer_a.id
        assert member.activated is False

    def test_invitation_assigns_customer_before_acceptance(self, factory, project_creator, real_project):
        customer = PortalCustomer.objects.create(project_uuid=str(real_project.uuid), name='Acme')
        project_settings = json.loads(real_project.settings) if real_project.settings else {}
        project_settings.setdefault('portal', {})['enable_send_email'] = True
        real_project.settings = json.dumps(project_settings)
        real_project.save(update_fields=['settings'])
        member = ProjectExternalUser.objects.create(
            email='member@example.com',
            username='member',
            project_uuid=str(real_project.uuid),
            activated=False,
        )
        request = factory.post(
            f'/api/v1/portal/{real_project.uuid}/external-invitations/',
            data={'email': member.email, 'name': 'Member', 'customer_id': customer.id},
            format='json',
        )
        request.user = project_creator
        with patch('seahub.portal.apis.IS_EMAIL_CONFIGURED', True), \
                patch.object(PortalExternalInvitation, 'get_link', return_value='https://portal.test/invite'), \
                patch('seahub.portal.apis.send_html_email_with_dj_template', return_value=True):
            response = PortalExternalInvitationsView.as_view()(request, project_uuid=str(real_project.uuid))

        assert response.status_code == 200
        member.refresh_from_db()
        assert member.customer_id == customer.id

        invitation = PortalExternalInvitation.objects.get(email=member.email, project_uuid=str(real_project.uuid))
        accept_request = factory.get(f'/external/accept/{invitation.token}/')
        accept_response = portal_external_invitation_accept_view(
            accept_request, invitation.token, str(real_project.uuid)
        )

        assert accept_response.status_code == 302
        member.refresh_from_db()
        invitation.refresh_from_db()
        assert member.customer_id == customer.id
        assert invitation.accepted_at is not None

        list_request = factory.get(f'/api/v1/portal/{real_project.uuid}/external-invitations/')
        list_request.user = project_creator
        list_response = PortalExternalInvitationsView.as_view()(
            list_request, project_uuid=str(real_project.uuid)
        )
        assert list_response.status_code == 200
        assert 'customer_id' not in list_response.data['invite_list'][0]
        assert 'customer_name' not in list_response.data['invite_list'][0]

    @patch('seahub.portal.apis.IS_EMAIL_CONFIGURED', True)
    def test_activated_customer_member_cannot_receive_another_invitation(self, factory, project_creator, real_project):
        customer = PortalCustomer.objects.create(project_uuid=str(real_project.uuid), name='Acme')
        another_customer = PortalCustomer.objects.create(project_uuid=str(real_project.uuid), name='Beta')
        member = ProjectExternalUser.objects.create(
            email='member@example.com',
            username='member',
            project_uuid=str(real_project.uuid),
            customer_id=customer.id,
            activated=True,
        )
        for data in (
            {'email': member.email, 'name': 'Member'},
            {'email': member.email, 'name': 'Member', 'customer_id': customer.id},
            {'email': member.email, 'name': 'Member', 'customer_id': another_customer.id},
        ):
            request = factory.post(
                f'/api/v1/portal/{real_project.uuid}/external-invitations/',
                data=data,
                format='json',
            )
            request.user = project_creator

            response = PortalExternalInvitationsView.as_view()(request, project_uuid=str(real_project.uuid))

            assert response.status_code == 409

        assert not PortalExternalInvitation.objects.filter(
            email=member.email,
            project_uuid=str(real_project.uuid),
        ).exists()

    def test_inactive_user_can_be_reinvited_to_another_customer_or_unassigned(
        self, factory, project_creator, real_project,
    ):
        project_uuid = str(real_project.uuid)
        customer_a = PortalCustomer.objects.create(project_uuid=project_uuid, name='Acme')
        customer_b = PortalCustomer.objects.create(project_uuid=project_uuid, name='Beta')
        member = ProjectExternalUser.objects.create(
            email='member@example.com', username='member', project_uuid=project_uuid,
            customer_id=customer_a.id, activated=False,
        )
        old_invitation = PortalExternalInvitation.objects.add(
            inviter=project_creator.username, email=member.email, project_uuid=project_uuid,
        )

        response = self._invite(factory, project_creator, project_uuid, {
            'email': member.email, 'name': 'Member', 'customer_id': customer_b.id,
        })

        assert response.status_code == 200
        member.refresh_from_db()
        assert member.customer_id == customer_b.id
        assert PortalExternalInvitation.objects.filter(pk=old_invitation.pk).exists()
        assert PortalExternalInvitation.objects.filter(
            email=member.email, project_uuid=project_uuid, accepted_at__isnull=True,
        ).count() == 2

        response = self._invite(factory, project_creator, project_uuid, {
            'email': member.email, 'name': 'Member',
        })

        assert response.status_code == 200
        member.refresh_from_db()
        assert member.customer_id is None
        assert PortalExternalInvitation.objects.filter(
            email=member.email, project_uuid=project_uuid, accepted_at__isnull=True,
        ).count() == 3

    def test_revoke_invitation_does_not_unassign_user(self, factory, project_creator, real_project):
        project_uuid = str(real_project.uuid)
        customer = PortalCustomer.objects.create(project_uuid=project_uuid, name='Acme')
        member = ProjectExternalUser.objects.create(
            email='member@example.com', username='member', project_uuid=project_uuid,
            customer_id=customer.id, activated=False,
        )
        invitation = PortalExternalInvitation.objects.add(
            inviter=project_creator.username, email=member.email, project_uuid=project_uuid,
        )
        request = factory.delete(
            f'/api/v1/portal/{project_uuid}/external-invitations/{invitation.token}/'
        )
        request.user = project_creator

        response = PortalExternalInvitationsView.as_view()(
            request, project_uuid=project_uuid, token=invitation.token
        )

        assert response.status_code == 200
        member.refresh_from_db()
        assert member.customer_id == customer.id
        assert not PortalExternalInvitation.objects.filter(pk=invitation.pk).exists()

    def test_failed_reinvite_keeps_new_customer_assignment(self, factory, project_creator, real_project):
        project_uuid = str(real_project.uuid)
        customer_a = PortalCustomer.objects.create(project_uuid=project_uuid, name='Acme')
        customer_b = PortalCustomer.objects.create(project_uuid=project_uuid, name='Beta')
        member = ProjectExternalUser.objects.create(
            email='member@example.com', username='member', project_uuid=project_uuid,
            customer_id=customer_a.id, activated=False,
        )

        response = self._invite(factory, project_creator, project_uuid, {
            'email': member.email, 'name': 'Member', 'customer_id': customer_b.id,
        }, email_sent=False)

        assert response.status_code == 500
        member.refresh_from_db()
        assert member.customer_id == customer_b.id
        assert not PortalExternalInvitation.objects.filter(
            email=member.email, project_uuid=project_uuid, accepted_at__isnull=True,
        ).exists()

    def _invite(self, factory, project_creator, project_uuid, data, email_sent=True):
        request = factory.post(
            f'/api/v1/portal/{project_uuid}/external-invitations/',
            data=data,
            format='json',
        )
        request.user = project_creator
        with patch('seahub.portal.apis.IS_EMAIL_CONFIGURED', True), \
                patch.object(PortalExternalInvitation, 'get_link', return_value='https://portal.test/invite'), \
                patch('seahub.portal.apis.send_html_email_with_dj_template', return_value=email_sent):
            return PortalExternalInvitationsView.as_view()(request, project_uuid=str(project_uuid))

    def test_invitation_persists_name_for_new_external_user(self, factory, project_creator, real_project):
        project_uuid = str(real_project.uuid)

        response = self._invite(factory, project_creator, project_uuid, {
            'email': 'new-user@example.com',
            'name': '  Jane Doe  ',
        })

        assert response.status_code == 200
        external_user = ProjectExternalUser.objects.get(email='new-user@example.com', project_uuid=project_uuid)
        assert external_user.name == 'Jane Doe'

    def test_invitation_requires_name(self, factory, project_creator, real_project):
        project_uuid = str(real_project.uuid)

        for data in (
            {'email': 'new-user@example.com'},
            {'email': 'new-user@example.com', 'name': ''},
            {'email': 'new-user@example.com', 'name': '   '},
        ):
            response = self._invite(factory, project_creator, project_uuid, data)

            assert response.status_code == 400
            assert response.data['error_msg'] == 'Name not provided.'
            assert not PortalExternalInvitation.objects.filter(
                email='new-user@example.com',
                project_uuid=project_uuid,
            ).exists()
            assert not ProjectExternalUser.objects.filter(
                email='new-user@example.com',
                project_uuid=project_uuid,
            ).exists()

    def test_invitation_updates_name_on_reinvite(self, factory, project_creator, real_project):
        project_uuid = str(real_project.uuid)
        ProjectExternalUser.objects.create(
            email='member@example.com',
            username='member',
            project_uuid=project_uuid,
            activated=False,
        )

        response = self._invite(factory, project_creator, project_uuid, {
            'email': 'member@example.com',
            'name': 'Jane Doe',
        })

        assert response.status_code == 200
        member = ProjectExternalUser.objects.get(email='member@example.com', project_uuid=project_uuid)
        assert member.name == 'Jane Doe'

    def test_invitation_requires_name_on_reinvite(self, factory, project_creator, real_project):
        project_uuid = str(real_project.uuid)
        ProjectExternalUser.objects.create(
            email='member@example.com',
            username='member',
            project_uuid=project_uuid,
            name='Jane',
            activated=False,
        )

        response = self._invite(factory, project_creator, project_uuid, {'email': 'member@example.com'})

        assert response.status_code == 400
        assert response.data['error_msg'] == 'Name not provided.'
        member = ProjectExternalUser.objects.get(email='member@example.com', project_uuid=project_uuid)
        assert member.name == 'Jane'

    def test_failed_welcome_email_does_not_rename_existing_external_user(
        self, factory, project_creator, real_project,
    ):
        project_uuid = str(real_project.uuid)
        ProjectExternalUser.objects.create(
            email='member@example.com',
            username='member',
            project_uuid=project_uuid,
            name='Jane',
            activated=False,
        )

        response = self._invite(
            factory, project_creator, project_uuid,
            {'email': 'member@example.com', 'name': 'Jane Doe'},
            email_sent=False,
        )

        assert response.status_code == 500
        assert not PortalExternalInvitation.objects.filter(
            email='member@example.com',
            project_uuid=project_uuid,
        ).exists()
        member = ProjectExternalUser.objects.get(email='member@example.com', project_uuid=project_uuid)
        assert member.name == 'Jane'

    def test_invitation_rejects_overlong_name(self, factory, project_creator, real_project):
        project_uuid = str(real_project.uuid)

        response = self._invite(factory, project_creator, project_uuid, {
            'email': 'new-user@example.com',
            'name': 'a' * 256,
        })

        assert response.status_code == 400
        assert not PortalExternalInvitation.objects.filter(
            email='new-user@example.com',
            project_uuid=project_uuid,
        ).exists()
        assert not ProjectExternalUser.objects.filter(
            email='new-user@example.com',
            project_uuid=project_uuid,
        ).exists()

    def test_invitation_rejects_non_string_name(self, factory, project_creator, real_project):
        project_uuid = str(real_project.uuid)

        response = self._invite(factory, project_creator, project_uuid, {
            'email': 'new-user@example.com',
            'name': ['Jane Doe'],
        })

        assert response.status_code == 400
        assert response.data['error_msg'] == 'Name not provided.'
        assert not ProjectExternalUser.objects.filter(
            email='new-user@example.com',
            project_uuid=project_uuid,
        ).exists()

    def test_invitation_does_not_send_email_when_external_user_creation_fails(
        self, factory, project_creator, real_project
    ):
        email = 'new-user@example.com'
        request = factory.post(
            f'/api/v1/portal/{real_project.uuid}/external-invitations/',
            data={'email': email, 'name': 'New User'},
            format='json',
        )
        request.user = project_creator

        with patch('seahub.portal.apis.IS_EMAIL_CONFIGURED', True), \
                patch.object(ProjectExternalUser.objects, 'create', side_effect=Exception('boom')), \
                patch.object(PortalExternalInvitation, 'get_link', return_value='https://portal.test/invite'), \
                patch('seahub.portal.apis.send_html_email_with_dj_template') as send_mail:
            response = PortalExternalInvitationsView.as_view()(request, project_uuid=str(real_project.uuid))

        assert response.status_code == 500
        send_mail.assert_not_called()
        assert not PortalExternalInvitation.objects.filter(
            email=email,
            project_uuid=str(real_project.uuid),
        ).exists()

    def test_failed_invitation_email_cleans_up_new_external_user(
        self, factory, project_creator, real_project
    ):
        email = 'new-user@example.com'
        project_settings = json.loads(real_project.settings) if real_project.settings else {}
        project_settings.setdefault('portal', {})['enable_send_email'] = True
        real_project.settings = json.dumps(project_settings)
        real_project.save(update_fields=['settings'])
        request = factory.post(
            f'/api/v1/portal/{real_project.uuid}/external-invitations/',
            data={'email': email, 'name': 'New User'},
            format='json',
        )
        request.user = project_creator

        with patch('seahub.portal.apis.IS_EMAIL_CONFIGURED', True), \
                patch.object(PortalExternalInvitation, 'get_link', return_value='https://portal.test/invite'), \
                patch('seahub.portal.apis.send_html_email_with_dj_template', return_value=False):
            response = PortalExternalInvitationsView.as_view()(request, project_uuid=str(real_project.uuid))

        assert response.status_code == 500
        assert not ProjectExternalUser.objects.filter(
            email=email,
            project_uuid=str(real_project.uuid),
        ).exists()
        assert not PortalExternalInvitation.objects.filter(
            email=email,
            project_uuid=str(real_project.uuid),
        ).exists()

    def test_invitation_without_welcome_email_keeps_pending_invitation(
        self, factory, project_creator, real_project
    ):
        email = 'new-user@example.com'
        customer = PortalCustomer.objects.create(
            project_uuid=str(real_project.uuid),
            name='Acme',
        )
        project_settings = json.loads(real_project.settings) if real_project.settings else {}
        project_settings.setdefault('portal', {})['enable_send_email'] = False
        real_project.settings = json.dumps(project_settings)
        real_project.save(update_fields=['settings'])
        request = factory.post(
            f'/api/v1/portal/{real_project.uuid}/external-invitations/',
            data={'email': email, 'name': 'New User', 'customer_id': customer.id},
            format='json',
        )
        request.user = project_creator

        with patch.object(PortalExternalInvitation, 'get_link', return_value='https://portal.test/invite'), \
                patch('seahub.portal.apis.send_html_email_with_dj_template') as send_mail:
            response = PortalExternalInvitationsView.as_view()(request, project_uuid=str(real_project.uuid))

        assert response.status_code == 200
        external_user = ProjectExternalUser.objects.get(
            email=email,
            project_uuid=str(real_project.uuid),
        )
        assert external_user.customer_id == customer.id
        assert external_user.activated is False
        invitation = PortalExternalInvitation.objects.get(
            email=email,
            project_uuid=str(real_project.uuid),
        )
        send_mail.assert_not_called()

        accept_request = factory.get(f'/external/accept/{invitation.token}/')
        accept_response = portal_external_invitation_accept_view(
            accept_request, invitation.token, str(real_project.uuid)
        )

        assert accept_response.status_code == 302
        external_user.refresh_from_db()
        invitation.refresh_from_db()
        assert external_user.customer_id == customer.id
        assert external_user.activated is True
        assert invitation.accepted_at is not None

    def test_invitation_acceptance_rolls_back_on_user_update_failure(self, factory, project_creator, real_project):
        customer = PortalCustomer.objects.create(project_uuid=str(real_project.uuid), name='Acme')
        member = ProjectExternalUser.objects.create(
            email='member@example.com',
            username='member',
            project_uuid=str(real_project.uuid),
            activated=False,
        )
        invitation = PortalExternalInvitation.objects.add(
            inviter=project_creator.username,
            email=member.email,
            project_uuid=str(real_project.uuid),
        )
        member.customer_id = customer.id
        member.save(update_fields=['customer_id'])
        request = factory.get(f'/external/accept/{invitation.token}/')
        request.user = _external_request_user()

        with patch.object(ProjectExternalUser, 'save', side_effect=Exception('boom')), \
                patch('seahub.portal.views.render_error', return_value=Mock(status_code=400)):
            response = portal_external_invitation_accept_view(request, invitation.token, str(real_project.uuid))

        assert response.status_code == 400
        member.refresh_from_db()
        invitation.refresh_from_db()
        assert member.customer_id == customer.id
        assert member.activated is False
        assert invitation.accepted_at is None

    def test_invitation_for_disabled_customer_cannot_be_accepted(self, factory, project_creator, real_project):
        customer = PortalCustomer.objects.create(
            project_uuid=str(real_project.uuid),
            name='Acme',
            status=PortalCustomer.STATUS_DISABLED,
        )
        member = ProjectExternalUser.objects.create(
            email='member@example.com',
            username='member',
            project_uuid=str(real_project.uuid),
            customer_id=customer.id,
            activated=False,
        )
        invitation = PortalExternalInvitation.objects.add(
            inviter=project_creator.username,
            email=member.email,
            project_uuid=str(real_project.uuid),
        )
        request = factory.get(f'/external/accept/{invitation.token}/')
        request.user = _external_request_user()

        with patch('seahub.portal.views.render_error', return_value=Mock(status_code=400)):
            response = portal_external_invitation_accept_view(request, invitation.token, str(real_project.uuid))

        assert response.status_code == 400
        member.refresh_from_db()
        invitation.refresh_from_db()
        assert member.activated is False
        assert invitation.accepted_at is None

    def test_external_user_delete_removes_user_and_pending_invitations(self, factory, project_creator, real_project):
        customer = PortalCustomer.objects.create(project_uuid=str(real_project.uuid), name='Acme')
        member = ProjectExternalUser.objects.create(
            email='member@example.com',
            username='member',
            project_uuid=str(real_project.uuid),
            customer_id=customer.id,
            activated=True,
        )
        invitation = PortalExternalInvitation.objects.add(
            inviter=project_creator.username,
            email=member.email,
            project_uuid=str(real_project.uuid),
        )
        request = factory.delete(
            f'/api/v1/portal/{real_project.uuid}/external-users/',
            data={'email': member.email},
            format='json',
        )
        request.user = project_creator

        response = PortalExternalUsersView.as_view()(request, project_uuid=str(real_project.uuid))

        assert response.status_code == 200
        assert not ProjectExternalUser.objects.filter(pk=member.pk).exists()
        assert not PortalExternalInvitation.objects.filter(pk=invitation.pk).exists()

        login_request = factory.post(
            f'/api/v1/portal/{real_project.uuid}/external-login/send-code/',
            data={'email': member.email},
            format='json',
        )
        with patch('seahub.portal.apis.send_html_email_with_dj_template') as send_mail:
            login_response = PortalExternalLoginSendCodeView.as_view()(
                login_request, project_uuid=str(real_project.uuid)
            )

        assert login_response.status_code == 200
        send_mail.assert_not_called()

    def test_external_users_list_returns_name(self, factory, project_creator, real_project):
        project_uuid = str(real_project.uuid)
        ProjectExternalUser.objects.create(
            email='named@example.com',
            username='named-user',
            project_uuid=project_uuid,
            name='Jane Doe',
            activated=True,
        )
        ProjectExternalUser.objects.create(
            email='unnamed@example.com',
            username='unnamed-user',
            project_uuid=project_uuid,
            activated=False,
        )
        request = factory.get(f'/api/v1/portal/{project_uuid}/external-users/')
        request.user = project_creator

        response = PortalExternalUsersView.as_view()(request, project_uuid=project_uuid)

        assert response.status_code == 200
        names_by_email = {user['email']: user['name'] for user in response.data['users']}
        assert names_by_email == {'named@example.com': 'Jane Doe', 'unnamed@example.com': ''}

    def test_customer_members_returns_name(self, factory, project_creator, real_project):
        project_uuid = str(real_project.uuid)
        customer = PortalCustomer.objects.create(project_uuid=project_uuid, name='Acme')
        ProjectExternalUser.objects.create(
            email='member@example.com',
            username='member',
            project_uuid=project_uuid,
            name='Jane Doe',
            customer_id=customer.id,
            activated=True,
        )
        request = factory.get(f'/api/v1/portal/{project_uuid}/customers/{customer.id}/members/')
        request.user = project_creator

        response = PortalCustomerMembersView.as_view()(
            request, project_uuid=project_uuid, customer_id=customer.id
        )

        assert response.status_code == 200
        assert [member['name'] for member in response.data['members']] == ['Jane Doe']

    def test_external_users_list_includes_inactive_customer_members(self, factory, project_creator, real_project):
        customer = PortalCustomer.objects.create(project_uuid=str(real_project.uuid), name='Acme')
        ProjectExternalUser.objects.create(
            email='inactive@example.com',
            username='inactive-user',
            project_uuid=str(real_project.uuid),
            customer_id=customer.id,
            activated=False,
        )
        request = factory.get(f'/api/v1/portal/{real_project.uuid}/external-users/')
        request.user = project_creator

        response = PortalExternalUsersView.as_view()(request, project_uuid=str(real_project.uuid))

        assert response.status_code == 200
        assert response.data['users'] == [{
            'username': 'inactive-user',
            'email': 'inactive@example.com',
            'name': '',
            'activated': False,
            'customer_id': customer.id,
            'customer_name': 'Acme',
        }]


@pytest.mark.django_db
class TestPortalCustomerIssueAccess:

    @pytest.fixture(autouse=True)
    def enable_portal_mode(self, settings, real_project):
        settings.IS_PORTAL_MODE = True

    def test_team_emails_lists_only_customer_threads(self, factory, real_project):
        customer = PortalCustomer.objects.create(project_uuid=str(real_project.uuid), name='Acme')
        member = self._create_external_member(real_project, customer)
        connection = ProjectConnections(
            project_uuid=real_project.uuid,
            name='Support mailbox',
            type='email',
            config='{}',
            modifier=member.username,
            status='{}',
        )
        connection.save()
        request = factory.get(f'/api/v1/portal/{real_project.uuid}/team-emails/')
        request.user = _external_request_user()
        _set_external_session(request, real_project.uuid, member.username)

        thread_table = f'email_thread_{connection.id}'
        thread_results = {'results': [{
            f'{thread_table}._pk': 11,
            f'{thread_table}.title': 'A question',
            f'{thread_table}.modified_time': '2026-01-01',
            'tickets._pk': 23,
            'tickets.state': '0001',
            'tickets.assignees': ['assignee@example.com'],
            'tickets.due_date': '2026-02-01',
        }]}

        def query_rows(_project_uuid, sql, params=None, **_kwargs):
            if 'FROM `agent_runs`' in sql:
                assert params == [f'{connection.id}_11', 'email']
                return {'results': [{
                    'owner_source_id': f'{connection.id}_11',
                    'owner_source_type': 'email',
                    'status': 'completed',
                    'suggestions_status': 'none',
                    'bucket_size': 1,
                }]}
            if 'SELECT `thread_id`, `email_from`, `modified_time`' in sql:
                return {'results': [{
                    'thread_id': 11,
                    'email_from': 'Sender <sender@example.com>',
                }]}
            return thread_results

        seadb_api = Mock()
        seadb_api.query_rows.side_effect = query_rows

        with patch('seahub.portal.apis.SeaDBAPI', return_value=seadb_api), \
                patch('seahub.portal.apis.get_user_common_info', return_value={
                    'email': 'assignee@example.com',
                    'name': 'Assignee Nickname',
                    'avatar_url': '/avatar.png',
                }):
            response = PortalTeamEmailsView.as_view()(request, project_uuid=str(real_project.uuid))

        assert response.status_code == 200
        assert response.data['records'][0]['connection_id'] == connection.id
        assert response.data['records'][0]['_pk'] == 11
        assert 'unread' not in response.data['records'][0]
        assert 'is_replied' not in response.data['records'][0]
        assert response.data['records'][0]['modified_time'] == '2026-01-01'
        assert response.data['records'][0]['title'] == 'A question'
        assert response.data['records'][0]['ticket_pk'] == 23
        assert 'ticket_title' not in response.data['records'][0]
        assert response.data['records'][0]['processing_status'] == 'processed'
        assert 'owner_source_id' not in response.data['records'][0]
        assert response.data['records'][0]['state'] == '0001'
        assert response.data['records'][0]['assignees'] == [{
            'email': 'assignee@example.com',
            'name': 'Assignee Nickname',
            'avatar_url': '/avatar.png',
        }]
        assert response.data['records'][0]['participants'] == [
            'Sender <sender@example.com>',
        ]
        assert response.data['records'][0]['due_date'] == '2026-02-01'

        sql = next(
            call.args[1]
            for call in seadb_api.query_rows.call_args_list
            if ' AS email_thread ' in call.args[1]
        )
        assert f'email_thread.`customer_id` = {customer.id}' in sql
        assert 'email_thread.`unread`' not in sql
        assert 'email_thread.`is_replied`' not in sql
        assert 'LEFT JOIN `tickets` AS ticket ON ticket.`_pk` = email_thread.`linked_ticket`' in sql
        assert 'email_thread.`modified_time` AS' not in sql
        assert 'ticket.`state` AS' not in sql
        assert 'ticket.`assignees` AS' not in sql
        assert 'ticket.`due_date` AS' not in sql

    @pytest.mark.parametrize('run_status, suggestions_status, run_query_error, expected_statuses', [
        ('completed', 'none', None, ['unprocessed', 'processed']),
        ('completed', 'pending', None, ['unprocessed', 'unprocessed']),
        ('failed', 'failed', None, ['unprocessed', 'processed']),
        (None, 'none', None, ['unprocessed', 'unprocessed']),
        pytest.param(
            None, 'none', ConnectionError('no such table: agent_runs'),
            ['unavailable', 'unavailable'], id='missing-run-table',
        ),
        pytest.param(
            None, 'none', ReadTimeout('Run query timed out'),
            ['unavailable', 'unavailable'], id='run-query-timeout',
        ),
    ])
    def test_team_emails_loads_participants_and_statuses_only_for_page(
        self, factory, real_project, run_status, suggestions_status, run_query_error, expected_statuses,
    ):
        customer = PortalCustomer.objects.create(project_uuid=str(real_project.uuid), name='Acme')
        member = self._create_external_member(real_project, customer)
        connections = []
        for name in ('Support mailbox', 'Another mailbox'):
            connection = ProjectConnections(
                project_uuid=real_project.uuid,
                name=name,
                type='email',
                config='{}',
                modifier=member.username,
                status='{}',
            )
            connection.save()
            connections.append(connection)
        request = factory.get(
            f'/api/v1/portal/{real_project.uuid}/team-emails/?start=1&limit=2'
        )
        request.user = _external_request_user()
        _set_external_session(request, real_project.uuid, member.username)
        participant_thread_ids = {}

        def query_rows(_project_uuid, sql, params=None, **_kwargs):
            if 'FROM `agent_runs`' in sql:
                if run_query_error is not None:
                    raise run_query_error
                if run_status is None or 'bucket_size' not in sql:
                    return {'results': []}
                return {'results': [{
                    'owner_source_id': f'{connections[1].id}_11',
                    'owner_source_type': 'email',
                    'status': run_status,
                    'suggestions_status': suggestions_status,
                    'bucket_size': 1,
                }]}
            for index, connection in enumerate(connections):
                if f'FROM `email_thread_{connection.id}` AS email_thread' in sql:
                    return {'results': [
                        {'_pk': 11, 'modified_time': f'2026-01-0{4 - index * 2}'},
                        {'_pk': 12, 'modified_time': f'2026-01-0{3 - index * 2}'},
                    ]}
                if f'FROM `email_{connection.id}` ' in sql:
                    thread_ids_sql = sql.split(' IN (', 1)[1].split(')', 1)[0]
                    thread_ids = [int(value) for value in thread_ids_sql.split(',')]
                    participant_thread_ids.setdefault(connection.id, []).extend(thread_ids)
                    return {'results': [
                        {
                            'thread_id': thread_id,
                            'email_from': f'sender-{connection.id}-{thread_id}@example.com',
                        }
                        for thread_id in thread_ids
                    ]}
            raise AssertionError(f'Unexpected SQL: {sql}')

        seadb_api = Mock()
        seadb_api.query_rows.side_effect = query_rows
        with patch('seahub.portal.apis.SeaDBAPI', return_value=seadb_api):
            response = PortalTeamEmailsView.as_view()(request, project_uuid=str(real_project.uuid))

        assert response.status_code == 200
        assert response.data['has_more'] is True
        assert participant_thread_ids == {connections[0].id: [12], connections[1].id: [11]}
        run_query = next(call for call in seadb_api.query_rows.call_args_list if 'FROM `agent_runs`' in call.args[1])
        assert run_query.kwargs['params'] == [
            f'{connections[0].id}_12', 'email', f'{connections[1].id}_11', 'email',
        ]
        assert [record['processing_status'] for record in response.data['records']] == expected_statuses
        assert [
            (record['connection_id'], record['_pk'], record['participants'])
            for record in response.data['records']
        ] == [
            (connections[0].id, 12, [f'sender-{connections[0].id}-12@example.com']),
            (connections[1].id, 11, [f'sender-{connections[1].id}-11@example.com']),
        ]

    def test_team_emails_rejects_member_without_customer(self, factory, real_project):
        member = ProjectExternalUser.objects.create(
            email='unassigned@example.com', username='unassigned', project_uuid=str(real_project.uuid), activated=True,
        )
        request = factory.get(f'/api/v1/portal/{real_project.uuid}/team-emails/')
        request.user = _external_request_user()
        _set_external_session(request, real_project.uuid, member.username)

        with patch('seahub.portal.apis.SeaDBAPI') as seadb_api:
            response = PortalTeamEmailsView.as_view()(request, project_uuid=str(real_project.uuid))

        assert response.status_code == 403
        seadb_api.assert_not_called()

    def test_team_emails_caps_the_browsable_window(self, factory, real_project):
        customer = PortalCustomer.objects.create(project_uuid=str(real_project.uuid), name='Acme')
        member = self._create_external_member(real_project, customer)
        connection = ProjectConnections(
            project_uuid=real_project.uuid,
            name='Support mailbox',
            type='email',
            config='{}',
            modifier=member.username,
            status='{}',
        )
        connection.save()
        another_connection = ProjectConnections(
            project_uuid=real_project.uuid,
            name='Another mailbox',
            type='email',
            config='{}',
            modifier=member.username,
            status='{}',
        )
        another_connection.save()

        request = factory.get(
            f'/api/v1/portal/{real_project.uuid}/team-emails/?start=9500&limit=1000'
        )
        request.user = _external_request_user()
        _set_external_session(request, real_project.uuid, member.username)

        table_name = f'email_thread_{connection.id}'
        another_table_name = f'email_thread_{another_connection.id}'
        thread_results_by_table = {
            table_name: {'results': [{
                f'{table_name}._pk': record_id,
                f'{table_name}.title': f'Email {record_id}',
                f'{table_name}.modified_time': f'2026-02-{record_id % 28 + 1:02}',
            } for record_id in range(1, 10001)]},
            another_table_name: {'results': [{
                f'{another_table_name}._pk': record_id,
                f'{another_table_name}.title': f'Another email {record_id}',
                f'{another_table_name}.modified_time': f'2026-01-{record_id % 28 + 1:02}',
            } for record_id in range(1, 10001)]},
        }
        participant_thread_ids = []

        def query_rows(_project_uuid, sql, *args, **kwargs):
            if 'FROM `agent_runs`' in sql:
                return {'results': []}
            if 'SELECT `thread_id`, `email_from`, `modified_time`' in sql:
                assert f'FROM `email_{connection.id}` ' in sql
                thread_ids_sql = sql.split(' IN (', 1)[1].split(')', 1)[0]
                participant_thread_ids.extend(int(value) for value in thread_ids_sql.split(','))
                return {'results': []}
            for source_table, result in thread_results_by_table.items():
                if f'FROM `{source_table}` AS email_thread' in sql:
                    return result
            raise AssertionError(f'Unexpected SQL: {sql}')

        seadb_api = Mock()
        seadb_api.query_rows.side_effect = query_rows

        with patch('seahub.portal.apis.SeaDBAPI', return_value=seadb_api):
            response = PortalTeamEmailsView.as_view()(request, project_uuid=str(real_project.uuid))

        assert response.status_code == 200
        assert len(response.data['records']) == 500
        assert response.data['has_more'] is False
        assert participant_thread_ids == [record['_pk'] for record in response.data['records']]

        thread_queries = [
            call.args[1]
            for call in seadb_api.query_rows.call_args_list
            if ' AS email_thread ' in call.args[1]
        ]
        assert len(thread_queries) == 2
        assert all(sql.endswith('LIMIT 10000') for sql in thread_queries)

    def test_team_emails_allows_reload_limit_for_loaded_rows(self, factory, real_project):
        customer = PortalCustomer.objects.create(project_uuid=str(real_project.uuid), name='Acme')
        member = self._create_external_member(real_project, customer)
        connection = ProjectConnections(
            project_uuid=real_project.uuid,
            name='Support mailbox',
            type='email',
            config='{}',
            modifier=member.username,
            status='{}',
        )
        connection.save()

        request = factory.get(f'/api/v1/portal/{real_project.uuid}/team-emails/?limit=2000')
        request.user = _external_request_user()
        _set_external_session(request, real_project.uuid, member.username)

        table_name = f'email_thread_{connection.id}'
        thread_results = {'results': [{
            f'{table_name}._pk': record_id,
            f'{table_name}.title': f'Email {record_id}',
            f'{table_name}.modified_time': '2026-01-01',
        } for record_id in range(1, 2001)]}

        def query_rows(_project_uuid, sql, *args, **kwargs):
            if 'FROM `agent_runs`' in sql or 'SELECT `thread_id`, `email_from`, `modified_time`' in sql:
                return {'results': []}
            return thread_results

        seadb_api = Mock()
        seadb_api.query_rows.side_effect = query_rows

        with patch('seahub.portal.apis.SeaDBAPI', return_value=seadb_api):
            response = PortalTeamEmailsView.as_view()(request, project_uuid=str(real_project.uuid))

        assert response.status_code == 200
        assert len(response.data['records']) == 2000
        assert response.data['has_more'] is False

        thread_sql = next(
            call.args[1]
            for call in seadb_api.query_rows.call_args_list
            if ' AS email_thread ' in call.args[1]
        )
        assert thread_sql.endswith('LIMIT 2001')

    def test_team_emails_offset_past_cap_skips_seadb_query(self, factory, real_project):
        customer = PortalCustomer.objects.create(project_uuid=str(real_project.uuid), name='Acme')
        member = self._create_external_member(real_project, customer)
        request = factory.get(f'/api/v1/portal/{real_project.uuid}/team-emails/?start=10000')
        request.user = _external_request_user()
        _set_external_session(request, real_project.uuid, member.username)

        with patch('seahub.portal.apis.SeaDBAPI') as seadb_api:
            response = PortalTeamEmailsView.as_view()(request, project_uuid=str(real_project.uuid))

        assert response.status_code == 400
        assert response.data['error_msg'] == 'Requested email page exceeds the maximum browsing limit.'
        seadb_api.assert_not_called()

    @pytest.mark.parametrize('run_status, run_query_error, expected_status', [
        ('completed', None, 'processed'),
        (None, None, 'unprocessed'),
        pytest.param(None, ReadTimeout('Run query timed out'), 'unavailable', id='run-query-timeout'),
    ])
    def test_admin_can_list_emails_for_customer(
        self, factory, project_creator, real_project, run_status, run_query_error, expected_status,
    ):
        customer = PortalCustomer.objects.create(project_uuid=str(real_project.uuid), name='Acme')
        connection = ProjectConnections(
            project_uuid=real_project.uuid,
            name='Support mailbox',
            type='email',
            config='{}',
            modifier=project_creator.username,
            status='{}',
        )
        connection.save()
        request = factory.get(f'/api/v1/portal/{real_project.uuid}/customers/{customer.id}/emails/')
        request.user = project_creator
        table_name = f'email_thread_{connection.id}'
        threads = [{
            f'{table_name}._pk': 17,
            f'{table_name}.title': 'Customer question',
            f'{table_name}.modified_time': '2026-01-01',
            'tickets._pk': 29,
            'tickets.state': '0001',
            'tickets.assignees': ['agent@example.com'],
            'tickets.due_date': '2026-02-01',
        }]
        emails = [{'thread_id': 17, 'email_from': 'Customer <customer@example.com>'}]
        run_rows = [{
            'owner_source_id': f'{connection.id}_17',
            'owner_source_type': 'email',
            'status': run_status,
            'suggestions_status': 'none',
            'bucket_size': 1,
        }] if run_status else []
        seadb_api = _mock_customer_email_queries(
            connection.id, threads, emails, run_rows=run_rows, run_query_error=run_query_error,
        )

        with patch('seahub.portal.apis.SeaDBAPI', return_value=seadb_api), \
                patch('seahub.portal.apis.get_user_common_info', return_value={
                    'name': 'Agent', 'avatar_url': '/avatar.png',
                }):
            response = PortalCustomerEmailsView.as_view()(
                request, project_uuid=str(real_project.uuid), customer_id=customer.id,
            )

        assert response.status_code == 200
        assert response.data['records'][0]['_pk'] == 17
        assert response.data['records'][0]['connection_id'] == connection.id
        assert response.data['records'][0]['processing_status'] == expected_status
        assert response.data['records'][0]['ticket_pk'] == 29
        assert response.data['records'][0]['state'] == '0001'
        assert response.data['records'][0]['assignees'] == [{
            'email': 'agent@example.com', 'name': 'Agent', 'avatar_url': '/avatar.png',
        }]
        assert response.data['records'][0]['participants'] == ['Customer <customer@example.com>']
        assert response.data['records'][0]['due_date'] == '2026-02-01'
        sql, = [
            call.args[1] for call in seadb_api.query_rows.call_args_list
            if ' AS email_thread ' in call.args[1]
        ]
        assert f'email_thread.`customer_id` = {customer.id}' in sql
        assert 'ticket.`_pk`, ticket.`state`, ticket.`assignees`, ticket.`due_date`' in sql
        assert 'LEFT JOIN `tickets` AS ticket' in sql

    def test_customer_emails_caps_the_browsable_window(self, factory, project_creator, real_project):
        customer = PortalCustomer.objects.create(project_uuid=str(real_project.uuid), name='Acme')
        connection = ProjectConnections(
            project_uuid=real_project.uuid,
            name='Support mailbox',
            type='email',
            config='{}',
            modifier=project_creator.username,
            status='{}',
        )
        connection.save()
        request = factory.get(
            f'/api/v1/portal/{real_project.uuid}/customers/{customer.id}/emails/?start=9500&limit=1000'
        )
        request.user = project_creator
        table_name = f'email_thread_{connection.id}'
        threads = [{
            f'{table_name}._pk': record_id,
            f'{table_name}.title': f'Email {record_id}',
            f'{table_name}.modified_time': '2026-01-01',
        } for record_id in range(10000, 0, -1)]
        emails = [{'thread_id': 1, 'email_from': 'first@example.com'}] * 10000 + [
            {'thread_id': 2, 'email_from': 'second@example.com'},
        ]
        seadb_api = _mock_customer_email_queries(connection.id, threads, emails)

        with patch('seahub.portal.apis.SeaDBAPI', return_value=seadb_api):
            response = PortalCustomerEmailsView.as_view()(
                request, project_uuid=str(real_project.uuid), customer_id=customer.id,
            )

        assert response.status_code == 200
        records = response.data['records']
        assert [record['_pk'] for record in records] == list(range(500, 0, -1))
        assert response.data['has_more'] is False
        assert all(record['participants'] == [] for record in records[:-2])
        assert records[-2]['participants'] == ['second@example.com']
        assert records[-1]['participants'] == ['first@example.com']

        queries = [call.args[1] for call in seadb_api.query_rows.call_args_list]
        thread_sql, = [sql for sql in queries if ' AS email_thread ' in sql]
        assert thread_sql.endswith('LIMIT 10000')
        participant_queries = [sql for sql in queries if f'FROM `email_{connection.id}` ' in sql]
        assert [sql.rsplit(' LIMIT ', 1)[1] for sql in participant_queries] == ['0, 10000', '10000, 10000']
        thread_ids_sql = ', '.join(str(record['_pk']) for record in records)
        assert all(f'`thread_id` IN ({thread_ids_sql})' in sql for sql in participant_queries)
        run_query, = [
            call for call in seadb_api.query_rows.call_args_list
            if 'FROM `agent_runs`' in call.args[1]
        ]
        assert run_query.kwargs['params'][::2] == [f"{connection.id}_{record['_pk']}" for record in records]

    def test_customer_emails_allows_reload_limit_for_loaded_rows(self, factory, project_creator, real_project):
        customer = PortalCustomer.objects.create(project_uuid=str(real_project.uuid), name='Acme')
        connection = ProjectConnections(
            project_uuid=real_project.uuid,
            name='Support mailbox',
            type='email',
            config='{}',
            modifier=project_creator.username,
            status='{}',
        )
        connection.save()
        request = factory.get(
            f'/api/v1/portal/{real_project.uuid}/customers/{customer.id}/emails/?limit=2000'
        )
        request.user = project_creator
        table_name = f'email_thread_{connection.id}'
        threads = [{
            f'{table_name}._pk': record_id,
            f'{table_name}.title': f'Email {record_id}',
            f'{table_name}.modified_time': '2026-01-01',
        } for record_id in range(2000, 0, -1)]
        seadb_api = _mock_customer_email_queries(connection.id, threads)

        with patch('seahub.portal.apis.SeaDBAPI', return_value=seadb_api):
            response = PortalCustomerEmailsView.as_view()(
                request, project_uuid=str(real_project.uuid), customer_id=customer.id,
            )

        assert response.status_code == 200
        assert len(response.data['records']) == 2000
        assert response.data['has_more'] is False
        thread_sql, = [
            call.args[1] for call in seadb_api.query_rows.call_args_list
            if ' AS email_thread ' in call.args[1]
        ]
        assert thread_sql.endswith('LIMIT 2001')

    def test_customer_emails_offset_past_cap_skips_seadb_query(self, factory, project_creator, real_project):
        customer = PortalCustomer.objects.create(project_uuid=str(real_project.uuid), name='Acme')
        request = factory.get(f'/api/v1/portal/{real_project.uuid}/customers/{customer.id}/emails/?start=10000')
        request.user = project_creator

        with patch('seahub.portal.apis.SeaDBAPI') as seadb_api:
            response = PortalCustomerEmailsView.as_view()(
                request, project_uuid=str(real_project.uuid), customer_id=customer.id,
            )

        assert response.status_code == 400
        assert response.data['error_msg'] == 'Requested email page exceeds the maximum browsing limit.'
        seadb_api.assert_not_called()

    def test_customer_email_list_rejects_non_admin(self, factory, real_project):
        customer = PortalCustomer.objects.create(project_uuid=str(real_project.uuid), name='Acme')
        member = self._create_external_member(real_project, customer)
        request = factory.get(f'/api/v1/portal/{real_project.uuid}/customers/{customer.id}/emails/')
        request.user = _external_request_user()
        _set_external_session(request, real_project.uuid, member.username)

        with patch('seahub.portal.apis.SeaDBAPI') as seadb_api:
            response = PortalCustomerEmailsView.as_view()(
                request, project_uuid=str(real_project.uuid), customer_id=customer.id,
            )

        assert response.status_code == 403
        seadb_api.assert_not_called()

    def test_customer_email_list_rejects_authenticated_non_project_member(
            self, factory, auth_user, real_project):
        customer = PortalCustomer.objects.create(project_uuid=str(real_project.uuid), name='Acme')
        request = factory.get(f'/api/v1/portal/{real_project.uuid}/customers/{customer.id}/emails/')
        request.user = auth_user

        with patch('seahub.portal.apis.SeaDBAPI') as seadb_api:
            response = PortalCustomerEmailsView.as_view()(
                request, project_uuid=str(real_project.uuid), customer_id=customer.id,
            )

        assert response.status_code == 403
        seadb_api.assert_not_called()

    def test_email_thread_detail_returns_only_customer_safe_fields(self, factory, real_project):
        customer = PortalCustomer.objects.create(project_uuid=str(real_project.uuid), name='Acme')
        member = self._create_external_member(real_project, customer)
        connection = ProjectConnections(
            project_uuid=real_project.uuid,
            name='Support mailbox',
            type='email',
            config='{}',
            modifier=member.username,
            status='{}',
        )
        connection.save()
        request = factory.get(f'/api/v1/portal/{real_project.uuid}/emails/{connection.id}/10/')
        request.user = _external_request_user()
        _set_external_session(request, real_project.uuid, member.username)
        seadb_api = Mock()
        seadb_api.query_rows.return_value = {'results': [{'_pk': 10}]}
        record = {'_pk': 10, 'title': 'Question', 'customer_id': customer.id, 'emails': []}
        columns = [{'name': 'customer_id'}, {'name': 'title'}]

        with patch('seahub.portal.apis.SeaDBAPI', return_value=seadb_api), \
                patch('seahub.portal.apis.list_email_record_details', return_value=(record, columns, '')):
            response = PortalEmailThreadView.as_view()(
                request, project_uuid=str(real_project.uuid), connection_id=connection.id, thread_id=10,
            )

        assert response.status_code == 200
        assert 'customer_id' not in response.data['record']
        assert all(column['name'] != 'customer_id' for column in response.data['columns'])
        assert response.data['record']['emails'] == []

    def test_email_thread_detail_is_customer_scoped(self, factory, real_project):
        customer_a = PortalCustomer.objects.create(project_uuid=str(real_project.uuid), name='Acme')
        customer_b = PortalCustomer.objects.create(project_uuid=str(real_project.uuid), name='Beta')
        member = self._create_external_member(real_project, customer_a)
        connection = ProjectConnections(
            project_uuid=real_project.uuid,
            name='Support mailbox',
            type='email',
            config='{}',
            modifier=member.username,
            status='{}',
        )
        connection.save()
        request = factory.get(f'/api/v1/portal/{real_project.uuid}/emails/{connection.id}/10/')
        request.user = _external_request_user()
        _set_external_session(request, real_project.uuid, member.username)
        seadb_api = Mock()
        seadb_api.query_rows.return_value = {'results': []}

        with patch('seahub.portal.apis.SeaDBAPI', return_value=seadb_api), \
                patch('seahub.portal.apis.list_email_record_details') as get_details:
            response = PortalEmailThreadView.as_view()(
                request, project_uuid=str(real_project.uuid), connection_id=connection.id, thread_id=10,
            )

        assert customer_b.id != customer_a.id
        assert response.status_code == 404
        get_details.assert_not_called()

    @pytest.mark.parametrize('download', [False, True])
    def test_email_attachment_download_flag(self, factory, real_project, download):
        customer = PortalCustomer.objects.create(project_uuid=str(real_project.uuid), name='Acme')
        member = self._create_external_member(real_project, customer)
        connection = ProjectConnections(
            project_uuid=real_project.uuid,
            name='Support mailbox',
            type='email',
            config='{}',
            modifier=member.username,
            status='{}',
        )
        connection.save()
        query = '?download=1' if download else ''
        request = factory.get(
            f'/api/v1/portal/{real_project.uuid}/emails/{connection.id}/10/20/attachments/image.png{query}'
        )
        request.user = _external_request_user()
        _set_external_session(request, real_project.uuid, member.username)
        seadb_api = Mock()
        seadb_api.query_rows.side_effect = [
            {'results': [{'_pk': 10}]},
            {'results': [{'_pk': 20}]},
        ]

        with patch('seahub.portal.apis.SeaDBAPI', return_value=seadb_api), \
                patch('seahub.portal.apis.get_connection_file_metadata', return_value={}), \
                patch('seahub.portal.apis.get_connection_file', return_value=BytesIO(b'image')) as get_file:
            response = PortalEmailAttachmentView.as_view()(
                request,
                project_uuid=str(real_project.uuid),
                connection_id=connection.id,
                thread_id=10,
                email_id=20,
                file_path='image.png',
            )

        assert response.status_code == 200
        if download:
            assert response['Content-Disposition'].startswith('attachment')
        else:
            assert 'Content-Disposition' not in response
        assert get_file.called

    def test_portal_zip_task_is_bound_to_customer_email(self, factory, real_project):
        customer = PortalCustomer.objects.create(project_uuid=str(real_project.uuid), name='Acme')
        member = self._create_external_member(real_project, customer)
        connection = ProjectConnections(
            project_uuid=real_project.uuid,
            name='Support mailbox',
            type='email',
            config='{}',
            modifier=member.username,
            status='{}',
        )
        connection.save()
        request = factory.post(f'/api/v1/portal/{real_project.uuid}/emails/{connection.id}/10/20/zip-attachments/')
        request.user = _external_request_user()
        _set_external_session(request, real_project.uuid, member.username)
        seadb_api = Mock()
        seadb_api.query_rows.side_effect = [
            {'results': [{'_pk': 10}]},
            {'results': [{'_pk': 20, 'attachments': ['image.png']}]},
        ]

        with patch('seahub.portal.apis.SeaDBAPI', return_value=seadb_api), \
                patch('seahub.portal.apis.zip_email_attachments', return_value='task-1') as zip_attachments, \
                patch('seahub.portal.apis.cache.set') as cache_set:
            response = PortalEmailAttachmentsZipView.as_view()(
                request,
                project_uuid=str(real_project.uuid),
                connection_id=connection.id,
                thread_id=10,
                email_id=20,
            )

        assert response.status_code == 200
        assert response.data['task_id'] == 'task-1'
        assert zip_attachments.call_args.args[0] == {
            'project_uuid': str(real_project.uuid), 'connection_id': str(connection.id), 'pk': 20,
        }
        assert cache_set.call_args.args[1] == {
            'project_uuid': str(real_project.uuid), 'customer_id': customer.id,
            'connection_id': connection.id, 'thread_id': 10, 'email_id': 20,
        }

    def test_portal_zip_status_rejects_task_from_another_customer(self, factory, real_project):
        customer_a = PortalCustomer.objects.create(project_uuid=str(real_project.uuid), name='Acme')
        customer_b = PortalCustomer.objects.create(project_uuid=str(real_project.uuid), name='Beta')
        member = self._create_external_member(real_project, customer_a)
        connection = ProjectConnections(
            project_uuid=real_project.uuid,
            name='Support mailbox',
            type='email',
            config='{}',
            modifier=member.username,
            status='{}',
        )
        connection.save()
        request = factory.get(
            f'/api/v1/portal/{real_project.uuid}/emails/{connection.id}/10/20/zip-attachments/status/?task_id=task-other-customer'
        )
        request.user = _external_request_user()
        _set_external_session(request, real_project.uuid, member.username)
        task_key = 'portal_email_zip_task:task-other-customer'
        task_context = {
            'project_uuid': str(real_project.uuid), 'customer_id': customer_b.id,
            'connection_id': connection.id, 'thread_id': 10, 'email_id': 20,
        }
        original_cache_get = cache.get

        def get_cached_value(key, default=None, *args, **kwargs):
            if key == task_key:
                return task_context
            return original_cache_get(key, default, *args, **kwargs)

        with patch('seahub.portal.apis.cache.get', side_effect=get_cached_value), \
                patch('seahub.portal.apis.query_io_task_status') as query_status, \
                patch('seahub.portal.apis.SeaDBAPI') as seadb_api:
            response = PortalEmailAttachmentsZipStatusView.as_view()(
                request,
                project_uuid=str(real_project.uuid),
                connection_id=connection.id,
                thread_id=10,
                email_id=20,
            )

        assert response.status_code == 404
        query_status.assert_not_called()
        seadb_api.assert_not_called()

    def test_portal_zip_download_revalidates_customer_email(self, factory, real_project):
        customer_a = PortalCustomer.objects.create(project_uuid=str(real_project.uuid), name='Acme')
        customer_b = PortalCustomer.objects.create(project_uuid=str(real_project.uuid), name='Beta')
        member = self._create_external_member(real_project, customer_a)
        connection = ProjectConnections(
            project_uuid=real_project.uuid,
            name='Support mailbox',
            type='email',
            config='{}',
            modifier=member.username,
            status='{}',
        )
        connection.save()
        request = factory.get(
            f'/api/v1/portal/{real_project.uuid}/emails/{connection.id}/10/20/zip-attachments/download/'
        )
        request.user = _external_request_user()
        _set_external_session(request, real_project.uuid, member.username)
        seadb_api = Mock()
        seadb_api.query_rows.return_value = {'results': []}

        with patch('seahub.portal.apis.SeaDBAPI', return_value=seadb_api), \
                patch('seahub.portal.apis.get_connection_file') as get_file:
            response = PortalEmailAttachmentsZipDownloadView.as_view()(
                request,
                project_uuid=str(real_project.uuid),
                connection_id=connection.id,
                thread_id=10,
                email_id=20,
            )

        assert customer_b.id != customer_a.id
        assert response.status_code == 404
        get_file.assert_not_called()

    def _create_external_member(self, project, customer, username='external-user'):
        return ProjectExternalUser.objects.create(
            email=f'{username}@example.com',
            username=username,
            project_uuid=str(project.uuid),
            customer_id=customer.id,
            activated=True,
        )

    def test_external_issue_creation_uses_server_customer(self, factory, real_project):
        customer = PortalCustomer.objects.create(
            project_uuid=str(real_project.uuid),
            name='Acme',
        )
        member = self._create_external_member(real_project, customer)
        request = factory.post(
            f'/api/v1/portal/{real_project.uuid}/issues/',
            data={'title': 'Need help', 'content': json.dumps({'text': 'Details'})},
            format='multipart',
        )
        request.user = _external_request_user()
        _set_external_session(request, real_project.uuid, member.username)
        seadb_api = Mock()
        seadb_api.get_base_metadata.return_value = {'tables': []}
        seadb_api.insert_rows.return_value = {'pks': [1]}

        with patch('seahub.portal.apis.SeaDBAPI', return_value=seadb_api), \
                patch('seahub.portal.apis.check_ticket_creation_interval', return_value=True), \
                patch('seahub.portal.apis.send_portal_issue_update_msg'):
            response = PortalIssuesView.as_view()(request, project_uuid=str(real_project.uuid))

        assert response.status_code == 201
        inserted_row = seadb_api.insert_rows.call_args[0][2][0]
        assert inserted_row['customer_id'] == customer.id

    def test_team_issues_forces_customer_filter(self, factory, real_project):
        customer = PortalCustomer.objects.create(
            project_uuid=str(real_project.uuid),
            name='Acme',
        )
        member = self._create_external_member(real_project, customer)
        request = factory.post(
            f'/api/v1/portal/{real_project.uuid}/team-issues/',
            data={'view_id': 'open', 'config': json.dumps({'basic_filters': []})},
            format='multipart',
        )
        request.user = _external_request_user()
        _set_external_session(request, real_project.uuid, member.username)

        def list_issues(_seadb, _project_uuid, view_config, _username, _start, _limit):
            assert {
                'column_name': 'customer_id',
                'filter_predicate': 'equal',
                'filter_term': customer.id,
            } in view_config['basic_filters']
            return [{'_pk': 1}], []

        with patch('seahub.portal.apis.list_portal_issues_view_records', side_effect=list_issues):
            response = PortalTeamIssuesView.as_view()(request, project_uuid=str(real_project.uuid))

        assert response.status_code == 200
        assert response.data['records'] == [{'_pk': 1}]

    def test_my_issues_forces_customer_filter(self, factory, real_project):
        customer = PortalCustomer.objects.create(project_uuid=str(real_project.uuid), name='Acme')
        member = self._create_external_member(real_project, customer)
        request = factory.post(
            f'/api/v1/portal/{real_project.uuid}/my-issues/',
            data={'view_id': 'open', 'config': json.dumps({'basic_filters': []})},
            format='multipart',
        )
        request.user = _external_request_user()
        _set_external_session(request, real_project.uuid, member.username)

        def list_issues(_seadb, _project_uuid, _username, _state, _start, _limit, view_config):
            assert {
                'column_name': 'customer_id',
                'filter_predicate': 'equal',
                'filter_term': customer.id,
            } in view_config['basic_filters']
            return [{'_pk': 1}], []

        with patch('seahub.portal.apis.list_my_portal_issues', side_effect=list_issues):
            response = PortalMyIssuesView.as_view()(request, project_uuid=str(real_project.uuid))

        assert response.status_code == 200
        assert response.data['records'] == [{'_pk': 1}]

    def test_team_issues_rejects_internal_user(self, factory, project_creator, real_project):
        request = factory.post(
            f'/api/v1/portal/{real_project.uuid}/team-issues/', data={}, format='multipart'
        )
        request.user = project_creator

        with patch('seahub.portal.apis.list_portal_issues_view_records') as list_issues:
            response = PortalTeamIssuesView.as_view()(request, project_uuid=str(real_project.uuid))

        assert response.status_code == 403
        list_issues.assert_not_called()

    def test_cross_customer_issue_detail_is_hidden(self, factory, real_project):
        customer_a = PortalCustomer.objects.create(
            project_uuid=str(real_project.uuid), name='Acme'
        )
        customer_b = PortalCustomer.objects.create(
            project_uuid=str(real_project.uuid), name='Beta'
        )
        member = self._create_external_member(real_project, customer_a)
        request = factory.get(f'/api/v1/portal/{real_project.uuid}/issues/10/')
        request.user = _external_request_user()
        _set_external_session(request, real_project.uuid, member.username)

        with patch('seahub.portal.apis.get_portal_issue', return_value=({'_pk': 10, 'customer_id': customer_b.id}, [])), \
                patch('seahub.portal.apis.list_portal_issue_comments_records') as detail_query:
            response = PortalIssueView.as_view()(request, project_uuid=str(real_project.uuid), issue_id=10)

        assert response.status_code == 404
        detail_query.assert_not_called()

    def test_external_member_cannot_update_readonly_issue_fields(self, factory, real_project):
        customer = PortalCustomer.objects.create(
            project_uuid=str(real_project.uuid), name='Acme'
        )
        member = self._create_external_member(real_project, customer)
        request = factory.put(
            f'/api/v1/portal/{real_project.uuid}/issues/10/',
            data={'priority': 5},
            format='json',
        )
        request.user = _external_request_user()
        _set_external_session(request, real_project.uuid, member.username)
        seadb_api = Mock()

        with patch('seahub.portal.apis.SeaDBAPI', return_value=seadb_api), \
                patch('seahub.portal.apis.get_portal_issue', return_value=({
                    '_pk': 10, 'customer_id': customer.id, 'creator': member.username,
                }, {})):
            response = PortalIssueView.as_view()(
                request, project_uuid=str(real_project.uuid), issue_id=10
            )

        assert response.status_code == 403
        seadb_api.update_rows.assert_not_called()

    def test_same_customer_member_can_comment(self, factory, real_project):
        customer = PortalCustomer.objects.create(
            project_uuid=str(real_project.uuid), name='Acme'
        )
        member = self._create_external_member(real_project, customer, username='commenter')
        request = factory.post(
            f'/api/v1/portal/{real_project.uuid}/issues/10/comments/',
            data={'content': json.dumps({'text': 'We see this too'})},
            format='multipart',
        )
        request.user = _external_request_user()
        _set_external_session(request, real_project.uuid, member.username)
        seadb_api = Mock()
        seadb_api.insert_rows.return_value = {'pks': [20]}
        seadb_api.query_rows.return_value = {'results': [{'count': 1}]}

        with patch('seahub.portal.apis.SeaDBAPI', return_value=seadb_api), \
                patch('seahub.portal.apis.get_portal_issue', return_value=({'_pk': 10, 'customer_id': customer.id}, [])), \
                patch('seahub.portal.apis.check_portal_issue_comment_creation_interval', return_value=True):
            response = PortalIssueCommentsView.as_view()(
                request, project_uuid=str(real_project.uuid), issue_id=10
            )

        assert response.status_code == 201
        inserted_comment = seadb_api.insert_rows.call_args[0][2][0]
        assert inserted_comment['creator'] == member.username

    def test_external_creator_cannot_delete_own_issue(self, factory, real_project):
        customer = PortalCustomer.objects.create(
            project_uuid=str(real_project.uuid), name='Acme'
        )
        member = self._create_external_member(real_project, customer, username='issue-owner')
        request = factory.delete(f'/api/v1/portal/{real_project.uuid}/issues/10/')
        request.user = _external_request_user()
        _set_external_session(request, real_project.uuid, member.username)
        response = PortalIssueView.as_view()(
            request, project_uuid=str(real_project.uuid), issue_id=10
        )

        assert response.status_code == 403

    def test_disabled_customer_loses_issue_permission(self, factory, real_project):
        customer = PortalCustomer.objects.create(
            project_uuid=str(real_project.uuid),
            name='Acme',
            status=PortalCustomer.STATUS_DISABLED,
        )
        member = self._create_external_member(real_project, customer)
        request = factory.post(f'/api/v1/portal/{real_project.uuid}/team-issues/', data={}, format='multipart')
        request.user = _external_request_user()
        _set_external_session(request, real_project.uuid, member.username)

        response = PortalTeamIssuesView.as_view()(request, project_uuid=str(real_project.uuid))

        assert response.status_code == 403

    def test_removed_member_loses_issue_permission(self, factory, real_project):
        customer = PortalCustomer.objects.create(project_uuid=str(real_project.uuid), name='Acme')
        member = self._create_external_member(real_project, customer)
        member.customer_id = None
        member.save(update_fields=['customer_id'])
        request = factory.post(f'/api/v1/portal/{real_project.uuid}/team-issues/', data={}, format='multipart')
        request.user = _external_request_user()
        _set_external_session(request, real_project.uuid, member.username)

        response = PortalTeamIssuesView.as_view()(request, project_uuid=str(real_project.uuid))

        assert response.status_code == 403

    def test_unassigned_external_user_cannot_access_issue_detail_route(self, factory, real_project):
        member = ProjectExternalUser.objects.create(
            email='unassigned@example.com',
            username='unassigned-user',
            project_uuid=str(real_project.uuid),
            activated=True,
        )
        request = factory.get(f'/api/v1/portal/{real_project.uuid}/issues/10/')
        request.user = _external_request_user()
        _set_external_session(request, real_project.uuid, member.username)

        with patch('seahub.portal.apis.get_portal_issue') as get_issue:
            response = PortalIssueView.as_view()(
                request,
                project_uuid=str(real_project.uuid),
                issue_id=10,
            )

        assert response.status_code == 403
        get_issue.assert_not_called()

    def test_cross_customer_attachment_is_hidden(self, factory, real_project):
        customer_a = PortalCustomer.objects.create(
            project_uuid=str(real_project.uuid), name='Acme'
        )
        customer_b = PortalCustomer.objects.create(
            project_uuid=str(real_project.uuid), name='Beta'
        )
        member = self._create_external_member(real_project, customer_a)
        request = factory.get(
            f'/file/portal/{real_project.uuid}/portal/portal-issues/10/private.png'
        )
        request.user = _external_request_user()
        _set_external_session(request, real_project.uuid, member.username)

        with patch('seahub.portal.files.get_portal_issue', return_value=({'_pk': 10, 'customer_id': customer_b.id}, [])), \
                patch('seahub.portal.files.get_project_file_metadata') as file_head:
            response = PortalFileView.as_view()(
                request,
                project_uuid=str(real_project.uuid),
                file_path='portal/portal-issues/10/private.png',
            )

        assert response.status_code == 404
        file_head.assert_not_called()


def test_customer_id_is_not_returned_as_a_visible_issue_column():
    seadb_api = Mock()
    seadb_api.query_rows.return_value = {
        'results': [{'_pk': 1, 'title': 'Need help'}],
    }
    columns = [
        {'name': '_pk'},
        {'name': 'title'},
        {'name': 'state'},
        {'name': 'customer_id'},
    ]

    with patch('seahub.seadb_models.utils.get_seadb_table_columns', return_value=columns), \
            patch('seahub.seadb_models.utils.view_data_2_sql', return_value='SELECT ...') as view_data_2_sql_mock:
        records, visible_columns = list_my_portal_issues(
            seadb_api, 'project-uuid', 'external-user', 'open', 0, 100, {}
        )

    assert records == [{'_pk': 1, 'title': 'Need help'}]
    assert [column['name'] for column in visible_columns] == ['_pk', 'title', 'state']
    display_columns = view_data_2_sql_mock.call_args.args[1]
    assert [column['name'] for column in display_columns] == ['_pk', 'title', 'state', 'customer_id']
    result_columns = view_data_2_sql_mock.call_args.args[-1]
    assert [column['name'] for column in result_columns] == ['_pk', 'title', 'state']


def test_portal_issue_query_uses_customer_id_without_returning_it():
    columns = [
        {'name': '_pk', 'type': 'int64'},
        {'name': 'customer_id', 'type': 'int64'},
    ]
    sql = view_data_2_sql(
        'portal_issues',
        columns,
        {'basic_filters': [{'column_name': 'customer_id', 'filter_predicate': 'equal', 'filter_term': 7}]},
        '',
        0,
        100,
        [columns[0]],
    )

    assert 'SELECT `_pk` FROM `portal_issues`' in sql
    assert '`customer_id` = 7' in sql


@pytest.mark.django_db
def test_bulk_issue_update_only_applies_explicitly_supported_fields(factory, project_creator, real_project):
    request = factory.put(
        f'/api/v1/portal/{real_project.uuid}/issues/',
        data={'issues_data': [{'row_id': 10, 'row': {
            'title': 'Updated', 'customer_id': 99, 'state': 'closed', 'substate': 'Resolved',
        }}]},
        format='json',
    )
    request.user = project_creator
    seadb_api = Mock()
    seadb_api.query_rows.return_value = {'results': [{'_pk': 10, 'title': 'Original'}]}

    with patch('seahub.portal.apis.SeaDBAPI', return_value=seadb_api), \
            patch('seahub.portal.apis.send_portal_issue_update_msg'):
        response = PortalIssuesView.as_view()(request, project_uuid=str(real_project.uuid))

    assert response.status_code == 200
    updated_row = seadb_api.update_rows.call_args[0][2][0]['row']
    assert updated_row['state'] == 'closed'
    assert updated_row['substate'] == 'Resolved'
    assert 'title' not in updated_row
    assert 'customer_id' not in updated_row
