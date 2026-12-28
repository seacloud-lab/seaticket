import json
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock, MagicMock, patch

import pytest
from django.contrib.auth.models import AnonymousUser
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.cache import cache
from django.core import mail

from seahub.project.models import Projects
from seahub.portal.apis import (
    PortalKnowledgeBaseRecordsView,
    PortalKnowledgeBaseRecordView,
    PortalKnowledgeBaseViewsView,
    PortalUserListView,
    PortalBackgroundImageView,
    PortalLogoView,
    PortalSettingsView,
    PortalTagsView,
    PortalIssuesView,
    PortalIssueCommentsView,
    PortalIssueView,
    PortalIssueMetadataView,
    PortalMyIssuesView,
    PortalIssueTrashAPIView,
    PortalCustomDomainTLSAskView,
    PortalCustomDomainVerificationView,
    PortalExternalInvitationsView,
    PortalCustomDomainView,
    PortalDomainAliasView,
    PortalPreviewTokenView,
    PortalExternalLoginSendCodeView,
    SQLGeneratorOptionInvalidError,
)
from seahub.portal.models import PortalCustomer, PortalCustomDomain, PortalDomainAlias, PortalExternalInvitation, \
    ProjectExternalUser, get_portal_tls_ask_cache_key
from seahub.portal.utils import load_portal_preview_token
from seahub.portal.portal_issue_types import PortalIssueTypeAPIView
from seahub.portal.portal_issue_substates import PortalIssueSubstateAPIView
from seahub.portal.files import PortalFileView
from seahub.constants import PORTAL_WELCOME_EMAIL_CONTENT, PORTAL_WELCOME_EMAIL_SUBJECT, \
    PORTAL_WELCOME_EMAIL_CONTENT_MAX_LENGTH, PORTAL_WELCOME_EMAIL_SUBJECT_MAX_LENGTH, \
    PORTAL_EXTERNAL_LINK_URL_MAX_LENGTH
from seahub.group.models import GroupUser
from seahub.organizations.models import OrgGroup
from seahub.project.models import Workspaces


def _set_portal_settings(project, *, enable_portal=True, allow_anonymous=False,
                         enable_password_protection=False, password=None,
                         enable_send_email=None, welcome_email_subject=None,
                         welcome_email_content=None, portal_name=None):
    settings_dict = json.loads(project.settings) if project.settings else {}
    portal = settings_dict.get('portal', {})
    portal['enable_portal'] = bool(enable_portal)
    portal['allow_anonymous'] = bool(allow_anonymous)
    portal['enable_password_protection'] = bool(enable_password_protection)
    if password is not None:
        portal['password'] = password
    if enable_send_email is not None:
        portal['enable_send_email'] = bool(enable_send_email)
    if welcome_email_subject is not None:
        portal['welcome_email_subject'] = welcome_email_subject
    if welcome_email_content is not None:
        portal['welcome_email_content'] = welcome_email_content
    if portal_name is not None:
        portal['portal_name'] = portal_name
    settings_dict['portal'] = portal
    project.settings = json.dumps(settings_dict)
    project.save(update_fields=['settings'])


@pytest.mark.parametrize('view', [PortalLogoView, PortalBackgroundImageView])
def test_deleted_project_public_assets_are_unavailable(factory, real_project, view):
    real_project.deleted = True
    real_project.save(update_fields=['deleted'])
    request = factory.get('/')
    with patch('seahub.portal.apis.get_project_file_metadata') as metadata:
        response = view.as_view()(request, project_uuid=str(real_project.uuid))
    assert response.status_code == 404
    metadata.assert_not_called()


@pytest.mark.parametrize('is_file', [False, True])
def test_deleted_project_rejects_portal_data_and_files(factory, real_project, project_creator, is_file):
    real_project.deleted = True
    real_project.save(update_fields=['deleted'])
    request = factory.get('/')
    request.user = project_creator
    kwargs = {'project_uuid': str(real_project.uuid)}
    view = PortalTagsView
    if is_file:
        view = PortalFileView
        kwargs['file_path'] = 'attachments/knowledgebase/1/image.png'

    response = view.as_view()(request, **kwargs)

    assert response.status_code == 403


class TestPortalIssuesView:

    def test_post_missing_title(self, factory, project_creator, real_project):
        project = real_project
        request = factory.post(f"/api/v1/portal/{project.uuid}/issues/", data={'content': json.dumps({'text': 'x'})}, format='multipart')
        request.user = project_creator

        resp = PortalIssuesView.as_view()(request, project_uuid=project.uuid)

        assert resp.status_code == 400

    def test_post_missing_content(self, factory, project_creator, real_project):
        project = real_project
        request = factory.post(f"/api/v1/portal/{project.uuid}/issues/", data={'title': 't'}, format='multipart')
        request.user = project_creator

        resp = PortalIssuesView.as_view()(request, project_uuid=project.uuid)

        assert resp.status_code == 400

    def test_post_invalid_content_json(self, factory, project_creator, real_project):
        project = real_project
        request = factory.post(f"/api/v1/portal/{project.uuid}/issues/", data={'title': 't', 'content': '{'}, format='multipart')
        request.user = project_creator

        resp = PortalIssuesView.as_view()(request, project_uuid=project.uuid)

        assert resp.status_code == 400

    def test_post_priority_invalid(self, factory, project_creator, real_project):
        project = real_project
        data = {'title': 't', 'content': json.dumps({'text': 'x'}), 'priority': 'x'}
        request = factory.post(f"/api/v1/portal/{project.uuid}/issues/", data=data, format='multipart')
        request.user = project_creator

        resp = PortalIssuesView.as_view()(request, project_uuid=project.uuid)

        assert resp.status_code == 400

    def test_post_creation_interval(self, factory, project_creator, real_project):
        project = real_project
        data = {'title': 't', 'content': json.dumps({'text': 'x'})}
        request = factory.post(f"/api/v1/portal/{project.uuid}/issues/", data=data, format='multipart')
        request.user = project_creator

        with patch('seahub.portal.apis.SeaDBAPI', return_value=Mock()), \
                patch('seahub.portal.apis.check_ticket_creation_interval', return_value=False):
            resp = PortalIssuesView.as_view()(request, project_uuid=str(project.uuid))

        assert resp.status_code == 429

    def test_post_upload_files_failed(self, factory, project_creator, real_project):
        project = real_project
        content = {'text': 'x', 'images': ['http://x/a.png']}
        data = {'title': 't', 'content': json.dumps(content)}
        request = factory.post(f"/api/v1/portal/{project.uuid}/issues/", data=data, format='multipart')
        request.user = project_creator

        with patch('seahub.portal.apis.SeaDBAPI', return_value=Mock()), \
                patch('seahub.portal.apis.check_ticket_creation_interval', return_value=True), \
                patch('seahub.portal.apis.upload_portal_files', side_effect=Exception('boom')):
            resp = PortalIssuesView.as_view()(request, project_uuid=str(project.uuid))

        assert resp.status_code == 500

    def test_post_insert_rows_returns_bad_pks(self, factory, project_creator, real_project):
        project = real_project
        data = {'title': 't', 'content': json.dumps({'text': 'x'})}
        request = factory.post(f"/api/v1/portal/{project.uuid}/issues/", data=data, format='multipart')
        request.user = project_creator

        seadb_api = Mock()
        seadb_api.insert_rows.return_value = {'pks': []}

        with patch('seahub.portal.apis.SeaDBAPI', return_value=seadb_api), \
                patch('seahub.portal.apis.check_ticket_creation_interval', return_value=True):
            resp = PortalIssuesView.as_view()(request, project_uuid=str(project.uuid))

        assert resp.status_code == 500

    def test_post_internal_error(self, factory, project_creator, real_project):
        project = real_project
        data = {'title': 't', 'content': json.dumps({'text': 'x'})}
        request = factory.post(f"/api/v1/portal/{project.uuid}/issues/", data=data, format='multipart')
        request.user = project_creator

        seadb_api = Mock()
        seadb_api.insert_rows.side_effect = Exception('boom')

        with patch('seahub.portal.apis.SeaDBAPI', return_value=seadb_api), \
                patch('seahub.portal.apis.check_ticket_creation_interval', return_value=True):
            resp = PortalIssuesView.as_view()(request, project_uuid=str(project.uuid))

        assert resp.status_code == 500

    def test_post_success(self, factory, project_creator, real_project):
        project = real_project
        content = {'text': 'x', 'images': ['http://x/a.png']}
        data = {'title': 't', 'content': json.dumps(content), 'priority': '3', 'tags': json.dumps(['a'])}
        request = factory.post(f"/api/v1/portal/{project.uuid}/issues/", data=data, format='multipart')
        request.user = project_creator

        seadb_api = Mock()
        seadb_api.insert_rows.return_value = {'pks': [1]}

        with patch('seahub.portal.apis.SeaDBAPI', return_value=seadb_api), \
                patch('seahub.portal.apis.check_ticket_creation_interval', return_value=True), \
                patch('seahub.portal.apis.upload_portal_files', return_value={'http://x/a.png': 's3://a'}), \
                patch('seahub.portal.apis.replace_file_url_in_content', return_value='x'), \
                patch('seahub.portal.apis.send_portal_issue_update_msg'), \
                patch('seahub.portal.apis.send_portal_issue_data_update_msg') as send_data_event:
            resp = PortalIssuesView.as_view()(request, project_uuid=str(project.uuid))

        assert resp.status_code == 201
        assert resp.data['portal_issue']['_pk'] == 1
        insert_row = seadb_api.insert_rows.call_args[0][2][0]
        assert 'assignees' not in insert_row
        assert 'due_date' not in insert_row
        send_data_event.assert_called_once_with(
            str(project.uuid),
            1,
            event={
                'type': 'portal_issue_added',
                'new_value': resp.data['portal_issue'],
            },
        )


class TestPortalIssueCommentsView:

    @pytest.mark.parametrize('mail_error, service_url, allowed_hosts, expected_origin', [
        (False, 'https://support.example.com:9443', ['reply.example.com'], 'https://support.example.com:9443'),
        (True, 'https://support.example.com:9443', ['*'], 'https://support.example.com:9443'),
        (False, '', ['reply.example.com'], None),
        (False, '', ['*'], None),
    ])
    def test_post_notifies_submitter_even_with_welcome_emails_disabled(
            self, factory, project_creator, real_project, settings, mailoutbox,
            mail_error, service_url, allowed_hosts, expected_origin):
        project = real_project
        project_uuid = str(project.uuid)
        settings.ENABLE_PORTAL_DOMAIN = False
        settings.SEAQA_WEB_SERVICE_URL = service_url
        settings.SITE_ROOT = '/support/'
        settings.ALLOWED_HOSTS = allowed_hosts
        settings.USE_X_FORWARDED_HOST = True
        settings.SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
        _set_portal_settings(project, portal_name='Acme Support', enable_send_email=False)
        PortalDomainAlias.objects.ensure_alias(project_uuid)
        alias = PortalDomainAlias.objects.get_by_project_uuid(project_uuid)
        customer = PortalCustomer.objects.create(project_uuid=project_uuid, name='Acme')
        submitter = ProjectExternalUser.objects.create(
            project_uuid=project_uuid, customer_id=customer.id, activated=True,
            username='portal-submitter', email='submitter@example.com',
        )
        ProjectExternalUser.objects.create(
            project_uuid=project_uuid, customer_id=customer.id, activated=True,
            username='portal-colleague', email='colleague@example.com',
        )
        issue = {'_pk': 42, 'title': 'Portal <report>', 'creator': submitter.username, 'customer_id': customer.id}
        request = factory.post(
            f"/api/v1/portal/{project.uuid}/issues/42/comments/",
            data={'content': json.dumps({'text': 'More details'})},
            format='multipart',
            HTTP_HOST='reply.example.com',
            HTTP_X_FORWARDED_HOST='reply.example.com:9443',
            HTTP_X_FORWARDED_PROTO='https',
        )
        request.user = project_creator
        seadb_api = Mock()
        seadb_api.insert_rows.return_value = {'pks': [9]}
        seadb_api.query_rows.return_value = {'results': [{'count': 1}]}

        with patch('seahub.portal.apis.SeaDBAPI', return_value=seadb_api), \
                patch(
                    'seahub.portal.apis.get_portal_issue', return_value=(issue, None),
                ), \
                patch(
                    'seahub.portal.apis.check_portal_issue_comment_creation_interval',
                    return_value=True,
                ), \
                patch(
                    'seahub.portal.apis.send_portal_issue_data_update_msg'
                ) as send_data_event, \
                patch('seahub.portal.portal_utils.IS_EMAIL_CONFIGURED', True), \
                patch.object(
                    mail.EmailMessage, 'send',
                    autospec=True, side_effect=OSError('SMTP unavailable') if mail_error else mail.EmailMessage.send,
                ) as send:
            resp = PortalIssueCommentsView.as_view()(
                request,
                project_uuid=project_uuid,
                issue_id='42',
            )

        assert resp.status_code == 201
        send_data_event.assert_called_once_with(
            project_uuid,
            42,
            event={
                'type': 'portal_issue_comment_added',
                'new_value': {
                    '_pk': 9,
                    'issue_id': 42,
                    'creator': project_creator.username,
                    'content': 'More details',
                    'created_time': resp.data['comment']['created_time'],
                    'modified_time': resp.data['comment']['modified_time'],
                    'deleted': False,
                    'via_agent': False,
                },
            },
        )
        if not expected_origin:
            send.assert_not_called()
            assert not mailoutbox
            return

        send.assert_called_once()
        if mail_error:
            assert not mailoutbox
        else:
            assert len(mailoutbox) == 1
            message = mailoutbox[0]
            assert message.to == [submitter.email]
            assert message.subject == 'Your issue has a new reply'
            assert message.content_subtype == 'html'
            assert '#42 Portal &lt;report&gt;' in message.body
            issue_path = f'/support/portals/{alias.prefix}/my-issues/42/'
            assert f'href="{expected_origin}{issue_path}"' in message.body
            assert 'More details' not in message.body

    def test_failed_comment_insert_does_not_notify(self, factory, project_creator, real_project):
        project_uuid = str(real_project.uuid)
        request = factory.post(
            f'/api/v1/portal/{project_uuid}/issues/42/comments/',
            data={'content': json.dumps({'text': 'Reply'})},
            format='multipart',
        )
        request.user = project_creator
        seadb_api = Mock()
        seadb_api.insert_rows.return_value = {'pks': []}
        with patch('seahub.portal.apis.SeaDBAPI', return_value=seadb_api), \
                patch('seahub.portal.apis.get_portal_issue', return_value=({'_pk': 42}, None)), \
                patch('seahub.portal.apis.check_portal_issue_comment_creation_interval', return_value=True), \
                patch('seahub.portal.apis.send_portal_issue_reply_notification') as notify:
            response = PortalIssueCommentsView.as_view()(request, project_uuid=project_uuid, issue_id='42')

        assert response.status_code == 500
        notify.assert_not_called()


class TestPortalMyIssuesView:

    def test_post_start_invalid(self, factory, project_creator, real_project):
        project = real_project
        request = factory.post(f"/api/v1/portal/{project.uuid}/my-issues/", data={'start': '-1'}, format='multipart')
        request.user = project_creator

        resp = PortalMyIssuesView.as_view()(request, project_uuid=project.uuid)

        assert resp.status_code == 400

    def test_post_project_not_found(self, factory, project_creator):
        project_uuid = '00000000-0000-0000-0000-000000000000'
        request = factory.post(f"/api/v1/portal/{project_uuid}/my-issues/", data={}, format='multipart')
        request.user = project_creator

        resp = PortalMyIssuesView.as_view()(request, project_uuid=project_uuid)

        assert resp.status_code == 403

    def test_post_sql_option_invalid(self, factory, project_creator, real_project):
        project = real_project
        request = factory.post(
            f"/api/v1/portal/{project.uuid}/my-issues/",
            data={'view_id': 'open', 'config': json.dumps({'basic_filters': []})},
            format='multipart'
        )
        request.user = project_creator

        with patch('seahub.portal.apis.SeaDBAPI', return_value=Mock()), \
                patch('seahub.portal.apis.list_my_portal_issues', side_effect=SQLGeneratorOptionInvalidError('bad')):
            resp = PortalMyIssuesView.as_view()(request, project_uuid=str(project.uuid))

        assert resp.status_code == 200
        assert 'error_msg' in resp.data

    def test_post_internal_error(self, factory, project_creator, real_project):
        project = real_project
        request = factory.post(
            f"/api/v1/portal/{project.uuid}/my-issues/",
            data={'view_id': 'open', 'config': json.dumps({'basic_filters': []})},
            format='multipart'
        )
        request.user = project_creator

        with patch('seahub.portal.apis.SeaDBAPI', return_value=Mock()), \
                patch('seahub.portal.apis.list_my_portal_issues', side_effect=Exception('boom')):
            resp = PortalMyIssuesView.as_view()(request, project_uuid=str(project.uuid))

        assert resp.status_code == 500

    def test_post_success_appends_creator_filter(self, factory, project_creator, real_project):
        project = real_project
        request = factory.post(
            f"/api/v1/portal/{project.uuid}/my-issues/",
            data={'view_id': 'open', 'config': json.dumps({'basic_filters': []})},
            format='multipart'
        )
        request.user = project_creator

        seadb_api = Mock()

        def list_issues(_seadb, _project_uuid, _username, _state, _start, _limit, view_config):
            assert any(f.get('column_name') == 'creator' for f in view_config.get('basic_filters', []))
            return ([{'_pk': 1}], ['c1'])

        with patch('seahub.portal.apis.SeaDBAPI', return_value=seadb_api), \
                patch('seahub.portal.apis.list_my_portal_issues', side_effect=list_issues):
            resp = PortalMyIssuesView.as_view()(request, project_uuid=str(project.uuid))

        assert resp.status_code == 200
        assert resp.data['records'][0]['_pk'] == 1


@pytest.mark.django_db
class TestPortalTagsView:

    def test_get_start_invalid(self, factory, project_creator, real_project):
        project = real_project
        _set_portal_settings(project, allow_anonymous=False)

        request = factory.get(f"/api/v1/portal/{project.uuid}/tags/", {'start': '-1'})
        request.user = project_creator

        resp = PortalTagsView.as_view()(request, project_uuid=str(project.uuid))

        assert resp.status_code == 400

    def test_get_success(self, factory, project_creator, real_project):
        project = real_project
        _set_portal_settings(project, allow_anonymous=False)

        request = factory.get(f"/api/v1/portal/{project.uuid}/tags/")
        request.user = project_creator

        seadb_api = Mock()
        seadb_api.query_rows.return_value = {'metadata': {'columns': []}, 'results': [{'id': 1}]}

        with patch('seahub.portal.apis.SeaDBAPI', return_value=seadb_api):
            resp = PortalTagsView.as_view()(request, project_uuid=str(project.uuid))

        assert resp.status_code == 200
        assert resp.data['tags'][0]['id'] == 1


@pytest.mark.django_db
class TestPortalKnowledgeBaseViewsView:

    def test_get_success(self, factory, project_creator, real_project):
        project = real_project
        _set_portal_settings(project, allow_anonymous=False)

        request = factory.get(f"/api/v1/portal/{project.uuid}/knowledge-base/views/")
        request.user = project_creator

        with patch('seahub.portal.apis.KnowledgeBaseViews.objects.list_views', return_value=[{'_id': 'v1'}]):
            resp = PortalKnowledgeBaseViewsView.as_view()(request, project_uuid=str(project.uuid))

        assert resp.status_code == 200
        assert resp.data[0]['_id'] == 'v1'


@pytest.mark.django_db
class TestPortalKnowledgeBaseRecordsView:

    def test_get_missing_view_id(self, factory, project_creator, real_project):
        project = real_project
        _set_portal_settings(project, allow_anonymous=False)

        request = factory.get(f"/api/v1/portal/{project.uuid}/knowledge-bases/")
        request.user = project_creator

        resp = PortalKnowledgeBaseRecordsView.as_view()(request, project_uuid=str(project.uuid))

        assert resp.status_code == 400

    def test_get_success(self, factory, project_creator, real_project):
        project = real_project
        _set_portal_settings(project, allow_anonymous=False)

        request = factory.get(f"/api/v1/portal/{project.uuid}/knowledge-bases/", {'view_id': 'v1', 'start': 'a', 'limit': 'b'})
        request.user = project_creator

        seadb_api = Mock()
        view = Mock()

        with patch('seahub.portal.apis.SeaDBAPI', return_value=seadb_api), \
                patch('seahub.portal.apis.KnowledgeBaseViews.objects.get_view', return_value=view), \
                patch('seahub.portal.apis.list_knowledge_base_records', return_value=([{'_pk': 1}], ['c1'])):
            resp = PortalKnowledgeBaseRecordsView.as_view()(request, project_uuid=str(project.uuid))

        assert resp.status_code == 200
        assert resp.data['records'][0]['_pk'] == 1


@pytest.mark.django_db
class TestPortalKnowledgeBaseRecordView:

    def test_get_passes_seadb_query_with_deleted_filter(self, factory, project_creator, real_project):
        project = real_project
        _set_portal_settings(project, allow_anonymous=False)
        request = factory.get(f'/api/v1/portal/{project.uuid}/knowledge-bases/42/')
        request.user = project_creator
        seadb_api = Mock()
        seadb_api.query_rows.return_value = {'results': [], 'metadata': []}

        with patch('seahub.portal.apis.SeaDBAPI', return_value=seadb_api):
            resp = PortalKnowledgeBaseRecordView.as_view()(
                request, project_uuid=str(project.uuid), knowledge_id='42',
            )

        assert resp.status_code == 404
        query = seadb_api.query_rows.call_args.args[1]
        assert '`_pk` = 42' in query
        assert '(`deleted` = False OR `deleted` IS NULL)' in query


@pytest.fixture
def portal_mode_settings(settings):
    settings.IS_PORTAL_MODE = True


@pytest.mark.django_db
@pytest.mark.usefixtures('portal_mode_settings')
class TestPortalUserListView:

    def test_returns_only_active_users_from_requested_project(
            self, factory, project_creator, real_project):
        project = real_project
        _set_portal_settings(project, allow_anonymous=False)
        same_project_user = ProjectExternalUser.objects.create(
            email='inside@example.com',
            name='Inside User',
            username='inside-user',
            project_uuid=str(project.uuid),
            activated=True,
        )
        inactive_user = ProjectExternalUser.objects.create(
            email='inactive@example.com',
            username='inactive-user',
            project_uuid=str(project.uuid),
            activated=False,
        )
        ProjectExternalUser.objects.create(
            email='outside@example.com',
            username='outside-user',
            project_uuid='00000000-0000-0000-0000-000000000001',
            activated=True,
        )
        request = factory.post(
            f'/api/v1/portal/{project.uuid}/user-list/',
            {'user_id_list': [project_creator.username, same_project_user.username,
                              inactive_user.username, 'outside-user', 'unknown@example.com',
                              'legacy-user@example.com']},
            format='json',
        )
        request.user = project_creator

        with patch('seahub.portal.apis.get_user_common_info', side_effect=lambda username, **_kwargs: {
                'email': username, 'name': username, 'avatar_url': '',
        }) as get_user_info, \
                patch('seahub.portal.apis.get_default_avatar_url', return_value='/avatars/default.png'):
            response = PortalUserListView.as_view()(
                request, project_uuid=str(project.uuid),
            )

        assert response.status_code == 200
        assert [user['email'] for user in response.data['user_list']] == [
            project_creator.username, same_project_user.username, inactive_user.username, 'outside-user',
            'unknown@example.com', 'legacy-user@example.com',
        ]
        external_user = response.data['user_list'][1]
        assert external_user == {
            'email': same_project_user.username,
            'name': 'Inside User',
            'avatar_url': '/avatars/default.png',
        }
        assert response.data['user_list'][2]['name'] == 'inactive-user'
        assert response.data['user_list'][3]['name'] == 'outside-user'
        assert response.data['user_list'][4]['name'] == 'unknown'
        assert response.data['user_list'][5]['name'] == 'legacy-user'
        assert all('contact_email' not in user for user in response.data['user_list'])
        assert get_user_info.call_count == 1

    def test_external_user_cannot_resolve_user_from_another_project(
            self, factory, real_project):
        project = real_project
        _set_portal_settings(project, allow_anonymous=False)
        customer_a = PortalCustomer.objects.create(project_uuid=str(project.uuid), name='Customer A')
        customer_b = PortalCustomer.objects.create(project_uuid=str(project.uuid), name='Customer B')
        customer = ProjectExternalUser.objects.create(
            email='current@example.com',
            username='current-external',
            project_uuid=str(project.uuid),
            customer_id=customer_a.id,
            activated=True,
        )
        ProjectExternalUser.objects.create(
            email='other@example.com',
            username='other-external',
            project_uuid=str(project.uuid),
            customer_id=customer_b.id,
            activated=True,
        )
        request = factory.post(
            f'/api/v1/portal/{project.uuid}/user-list/',
            {'user_id_list': ['current-external', 'other-external']},
            format='json',
        )
        request.user = AnonymousUser()
        request.session.update({
            'portal_external_username': customer.username,
            'portal_external_project_uuid': str(project.uuid),
        })

        with patch('seahub.portal.apis.get_user_common_info', side_effect=lambda username, **_kwargs: {
                'email': username, 'name': username, 'avatar_url': '',
        }) as get_user_info, \
                patch('seahub.portal.apis.get_default_avatar_url', return_value='/avatars/default.png'):
            response = PortalUserListView.as_view()(
                request, project_uuid=str(project.uuid),
            )

        assert response.status_code == 200
        assert [user['email'] for user in response.data['user_list']] == [
            'current-external', 'other-external',
        ]
        assert response.data['user_list'][0]['name'] == 'current'
        assert response.data['user_list'][1] == {
            'email': 'other-external',
            'name': 'other-external',
            'avatar_url': '/avatars/default.png',
        }
        get_user_info.assert_not_called()

    def test_external_user_can_resolve_user_in_same_customer(self, factory, real_project):
        project = real_project
        _set_portal_settings(project, allow_anonymous=False)
        customer = PortalCustomer.objects.create(project_uuid=str(project.uuid), name='Customer A')
        caller = ProjectExternalUser.objects.create(
            email='caller@example.com',
            username='customer-caller',
            project_uuid=str(project.uuid),
            customer_id=customer.id,
            activated=True,
        )
        teammate = ProjectExternalUser.objects.create(
            email='teammate@example.com',
            name='Customer Teammate',
            username='customer-teammate',
            project_uuid=str(project.uuid),
            customer_id=customer.id,
            activated=True,
        )
        request = factory.post(
            f'/api/v1/portal/{project.uuid}/user-list/',
            {'user_id_list': [teammate.username]},
            format='json',
        )
        request.user = AnonymousUser()
        request.session.update({
            'portal_external_username': caller.username,
            'portal_external_project_uuid': str(project.uuid),
        })

        with patch('seahub.portal.apis.get_default_avatar_url', return_value='/avatars/default.png'):
            response = PortalUserListView.as_view()(request, project_uuid=str(project.uuid))

        assert response.status_code == 200
        assert response.data['user_list'] == [{
            'email': teammate.username,
            'name': 'Customer Teammate',
            'avatar_url': '/avatars/default.png',
        }]

    def test_batch_resolves_group_members_and_keeps_non_members_obfuscated(
            self, factory, project_creator):
        group_owner = f'owner-{project_creator.username}'
        group = OrgGroup.objects.create_org_group(1, f'group-{project_creator.username}', group_owner)
        GroupUser.objects.group_add_member(group.group_id, project_creator.username)
        workspace = Workspaces.objects.create(owner=f'{group.group_id}@seafile_group', org_id=1)
        project = Projects.objects.create_project(group_owner, workspace, 'portal-group-user-list')
        _set_portal_settings(project, allow_anonymous=False)
        request = factory.post(
            f'/api/v1/portal/{project.uuid}/user-list/',
            {'user_id_list': [project_creator.username, 'other@example.com']},
            format='json',
        )
        request.user = project_creator

        with patch('seahub.portal.apis.get_user_common_info', return_value={
                'email': project_creator.username, 'name': 'Member', 'avatar_url': '/member.png',
        }) as get_user_info, \
                patch('seahub.portal.apis.get_default_avatar_url', return_value='/avatars/default.png'):
            response = PortalUserListView.as_view()(
                request, project_uuid=str(project.uuid),
            )

        assert response.status_code == 200
        assert response.data['user_list'] == [
            {'email': project_creator.username, 'name': 'Member', 'avatar_url': '/member.png'},
            {'email': 'other@example.com', 'name': 'other', 'avatar_url': '/avatars/default.png'},
        ]
        get_user_info.assert_called_once_with(project_creator.username, include_contact_email=False)

@pytest.mark.django_db
class TestPortalIssueMetadataView:

    def test_get_success(self, factory, project_creator, real_project):
        project = real_project
        _set_portal_settings(project, allow_anonymous=False)

        request = factory.get(f"/api/v1/portal/{project.uuid}/issues/meta/")
        request.user = project_creator

        seadb_api = Mock()
        seadb_api.get_base_metadata.return_value = {'tables': []}

        issue_meta = {
            'columns': [
                {'name': 'type', 'data': [{'id': 1}]},
                {'name': 'state', 'data': [{'id': 2}]},
                {'name': 'substate', 'data': [{'id': 3}]},
            ]
        }

        with patch('seahub.portal.apis.SeaDBAPI', return_value=seadb_api), \
                patch('seahub.portal.apis.get_current_table_metadata', return_value=issue_meta):
            resp = PortalIssueMetadataView.as_view()(request, project_uuid=str(project.uuid))

        assert resp.status_code == 200
        assert resp.data['types'][0]['id'] == 1
        assert resp.data['states'][0]['id'] == 2
        assert resp.data['substates'][0]['id'] == 3


@pytest.mark.django_db
class TestPortalSettingsView:

    def test_get_project_not_found(self, factory, project_creator):
        project_uuid = '00000000-0000-0000-0000-000000000000'
        request = factory.get(f"/api/v1/portal/{project_uuid}/settings/")
        request.user = project_creator

        resp = PortalSettingsView.as_view()(request, project_uuid=project_uuid)

        assert resp.status_code == 404

    def test_get_success(self, factory, project_creator, real_project):
        project = real_project
        _set_portal_settings(project, allow_anonymous=True, enable_password_protection=False)

        request = factory.get(f"/api/v1/portal/{project.uuid}/settings/")
        request.user = project_creator

        resp = PortalSettingsView.as_view()(request, project_uuid=str(project.uuid))

        assert resp.status_code == 200
        assert resp.data['allow_anonymous'] is True
        assert resp.data['external_chat_user_rate_limit'] == 20
        assert resp.data['anonymous_chat_session_daily_limit'] == 20
        assert resp.data['anonymous_chat_ip_daily_limit'] == 50
        assert resp.data['daily_chat_credit_limit'] == 50

    def test_get_returns_custom_chat_limits(self, factory, project_creator, real_project):
        settings_dict = json.loads(real_project.settings) if real_project.settings else {}
        settings_dict['portal'] = {
            'external_chat_user_rate_limit': 5,
            'anonymous_chat_session_daily_limit': 3,
            'anonymous_chat_ip_daily_limit': 10,
            'daily_chat_credit_limit': 12,
        }
        real_project.settings = json.dumps(settings_dict)
        real_project.save(update_fields=['settings'])
        request = factory.get(f"/api/v1/portal/{real_project.uuid}/settings/")
        request.user = project_creator

        resp = PortalSettingsView.as_view()(request, project_uuid=str(real_project.uuid))

        assert resp.status_code == 200
        assert resp.data['external_chat_user_rate_limit'] == 5
        assert resp.data['anonymous_chat_session_daily_limit'] == 3
        assert resp.data['anonymous_chat_ip_daily_limit'] == 10
        assert resp.data['daily_chat_credit_limit'] == 12

    def test_get_permission_denied(self, factory, auth_user, real_project):
        project = real_project
        request = factory.get(f"/api/v1/portal/{project.uuid}/settings/")
        request.user = auth_user

        resp = PortalSettingsView.as_view()(request, project_uuid=str(project.uuid))

        assert resp.status_code == 403

    def test_get_returns_default_email_settings(self, factory, project_creator, real_project):
        project = real_project
        _set_portal_settings(project, allow_anonymous=False)

        request = factory.get(f"/api/v1/portal/{project.uuid}/settings/")
        request.user = project_creator

        resp = PortalSettingsView.as_view()(request, project_uuid=str(project.uuid))

        assert resp.status_code == 200
        assert resp.data['enable_send_email'] is True
        assert resp.data['enable_issue_reply_email'] is True
        assert resp.data['welcome_email_subject'] == PORTAL_WELCOME_EMAIL_SUBJECT
        assert resp.data['welcome_email_content'] == PORTAL_WELCOME_EMAIL_CONTENT

    def test_post_updates_reply_email_setting_independently(self, factory, project_creator, real_project):
        project_uuid = str(real_project.uuid)
        url = f'/api/v1/portal/{project_uuid}/settings/'
        view = PortalSettingsView.as_view()
        for update, welcome_enabled, reply_enabled in [
            ({'enable_issue_reply_email': 0}, True, False),
            ({'enable_send_email': 0}, False, False),
            ({'enable_issue_reply_email': 1}, False, True),
        ]:
            request = factory.post(url, data=update, format='json')
            request.user = project_creator
            assert view(request, project_uuid=project_uuid).status_code == 200

            request = factory.get(url)
            request.user = project_creator
            response = view(request, project_uuid=project_uuid)
            assert response.status_code == 200
            assert response.data['enable_send_email'] is welcome_enabled
            assert response.data['enable_issue_reply_email'] is reply_enabled

    def test_get_returns_custom_welcome_email_settings(self, factory, project_creator, real_project):
        project = real_project
        _set_portal_settings(
            project,
            welcome_email_subject='Custom subject',
            welcome_email_content='Custom content',
        )

        request = factory.get(f"/api/v1/portal/{project.uuid}/settings/")
        request.user = project_creator

        resp = PortalSettingsView.as_view()(request, project_uuid=str(project.uuid))

        assert resp.status_code == 200
        assert resp.data['welcome_email_subject'] == 'Custom subject'
        assert resp.data['welcome_email_content'] == 'Custom content'

    def test_post_permission_denied(self, factory, auth_user, real_project):
        project = real_project
        request = factory.post(f"/api/v1/portal/{project.uuid}/settings/", data={'allow_anonymous': 1}, format='json')
        request.user = auth_user

        resp = PortalSettingsView.as_view()(request, project_uuid=str(project.uuid))

        assert resp.status_code == 403

    @pytest.mark.parametrize('field', ['allow_anonymous', 'enable_issue_reply_email'])
    def test_post_invalid_params(self, factory, project_creator, real_project, field):
        project = real_project
        request = factory.post(f"/api/v1/portal/{project.uuid}/settings/", data={field: 'x'}, format='json')
        request.user = project_creator

        resp = PortalSettingsView.as_view()(request, project_uuid=str(project.uuid))

        assert resp.status_code == 400

    @pytest.mark.parametrize('field', [
        'external_chat_user_rate_limit',
        'anonymous_chat_session_daily_limit',
        'anonymous_chat_ip_daily_limit',
        'daily_chat_credit_limit',
    ])
    def test_post_rejects_negative_chat_limit(self, factory, project_creator, real_project, field):
        request = factory.post(
            f"/api/v1/portal/{real_project.uuid}/settings/",
            data={field: -1},
            format='json',
        )
        request.user = project_creator

        resp = PortalSettingsView.as_view()(request, project_uuid=str(real_project.uuid))

        assert resp.status_code == 400

    def test_post_updates_chat_limits(self, factory, project_creator, real_project):
        data = {
            'external_chat_user_rate_limit': 5,
            'anonymous_chat_session_daily_limit': 3,
            'anonymous_chat_ip_daily_limit': 10,
            'daily_chat_credit_limit': 12,
        }
        request = factory.post(
            f"/api/v1/portal/{real_project.uuid}/settings/",
            data=data,
            format='json',
        )
        request.user = project_creator

        resp = PortalSettingsView.as_view()(request, project_uuid=str(real_project.uuid))

        assert resp.status_code == 200
        real_project.refresh_from_db()
        portal_settings = json.loads(real_project.settings)['portal']
        for field, value in data.items():
            assert portal_settings[field] == value

    @pytest.mark.parametrize('field', ['welcome_email_subject', 'welcome_email_content'])
    def test_post_rejects_non_string_welcome_email_field(self, factory, project_creator, real_project, field):
        project = real_project
        request = factory.post(
            f"/api/v1/portal/{project.uuid}/settings/",
            data={field: {'invalid': True}},
            format='json',
        )
        request.user = project_creator

        resp = PortalSettingsView.as_view()(request, project_uuid=str(project.uuid))

        assert resp.status_code == 400

    @pytest.mark.parametrize('field, value', [
        ('welcome_email_subject', 'x' * (PORTAL_WELCOME_EMAIL_SUBJECT_MAX_LENGTH + 1)),
        ('welcome_email_content', 'x' * (PORTAL_WELCOME_EMAIL_CONTENT_MAX_LENGTH + 1)),
    ])
    def test_post_rejects_overlong_welcome_email_field(
        self, factory, project_creator, real_project, field, value
    ):
        project = real_project
        request = factory.post(
            f"/api/v1/portal/{project.uuid}/settings/",
            data={field: value},
            format='json',
        )
        request.user = project_creator

        resp = PortalSettingsView.as_view()(request, project_uuid=str(project.uuid))

        assert resp.status_code == 400

    @pytest.mark.parametrize('field, value', [
        ('welcome_email_subject', 'x' * PORTAL_WELCOME_EMAIL_SUBJECT_MAX_LENGTH),
        ('welcome_email_content', 'x' * PORTAL_WELCOME_EMAIL_CONTENT_MAX_LENGTH),
    ])
    def test_post_accepts_welcome_email_field_at_max_length(
        self, factory, project_creator, real_project, field, value
    ):
        project = real_project
        request = factory.post(
            f"/api/v1/portal/{project.uuid}/settings/",
            data={field: value},
            format='json',
        )
        request.user = project_creator

        resp = PortalSettingsView.as_view()(request, project_uuid=str(project.uuid))

        assert resp.status_code == 200
        project.refresh_from_db()
        portal_settings = json.loads(project.settings)['portal']
        assert portal_settings[field] == value

    def test_post_invalid_portal_home_hero_section(self, factory, project_creator, real_project):
        project = real_project
        request = factory.post(
            f"/api/v1/portal/{project.uuid}/settings/",
            data={'portal_home_settings': json.dumps({'portal_home_hero_section': []})},
            format='json'
        )
        request.user = project_creator

        resp = PortalSettingsView.as_view()(request, project_uuid=str(project.uuid))

        assert resp.status_code == 400

    def test_post_password_too_short(self, factory, project_creator, real_project):
        project = real_project
        request = factory.post(
            f"/api/v1/portal/{project.uuid}/settings/",
            data={'allow_anonymous': 1, 'enable_password_protection': 1, 'password': 'short'},
            format='json'
        )
        request.user = project_creator

        resp = PortalSettingsView.as_view()(request, project_uuid=str(project.uuid))

        assert resp.status_code == 400

    def test_post_success(self, factory, project_creator, real_project):
        project = real_project
        request = factory.post(
            f"/api/v1/portal/{project.uuid}/settings/",
            data={'allow_anonymous': 1, 'enable_password_protection': 0, 'custom_domain': 'support.local.test'},
            format='json'
        )
        request.user = project_creator

        resp = PortalSettingsView.as_view()(request, project_uuid=str(project.uuid))

        assert resp.status_code == 200
        assert resp.data['success'] is True
        project.refresh_from_db()
        settings_dict = json.loads(project.settings) if project.settings else {}
        portal_settings = settings_dict.get('portal', {})
        assert portal_settings.get('allow_anonymous') is True
        assert portal_settings.get('enable_password_protection') is False
        assert 'password' not in portal_settings
        assert PortalCustomDomain.objects.filter(project_uuid=str(project.uuid)).first() is None

    def test_post_partial_update_portal_branding_preserves_other_settings(self, factory, project_creator, real_project):
        project = real_project
        settings_dict = json.loads(project.settings) if project.settings else {}
        settings_dict['portal'] = {
            'allow_anonymous': True,
            'enable_password_protection': False
        }
        project.settings = json.dumps(settings_dict)
        project.save(update_fields=['settings'])

        request = factory.post(
            f"/api/v1/portal/{project.uuid}/settings/",
            data={
                'portal_name': 'Custom support',
                'portal_logo': f'/api/v1/portal/{project.uuid}/logo/?v=1',
            },
            format='json'
        )
        request.user = project_creator

        resp = PortalSettingsView.as_view()(request, project_uuid=str(project.uuid))

        assert resp.status_code == 200
        project.refresh_from_db()
        settings_dict = json.loads(project.settings) if project.settings else {}
        portal_settings = settings_dict.get('portal', {})
        assert portal_settings.get('allow_anonymous') is True
        assert portal_settings.get('enable_password_protection') is False
        assert portal_settings.get('portal_name') == 'Custom support'
        assert portal_settings.get('portal_logo') == f'/api/v1/portal/{project.uuid}/logo/?v=1'

    def test_post_portal_logo_cleared_deletes_current_logo_file(self, factory, project_creator, real_project):
        project = real_project
        settings_dict = json.loads(project.settings) if project.settings else {}
        settings_dict['portal'] = {
            'portal_logo': f'/api/v1/portal/{project.uuid}/logo/?v=1',
        }
        project.settings = json.dumps(settings_dict)
        project.save(update_fields=['settings'])

        request = factory.post(
            f"/api/v1/portal/{project.uuid}/settings/",
            data={'portal_logo': ''},
            format='json'
        )
        request.user = project_creator

        with patch('seahub.portal.apis.delete_file') as delete_mock:
            resp = PortalSettingsView.as_view()(request, project_uuid=str(project.uuid))

        assert resp.status_code == 200
        delete_mock.assert_called_once_with(str(project.uuid), 'portal/logo')

    def test_post_portal_logo_same_file_path_does_not_delete_current_logo(self, factory, project_creator, real_project):
        project = real_project
        settings_dict = json.loads(project.settings) if project.settings else {}
        settings_dict['portal'] = {
            'portal_logo': f'/api/v1/portal/{project.uuid}/logo/?v=1',
        }
        project.settings = json.dumps(settings_dict)
        project.save(update_fields=['settings'])

        request = factory.post(
            f"/api/v1/portal/{project.uuid}/settings/",
            data={'portal_logo': f'/api/v1/portal/{project.uuid}/logo/?v=2'},
            format='json'
        )
        request.user = project_creator

        with patch('seahub.portal.apis.delete_file') as delete_mock:
            resp = PortalSettingsView.as_view()(request, project_uuid=str(project.uuid))

        assert resp.status_code == 200
        delete_mock.assert_not_called()

    def test_post_portal_logo_save_failed_does_not_delete_logo_file(self, factory, project_creator, real_project):
        project = real_project
        request = factory.post(
            f"/api/v1/portal/{project.uuid}/settings/",
            data={'portal_logo': ''},
            format='json'
        )
        request.user = project_creator

        with patch.object(Projects, 'save', side_effect=Exception('boom')), \
                patch('seahub.portal.apis.delete_file') as delete_mock:
            with pytest.raises(Exception, match='boom'):
                PortalSettingsView.as_view()(request, project_uuid=str(project.uuid))

        delete_mock.assert_not_called()

    def test_post_clearing_background_image_deletes_current_background_image_file(self, factory, project_creator, real_project):
        project = real_project
        settings_dict = json.loads(project.settings) if project.settings else {}
        settings_dict['portal'] = {
            'portal_home_settings': {
                'portal_home_hero_section': {
                    'theme_background_image_URL': '/old-background-image.png',
                },
            },
        }
        project.settings = json.dumps(settings_dict)
        project.save(update_fields=['settings'])

        request = factory.post(
            f"/api/v1/portal/{project.uuid}/settings/",
            data={'portal_home_settings': json.dumps({'portal_home_hero_section': {'theme_background_image_URL': ''}})},
            format='json'
        )
        request.user = project_creator

        with patch('seahub.portal.apis.delete_file') as delete_mock:
            resp = PortalSettingsView.as_view()(request, project_uuid=str(project.uuid))

        assert resp.status_code == 200
        delete_mock.assert_called_once_with(str(project.uuid), 'portal/background-image')

    def test_get_returns_default_portal_external_link(self, factory, project_creator, real_project):
        request = factory.get(f"/api/v1/portal/{real_project.uuid}/settings/")
        request.user = project_creator

        resp = PortalSettingsView.as_view()(request, project_uuid=str(real_project.uuid))

        assert resp.status_code == 200
        assert resp.data['portal_external_link'] == ''

    def test_post_updates_portal_external_link(self, factory, project_creator, real_project):
        project = real_project
        request = factory.post(
            f"/api/v1/portal/{project.uuid}/settings/",
            data={'portal_external_link': ' example.com/help '},
            format='json',
        )
        request.user = project_creator

        resp = PortalSettingsView.as_view()(request, project_uuid=str(project.uuid))

        assert resp.status_code == 200
        project.refresh_from_db()
        portal_settings = json.loads(project.settings)['portal']
        assert portal_settings['portal_external_link'] == 'https://example.com/help'

        request = factory.get(f"/api/v1/portal/{project.uuid}/settings/")
        request.user = project_creator
        resp = PortalSettingsView.as_view()(request, project_uuid=str(project.uuid))
        assert resp.status_code == 200
        assert resp.data['portal_external_link'] == 'https://example.com/help'

    def test_post_accepts_portal_external_link_at_max_length_with_emoji(self, factory, project_creator, real_project):
        project = real_project
        base_url = 'https://example.com/'
        emoji_count = PORTAL_EXTERNAL_LINK_URL_MAX_LENGTH - len(base_url)
        link = base_url + '😀' * emoji_count
        assert len(link) == PORTAL_EXTERNAL_LINK_URL_MAX_LENGTH

        request = factory.post(
            f"/api/v1/portal/{project.uuid}/settings/",
            data={'portal_external_link': link},
            format='json',
        )
        request.user = project_creator

        resp = PortalSettingsView.as_view()(request, project_uuid=str(project.uuid))

        assert resp.status_code == 200
        project.refresh_from_db()
        assert json.loads(project.settings)['portal']['portal_external_link'] == link

    def test_post_rejects_portal_external_link_over_max_length_with_emoji(self, factory, project_creator, real_project):
        project = real_project
        settings_dict = json.loads(project.settings) if project.settings else {}
        settings_dict.setdefault('portal', {})['portal_external_link'] = 'https://example.com/help'
        project.settings = json.dumps(settings_dict)
        project.save(update_fields=['settings'])
        base_url = 'https://example.com/'
        emoji_count = PORTAL_EXTERNAL_LINK_URL_MAX_LENGTH - len(base_url) + 1
        link = base_url + '😀' * emoji_count
        assert len(link) == PORTAL_EXTERNAL_LINK_URL_MAX_LENGTH + 1

        request = factory.post(
            f"/api/v1/portal/{project.uuid}/settings/",
            data={'portal_external_link': link},
            format='json',
        )
        request.user = project_creator

        resp = PortalSettingsView.as_view()(request, project_uuid=str(project.uuid))

        assert resp.status_code == 400
        project.refresh_from_db()
        assert json.loads(project.settings)['portal']['portal_external_link'] == 'https://example.com/help'

    def test_post_clears_portal_external_link(self, factory, project_creator, real_project):
        project = real_project
        settings_dict = json.loads(project.settings) if project.settings else {}
        settings_dict.setdefault('portal', {})['portal_external_link'] = 'https://example.com/help'
        project.settings = json.dumps(settings_dict)
        project.save(update_fields=['settings'])

        request = factory.post(
            f"/api/v1/portal/{project.uuid}/settings/",
            data={'portal_external_link': ''},
            format='json',
        )
        request.user = project_creator

        resp = PortalSettingsView.as_view()(request, project_uuid=str(project.uuid))

        assert resp.status_code == 200
        project.refresh_from_db()
        assert json.loads(project.settings)['portal']['portal_external_link'] == ''

    @pytest.mark.parametrize('link', [
        123,
        ['https://example.com'],
        {'url': 'https://example.com'},
        'javascript:alert(1)',
        'ftp://example.com',
        '/relative',
        'https://',
        'https://:443',
        'https://example.com:99999',
        'https://example.com:abc',
        'https://example.com/a b',
        'https://example.com/' + 'a' * 2000,
    ])
    def test_post_rejects_invalid_portal_external_link(self, factory, project_creator, real_project, link):
        request = factory.post(
            f"/api/v1/portal/{real_project.uuid}/settings/",
            data={'portal_external_link': link},
            format='json',
        )
        request.user = project_creator

        resp = PortalSettingsView.as_view()(request, project_uuid=str(real_project.uuid))

        assert resp.status_code == 400

    def test_post_invalid_portal_external_link_preserves_existing_config(self, factory, project_creator, real_project):
        project = real_project
        settings_dict = json.loads(project.settings) if project.settings else {}
        settings_dict.setdefault('portal', {})['portal_external_link'] = 'https://example.com/help'
        project.settings = json.dumps(settings_dict)
        project.save(update_fields=['settings'])

        request = factory.post(
            f"/api/v1/portal/{project.uuid}/settings/",
            data={'portal_external_link': 'https://example.com:99999'},
            format='json',
        )
        request.user = project_creator

        resp = PortalSettingsView.as_view()(request, project_uuid=str(project.uuid))

        assert resp.status_code == 400
        project.refresh_from_db()
        assert json.loads(project.settings)['portal']['portal_external_link'] == 'https://example.com/help'

    def test_get_normalizes_invalid_portal_external_link(self, factory, project_creator, real_project):
        project = real_project
        settings_dict = json.loads(project.settings) if project.settings else {}
        settings_dict.setdefault('portal', {})['portal_external_link'] = 'javascript:alert(1)'
        project.settings = json.dumps(settings_dict)
        project.save(update_fields=['settings'])

        request = factory.get(f"/api/v1/portal/{project.uuid}/settings/")
        request.user = project_creator

        resp = PortalSettingsView.as_view()(request, project_uuid=str(project.uuid))

        assert resp.status_code == 200
        assert resp.data['portal_external_link'] == ''


@pytest.mark.django_db
class TestPortalDomainAliasView:

    @pytest.mark.parametrize('prefix', [123, 0, False, [], {}])
    def test_post_rejects_non_string_prefix_without_resetting_alias(self, factory, project_creator, real_project, settings, prefix):
        settings.PORTAL_SERVICE_ROOT_DOMAIN = 'seaticket-portal.test'
        alias = PortalDomainAlias.objects.create(project_uuid=str(real_project.uuid), prefix='my-brand')
        request = factory.post(
            f'/api/v1/portal/{real_project.uuid}/domain-alias/',
            data={'subdomain_prefix': prefix},
            format='json',
        )
        request.user = project_creator

        response = PortalDomainAliasView.as_view()(request, project_uuid=str(real_project.uuid))

        assert response.status_code == 400
        assert response.data['error_msg'] == 'Portal subdomain is invalid.'
        alias.refresh_from_db()
        assert alias.prefix == 'my-brand'

    def test_get_returns_default_alias(self, factory, project_creator, real_project, settings):
        settings.PORTAL_SERVICE_ROOT_DOMAIN = 'seaticket-portal.test'
        project = real_project
        PortalDomainAlias.objects.create(
            project_uuid=str(project.uuid),
            prefix='x765cd',
        )
        request = factory.get(f"/api/v1/portal/{project.uuid}/domain-alias/")
        request.user = project_creator

        resp = PortalDomainAliasView.as_view()(request, project_uuid=str(project.uuid))

        assert resp.status_code == 200
        assert resp.data['portal_service_root_domain'] == 'seaticket-portal.test'
        assert resp.data['subdomain_prefix'] == 'x765cd'
        assert resp.data['public_url'] == 'http://x765cd.seaticket-portal.test/'
        assert 'default_subdomain_prefix' not in resp.data
        assert 'default_public_url' not in resp.data
        assert 'custom_subdomain_prefix' not in resp.data
        assert 'custom_public_url' not in resp.data
        assert PortalDomainAlias.objects.filter(project_uuid=str(project.uuid)).exists()

    def test_post_create_custom_alias(self, factory, project_creator, real_project, settings):
        settings.PORTAL_SERVICE_ROOT_DOMAIN = 'seaticket-portal.test'
        project = real_project
        request = factory.post(
            f"/api/v1/portal/{project.uuid}/domain-alias/",
            data={'subdomain_prefix': 'My-Brand'},
            format='json'
        )
        request.user = project_creator

        resp = PortalDomainAliasView.as_view()(request, project_uuid=str(project.uuid))

        assert resp.status_code == 200
        alias = PortalDomainAlias.objects.filter(project_uuid=str(project.uuid)).first()
        assert alias.prefix == 'my-brand'

    def test_post_reset_alias_prefix(self, factory, project_creator, real_project, settings):
        settings.PORTAL_SERVICE_ROOT_DOMAIN = 'seaticket-portal.test'
        project = real_project
        PortalDomainAlias.objects.create(
            project_uuid=str(project.uuid),
            prefix='my-brand',
        )
        request = factory.post(
            f"/api/v1/portal/{project.uuid}/domain-alias/",
            data={'subdomain_prefix': ''},
            format='json'
        )
        request.user = project_creator

        resp = PortalDomainAliasView.as_view()(request, project_uuid=str(project.uuid))

        assert resp.status_code == 200
        alias = PortalDomainAlias.objects.get(project_uuid=str(project.uuid))
        assert alias.prefix != 'my-brand'
        assert len(alias.prefix) == 6


@pytest.mark.django_db
class TestPortalPreviewTokenView:

    def test_post_prefers_verified_custom_domain(self, factory, project_creator, real_project):
        project = real_project
        PortalCustomDomain.objects.create(
            domain='support.local.test',
            project_uuid=str(project.uuid),
            verified=True,
        )
        request = factory.post(f"/api/v1/portal/{project.uuid}/preview-token/")
        request.user = project_creator

        resp = PortalPreviewTokenView.as_view()(request, project_uuid=str(project.uuid))

        assert resp.status_code == 200
        assert resp.data['preview_url'].startswith('http://support.local.test/portal-preview/')
        assert load_portal_preview_token(resp.data['token']) == {
            'project_uuid': str(project.uuid),
            'username': project_creator.username,
        }

    def test_post_uses_alias_when_no_custom_domain(self, factory, project_creator, real_project, settings):
        settings.PORTAL_SERVICE_ROOT_DOMAIN = 'seaticket-portal.test'
        project = real_project
        PortalDomainAlias.objects.create(
            project_uuid=str(project.uuid),
            prefix='x765cd',
        )
        request = factory.post(f"/api/v1/portal/{project.uuid}/preview-token/")
        request.user = project_creator

        resp = PortalPreviewTokenView.as_view()(request, project_uuid=str(project.uuid))

        assert resp.status_code == 200
        assert resp.data['preview_url'].startswith('http://x765cd.seaticket-portal.test/portal-preview/')
        assert PortalDomainAlias.objects.filter(project_uuid=str(project.uuid)).exists()


@pytest.mark.django_db
class TestPortalCustomDomainView:

    @pytest.mark.parametrize('domain', [123, 0, False, [], {}])
    def test_post_rejects_non_string_domain_without_removing_binding(self, factory, project_creator, real_project, domain):
        binding = PortalCustomDomain.objects.create(
            project_uuid=str(real_project.uuid), domain='support.example.com', verified=True,
        )
        request = factory.post(
            f'/api/v1/portal/{real_project.uuid}/custom-domain/',
            data={'custom_domain': domain},
            format='json',
        )
        request.user = project_creator

        response = PortalCustomDomainView.as_view()(request, project_uuid=str(real_project.uuid))

        assert response.status_code == 400
        assert response.data['error_msg'] == 'Custom domain is invalid.'
        binding.refresh_from_db()
        assert binding.domain == 'support.example.com'
        assert binding.verified is True

    def test_get_success(self, factory, project_creator, real_project, settings):
        settings.PORTAL_SERVICE_ROOT_DOMAIN = 'seaticket-portal.test'
        project = real_project
        PortalDomainAlias.objects.create(
            project_uuid=str(project.uuid),
            prefix='x765cd',
        )
        custom_domain = PortalCustomDomain.objects.create(
            domain='support.local.test',
            project_uuid=str(project.uuid),
            verified=True,
        )
        request = factory.get(f"/api/v1/portal/{project.uuid}/custom-domain/")
        request.user = project_creator

        resp = PortalCustomDomainView.as_view()(request, project_uuid=str(project.uuid))

        assert resp.status_code == 200
        assert resp.data['custom_domain'] == 'support.local.test'
        assert resp.data['custom_domain_verified'] is True
        assert resp.data['custom_domain_txt_record_name'] == custom_domain.txt_record_name
        assert resp.data['custom_domain_txt_record_value'] == custom_domain.txt_record_value
        assert resp.data['custom_domain_txt_record_name'] == '_seaticket-portal-challenge.support.local.test'
        assert resp.data['custom_domain_txt_record_value'].startswith('seaticket-portal-verification=')
        assert resp.data['current_subdomain_domain'] == 'x765cd.seaticket-portal.test'
        assert 'custom_public_url' not in resp.data
        assert 'default_public_url' not in resp.data
        assert 'public_url' not in resp.data

    def test_get_creates_current_subdomain_domain(self, factory, project_creator, real_project, settings):
        settings.PORTAL_SERVICE_ROOT_DOMAIN = 'seaticket-portal.test'
        project = real_project
        request = factory.get(f"/api/v1/portal/{project.uuid}/custom-domain/")
        request.user = project_creator

        resp = PortalCustomDomainView.as_view()(request, project_uuid=str(project.uuid))

        alias = PortalDomainAlias.objects.get(project_uuid=str(project.uuid))
        assert resp.status_code == 200
        assert resp.data['custom_domain'] == ''
        assert resp.data['current_subdomain_domain'] == '%s.seaticket-portal.test' % alias.prefix

    def test_get_permission_denied(self, factory, auth_user, real_project):
        project = real_project
        request = factory.get(f"/api/v1/portal/{project.uuid}/custom-domain/")
        request.user = auth_user

        resp = PortalCustomDomainView.as_view()(request, project_uuid=str(project.uuid))

        assert resp.status_code == 403

    def test_post_create_custom_domain(self, factory, project_creator, real_project):
        project = real_project
        request = factory.post(
            f"/api/v1/portal/{project.uuid}/custom-domain/",
            data={'custom_domain': 'Support.Local.Test'},
            format='json'
        )
        request.user = project_creator

        resp = PortalCustomDomainView.as_view()(request, project_uuid=str(project.uuid))

        assert resp.status_code == 200
        custom_domain = PortalCustomDomain.objects.filter(project_uuid=str(project.uuid)).first()
        assert custom_domain.domain == 'support.local.test'
        assert custom_domain.verified is False

    def test_post_rejects_domain_under_portal_service_root(self, factory, project_creator, real_project, settings):
        settings.PORTAL_SERVICE_ROOT_DOMAIN = 'seaticket-portal.test'
        project = real_project
        request = factory.post(
            f"/api/v1/portal/{project.uuid}/custom-domain/",
            data={'custom_domain': 'custom.seaticket-portal.test'},
            format='json'
        )
        request.user = project_creator

        resp = PortalCustomDomainView.as_view()(request, project_uuid=str(project.uuid))

        assert resp.status_code == 400
        assert PortalCustomDomain.objects.filter(project_uuid=str(project.uuid)).first() is None

    def test_post_replace_custom_domain_resets_verification(self, factory, project_creator, real_project):
        project = real_project
        custom_domain = PortalCustomDomain.objects.create(
            domain='support.local.test',
            project_uuid=str(project.uuid),
            verified=True,
        )
        old_token = custom_domain.verification_token
        request = factory.post(
            f"/api/v1/portal/{project.uuid}/custom-domain/",
            data={'custom_domain': 'help.local.test'},
            format='json'
        )
        request.user = project_creator

        resp = PortalCustomDomainView.as_view()(request, project_uuid=str(project.uuid))

        assert resp.status_code == 200
        custom_domain.refresh_from_db()
        assert custom_domain.domain == 'help.local.test'
        assert custom_domain.verified is False
        assert custom_domain.verified_at is None
        assert custom_domain.verification_token != old_token

    def test_post_delete_custom_domain(self, factory, project_creator, real_project):
        project = real_project
        domain = 'support.local.test'
        PortalCustomDomain.objects.create(
            domain=domain,
            project_uuid=str(project.uuid),
            verified=True,
        )
        cache.set(get_portal_tls_ask_cache_key(domain), True)
        request = factory.post(
            f"/api/v1/portal/{project.uuid}/custom-domain/",
            data={'custom_domain': ''},
            format='json'
        )
        request.user = project_creator

        resp = PortalCustomDomainView.as_view()(request, project_uuid=str(project.uuid))

        assert resp.status_code == 200
        assert PortalCustomDomain.objects.filter(project_uuid=str(project.uuid)).first() is None
        assert cache.get(get_portal_tls_ask_cache_key(domain)) is None


@pytest.mark.django_db
class TestPortalCustomDomainVerificationView:

    def test_post_marks_custom_domain_verified_when_txt_record_matches(self, factory, project_creator, real_project):
        project = real_project
        custom_domain = PortalCustomDomain.objects.create(
            domain='support.local.test',
            project_uuid=str(project.uuid),
            verified=False,
        )
        request = factory.post(f"/api/v1/portal/{project.uuid}/custom-domain/verify/")
        request.user = project_creator

        with patch('seahub.portal.apis.query_dns_txt_values', return_value=[custom_domain.txt_record_value]) as mock_query:
            resp = PortalCustomDomainVerificationView.as_view()(request, project_uuid=str(project.uuid))

        custom_domain.refresh_from_db()
        assert resp.status_code == 200
        assert custom_domain.verified is True
        assert custom_domain.verified_at is not None
        mock_query.assert_called_once_with(custom_domain.txt_record_name)

    def test_post_rejects_custom_domain_when_txt_record_does_not_match(self, factory, project_creator, real_project):
        project = real_project
        custom_domain = PortalCustomDomain.objects.create(
            domain='support.local.test',
            project_uuid=str(project.uuid),
            verified=False,
        )
        request = factory.post(f"/api/v1/portal/{project.uuid}/custom-domain/verify/")
        request.user = project_creator

        with patch('seahub.portal.apis.query_dns_txt_values', return_value=['seaticket-portal-verification=other']):
            resp = PortalCustomDomainVerificationView.as_view()(request, project_uuid=str(project.uuid))

        custom_domain.refresh_from_db()
        assert resp.status_code == 400
        assert custom_domain.verified is False
        assert custom_domain.verified_at is None


@pytest.mark.django_db
class TestPortalCustomDomainTLSAskView:

    def test_get_rejects_deleted_project_even_with_cached_allowance(self, factory, real_project):
        real_project.deleted = True
        real_project.save(update_fields=['deleted'])
        domain = 'deleted-project.local.test'
        PortalCustomDomain.objects.create(domain=domain, project_uuid=str(real_project.uuid), verified=True)
        cache.set(get_portal_tls_ask_cache_key(domain), True, 60)
        request = factory.get('/internal/portal/custom-domain/allow-tls', {'domain': domain})

        response = PortalCustomDomainTLSAskView.as_view()(request)

        assert response.status_code == 403

    def test_get_allows_verified_custom_domain_when_portal_enabled(self, factory, real_project):
        project = real_project
        _set_portal_settings(project, enable_portal=True)
        domain = 'tls-allowed.local.test'
        cache.delete(get_portal_tls_ask_cache_key(domain))
        PortalCustomDomain.objects.create(
            domain=domain,
            project_uuid=str(project.uuid),
            verified=True,
        )
        request = factory.get('/internal/portal/custom-domain/allow-tls', data={'domain': domain})

        resp = PortalCustomDomainTLSAskView.as_view()(request)

        assert resp.status_code == 200
        assert cache.get(get_portal_tls_ask_cache_key(domain)) is True

    def test_get_rejects_unverified_custom_domain(self, factory, real_project):
        project = real_project
        _set_portal_settings(project, enable_portal=True)
        domain = 'tls-unverified.local.test'
        cache.delete(get_portal_tls_ask_cache_key(domain))
        PortalCustomDomain.objects.create(
            domain=domain,
            project_uuid=str(project.uuid),
            verified=False,
        )
        request = factory.get('/internal/portal/custom-domain/allow-tls', data={'domain': domain})

        resp = PortalCustomDomainTLSAskView.as_view()(request)

        assert resp.status_code == 403
        assert cache.get(get_portal_tls_ask_cache_key(domain)) is False

    def test_get_rejects_verified_custom_domain_when_portal_disabled(self, factory, real_project):
        project = real_project
        _set_portal_settings(project, enable_portal=False)
        domain = 'tls-disabled.local.test'
        cache.delete(get_portal_tls_ask_cache_key(domain))
        PortalCustomDomain.objects.create(
            domain=domain,
            project_uuid=str(project.uuid),
            verified=True,
        )
        request = factory.get('/internal/portal/custom-domain/allow-tls', data={'domain': domain})

        resp = PortalCustomDomainTLSAskView.as_view()(request)

        assert resp.status_code == 403
        assert cache.get(get_portal_tls_ask_cache_key(domain)) is False


@pytest.mark.django_db
class TestPortalExternalInvitationsView:

    def test_get_uses_verified_custom_domain_link(self, factory, project_creator, real_project):
        project = real_project
        PortalCustomDomain.objects.create(
            domain='support.local.test',
            project_uuid=str(project.uuid),
            verified=True,
        )
        invitation = PortalExternalInvitation.objects.add(
            inviter=project_creator.username,
            email='external@example.com',
            project_uuid=str(project.uuid),
        )
        request = factory.get(f"/api/v1/portal/{project.uuid}/external-invitations/")
        request.user = project_creator

        resp = PortalExternalInvitationsView.as_view()(request, project_uuid=str(project.uuid))

        assert resp.status_code == 200
        assert len(resp.data['invite_list']) == 1
        invitation_link = resp.data['invite_list'][0]['link']
        assert invitation_link == 'http://support.local.test/external/accept/%s/' % invitation.token

    def test_get_uses_portal_alias_link_when_no_verified_custom_domain(self, factory, project_creator, real_project, settings):
        settings.PORTAL_SERVICE_ROOT_DOMAIN = 'seaticket-portal.test'
        project = real_project
        PortalDomainAlias.objects.create(
            project_uuid=str(project.uuid),
            prefix='x765cd',
        )
        invitation = PortalExternalInvitation.objects.add(
            inviter=project_creator.username,
            email='external@example.com',
            project_uuid=str(project.uuid),
        )
        request = factory.get(f"/api/v1/portal/{project.uuid}/external-invitations/")
        request.user = project_creator

        resp = PortalExternalInvitationsView.as_view()(request, project_uuid=str(project.uuid))

        assert resp.status_code == 200
        invitation_link = resp.data['invite_list'][0]['link']
        assert invitation_link == 'http://x765cd.seaticket-portal.test/external/accept/%s/' % invitation.token

    def test_post_uses_portal_alias_link_in_email_when_no_verified_custom_domain(self, factory, project_creator, real_project, settings):
        settings.PORTAL_SERVICE_ROOT_DOMAIN = 'seaticket-portal.test'
        project = real_project
        _set_portal_settings(
            project,
            enable_send_email=True,
            portal_name='Acme',
            welcome_email_subject='Welcome to {portal_name} Support',
            welcome_email_content='Hello from {portal_name}.',
        )
        PortalDomainAlias.objects.create(
            project_uuid=str(project.uuid),
            prefix='x765cd',
        )
        request = factory.post(
            f"/api/v1/portal/{project.uuid}/external-invitations/",
            data={'email': 'external@example.com', 'name': 'External User'},
            format='json'
        )
        request.user = project_creator
        captured_context = {}

        captured_mail = {}

        def send_mail(_email, _subject, _template, context, **kwargs):
            captured_mail.update({'subject': _subject, 'template': _template, **kwargs})
            captured_context.update(context)
            return True

        with patch('seahub.portal.apis.IS_EMAIL_CONFIGURED', True), \
                patch('seahub.portal.apis.send_html_email_with_dj_template', side_effect=send_mail):
            resp = PortalExternalInvitationsView.as_view()(request, project_uuid=str(project.uuid))

        assert resp.status_code == 200
        assert captured_mail == {
            'subject': 'Welcome to Acme Support',
            'template': 'portal/external_welcome_email.html',
            'sender_name': 'Acme',
        }
        assert captured_context['welcome_email_content'] == 'Hello from Acme.'
        invitation_link = captured_context['invitation_link']
        assert invitation_link.startswith('http://x765cd.seaticket-portal.test/external/accept/')
        assert invitation_link.endswith('/')
        assert '/portal-external/accept/' not in invitation_link

    def test_send_login_code_uses_portal_name_as_sender(self, factory, real_project):
        portal_name = 'Acme Support'
        _set_portal_settings(real_project, portal_name=portal_name)
        email = 'external@example.com'
        ProjectExternalUser.objects.create(
            email=email,
            username='external-user',
            project_uuid=str(real_project.uuid),
            activated=True,
        )
        request = factory.post(
            f"/api/v1/portal/{real_project.uuid}/external-login/send-code/",
            data={'email': email},
            format='json',
        )

        with patch('seahub.portal.apis.send_html_email_with_dj_template', return_value=True) as send_mail:
            response = PortalExternalLoginSendCodeView.as_view()(request, project_uuid=str(real_project.uuid))

        assert response.status_code == 200
        assert send_mail.call_args.kwargs['sender_name'] == portal_name
        assert send_mail.call_args.kwargs['context']['portal_name'] == portal_name


@pytest.mark.django_db
class TestPortalLogoView:

    def test_get_success_includes_image_content_type(self, factory, real_project):
        project = real_project
        request = factory.get(f"/api/v1/portal/{project.uuid}/logo/")
        metadata = {
            'ContentType': 'image/png',
        }

        with patch('seahub.portal.apis.get_project_file_metadata', return_value=metadata), \
                patch('seahub.portal.apis.get_project_file', return_value=BytesIO(b'png')):
            resp = PortalLogoView.as_view()(request, project_uuid=str(project.uuid))

        assert resp.status_code == 200
        assert resp['Content-Type'] == 'image/png'
        assert resp['Cache-Control'] == 'public, max-age=86400, immutable'

    def test_get_uses_relative_portal_logo_path(self, factory, real_project):
        project = real_project
        request = factory.get(f"/api/v1/portal/{project.uuid}/logo/")
        metadata = {
            'ContentType': 'image/png',
        }

        with patch('seahub.portal.apis.get_project_file_metadata', return_value=metadata) as metadata_mock, \
                patch('seahub.portal.apis.get_project_file', return_value=BytesIO(b'png')) as file_mock:
            resp = PortalLogoView.as_view()(request, project_uuid=str(project.uuid))

        assert resp.status_code == 200
        metadata_mock.assert_called_once_with(str(project.uuid), 'portal/logo')
        file_mock.assert_called_once_with(str(project.uuid), 'portal/logo')


@pytest.mark.django_db
class TestPortalBackgroundImageView:

    def test_get_uses_project_attachment_backend_for_background_image(self, factory, real_project):
        project = real_project
        request = factory.get(f"/api/v1/portal/{project.uuid}/background-image/")
        metadata = {
            'ContentType': 'image/png',
        }

        with patch('seahub.portal.apis.get_project_file_metadata', return_value=metadata) as metadata_mock, \
                patch('seahub.portal.apis.get_project_file', return_value=BytesIO(b'png')) as file_mock:
            resp = PortalBackgroundImageView.as_view()(request, project_uuid=str(project.uuid))

        assert resp.status_code == 200
        assert resp['Content-Type'] == 'image/png'
        assert resp['Cache-Control'] == 'public, max-age=86400, immutable'
        metadata_mock.assert_called_once_with(str(project.uuid), 'portal/background-image')
        file_mock.assert_called_once_with(str(project.uuid), 'portal/background-image')


@pytest.mark.django_db
class TestPortalIssueTrashAPIView:

    def test_get_start_invalid(self, factory, project_creator, real_project):
        project = real_project
        request = factory.get(f"/api/v1/portal/{project.uuid}/portal-issues/trash/", {'start': '-1'})
        request.user = project_creator

        resp = PortalIssueTrashAPIView.as_view()(request, project_uuid=str(project.uuid))

        assert resp.status_code == 400

    def test_get_limit_invalid(self, factory, project_creator, real_project):
        project = real_project
        request = factory.get(f"/api/v1/portal/{project.uuid}/portal-issues/trash/", {'limit': '-1'})
        request.user = project_creator

        resp = PortalIssueTrashAPIView.as_view()(request, project_uuid=str(project.uuid))

        assert resp.status_code == 400

    def test_get_success(self, factory, project_creator, real_project):
        project = real_project
        request = factory.get(f"/api/v1/portal/{project.uuid}/portal-issues/trash/")
        request.user = project_creator

        seadb_api = Mock()
        with patch('seahub.portal.apis.SeaDBAPI', return_value=seadb_api), \
                patch('seahub.portal.apis.list_trash_portal_issues', return_value=([{'_pk': 1}], ['title'])), \
                patch('seahub.portal.apis.build_linked_ticket_titles_map', return_value={}):
            resp = PortalIssueTrashAPIView.as_view()(request, project_uuid=str(project.uuid))

        assert resp.status_code == 200
        assert 'records' in resp.data

    def test_get_internal_error(self, factory, project_creator, real_project):
        project = real_project
        request = factory.get(f"/api/v1/portal/{project.uuid}/portal-issues/trash/")
        request.user = project_creator

        seadb_api = Mock()
        with patch('seahub.portal.apis.SeaDBAPI', return_value=seadb_api), \
                patch('seahub.portal.apis.list_trash_portal_issues', side_effect=Exception('boom')):
            resp = PortalIssueTrashAPIView.as_view()(request, project_uuid=str(project.uuid))

        assert resp.status_code == 500

    def test_put_missing_issue_ids(self, factory, project_creator, real_project):
        project = real_project
        request = factory.put(f"/api/v1/portal/{project.uuid}/portal-issues/trash/", data={}, format='json')
        request.user = project_creator

        resp = PortalIssueTrashAPIView.as_view()(request, project_uuid=str(project.uuid))

        assert resp.status_code == 400

    def test_put_success(self, factory, project_creator, real_project):
        project = real_project
        request = factory.put(
            f"/api/v1/portal/{project.uuid}/portal-issues/trash/",
            data={'issue_ids': [1, 2]},
            format='json'
        )
        request.user = project_creator

        seadb_api = Mock()
        with patch('seahub.portal.apis.SeaDBAPI', return_value=seadb_api):
            resp = PortalIssueTrashAPIView.as_view()(request, project_uuid=str(project.uuid))

        assert resp.status_code == 200
        assert resp.data['success'] is True
        seadb_api.update_rows.assert_called_once()

    def test_put_internal_error(self, factory, project_creator, real_project):
        project = real_project
        request = factory.put(
            f"/api/v1/portal/{project.uuid}/portal-issues/trash/",
            data={'issue_ids': [1]},
            format='json'
        )
        request.user = project_creator

        seadb_api = Mock()
        seadb_api.update_rows.side_effect = Exception('boom')
        with patch('seahub.portal.apis.SeaDBAPI', return_value=seadb_api):
            resp = PortalIssueTrashAPIView.as_view()(request, project_uuid=str(project.uuid))

        assert resp.status_code == 500

    def test_delete_is_not_allowed(self, factory, project_creator, real_project):
        project = real_project
        request = factory.delete(f"/api/v1/portal/{project.uuid}/portal-issues/trash/", data={}, format='json')
        request.user = project_creator

        resp = PortalIssueTrashAPIView.as_view()(request, project_uuid=str(project.uuid))

        assert resp.status_code == 405


@pytest.mark.django_db
class TestPortalIssuesViewDelete:

    def test_delete_missing_issue_ids(self, factory, project_creator, real_project):
        project = real_project
        request = factory.delete(f"/api/v1/portal/{project.uuid}/issues/", data={}, format='json')
        request.user = project_creator

        resp = PortalIssuesView.as_view()(request, project_uuid=str(project.uuid))

        assert resp.status_code == 400

    def test_delete_success(self, factory, project_creator, real_project):
        project = real_project
        request = factory.delete(
            f"/api/v1/portal/{project.uuid}/issues/",
            data={'issue_ids': [1, 2]},
            format='json'
        )
        request.user = project_creator

        seadb_api = Mock()
        issues = [{'_pk': 1}, {'_pk': 2}]
        metadata = [{'name': '_pk'}]
        with patch('seahub.portal.apis.SeaDBAPI', return_value=seadb_api), \
                patch('seahub.portal.apis.get_portal_issues', return_value=(issues, metadata)):
            resp = PortalIssuesView.as_view()(request, project_uuid=str(project.uuid))

        assert resp.status_code == 200
        assert resp.data['success'] == [1, 2]
        assert resp.data['failed'] == []
        seadb_api.update_rows.assert_called_once()

    def test_delete_partial_success(self, factory, project_creator, real_project):
        project = real_project
        request = factory.delete(
            f"/api/v1/portal/{project.uuid}/issues/",
            data={'issue_ids': [1, 2, 3]},
            format='json'
        )
        request.user = project_creator

        seadb_api = Mock()
        # Only issue 1 and 3 exist
        issues = [{'_pk': 1}, {'_pk': 3}]
        metadata = [{'name': '_pk'}]
        with patch('seahub.portal.apis.SeaDBAPI', return_value=seadb_api), \
                patch('seahub.portal.apis.get_portal_issues', return_value=(issues, metadata)):
            resp = PortalIssuesView.as_view()(request, project_uuid=str(project.uuid))

        assert resp.status_code == 200
        assert set(resp.data['success']) == {1, 3}
        assert resp.data['failed'] == [2]
        seadb_api.update_rows.assert_called_once()

    def test_delete_internal_error(self, factory, project_creator, real_project):
        project = real_project
        request = factory.delete(
            f"/api/v1/portal/{project.uuid}/issues/",
            data={'issue_ids': [1]},
            format='json'
        )
        request.user = project_creator

        seadb_api = Mock()
        seadb_api.query_rows.side_effect = Exception('boom')
        with patch('seahub.portal.apis.SeaDBAPI', return_value=seadb_api), \
                patch('seahub.portal.apis.get_portal_issues', side_effect=Exception('boom')):
            resp = PortalIssuesView.as_view()(request, project_uuid=str(project.uuid))

        assert resp.status_code == 500


@pytest.mark.django_db
class TestPortalIssueViewPut:

    def test_link_ticket_success(self, factory, project_creator, real_project):
        project = real_project
        request = factory.put(
            f"/api/v1/portal/{project.uuid}/issues/1/",
            data={'linked_ticket': 10},
            format='json'
        )
        request.user = project_creator

        seadb_api = Mock()
        issue = {'_pk': 1, 'linked_ticket': None}
        ticket = {'_pk': 10, 'linked_connection_records': []}
        with patch('seahub.portal.apis.check_portal_issue_permission', return_value='rw') as check_issue_permission, \
                patch('seahub.portal.apis.SeaDBAPI', return_value=seadb_api), \
                patch('seahub.portal.apis.get_portal_issue', return_value=(issue, {})), \
                patch('seahub.portal.apis.get_ticket', return_value=(ticket, {})):
            resp = PortalIssueView.as_view()(request, project_uuid=str(project.uuid), issue_id=1)

        assert resp.status_code == 200
        check_issue_permission.assert_called_once_with(project_creator.username, project.workspace.owner, issue)
        assert 'row' in resp.data
        # Should update portal issue's linked_ticket
        portal_update = seadb_api.update_rows.call_args_list[-1]
        portal_rows = portal_update[0][2]
        assert any(r['row'].get('linked_ticket') == 10 for r in portal_rows)
        assert all('participants' not in r['row'] for r in portal_rows)
        assert all('assignees' not in r['row'] for r in portal_rows)
        assert all('due_date' not in r['row'] for r in portal_rows)
        # Should update ticket's linked_connection_records
        ticket_update = seadb_api.update_rows.call_args_list[0]
        ticket_rows = ticket_update[0][2]
        assert 'portal_1' in ticket_rows[0]['row']['linked_connection_records']

    def test_link_ticket_already_linked(self, factory, project_creator, real_project):
        project = real_project
        request = factory.put(
            f"/api/v1/portal/{project.uuid}/issues/1/",
            data={'linked_ticket': 20},
            format='json'
        )
        request.user = project_creator

        seadb_api = Mock()
        issue = {'_pk': 1, 'linked_ticket': 10}
        with patch('seahub.portal.apis.SeaDBAPI', return_value=seadb_api), \
                patch('seahub.portal.apis.get_portal_issue', return_value=(issue, {})):
            resp = PortalIssueView.as_view()(request, project_uuid=str(project.uuid), issue_id=1)

        assert resp.status_code == 400
        assert 'already linked' in str(resp.data)

    def test_link_ticket_same_ticket_id_ok(self, factory, project_creator, real_project):
        project = real_project
        request = factory.put(
            f"/api/v1/portal/{project.uuid}/issues/1/",
            data={'linked_ticket': 10},
            format='json'
        )
        request.user = project_creator

        seadb_api = Mock()
        issue = {'_pk': 1, 'linked_ticket': 10}
        ticket = {'_pk': 10, 'linked_connection_records': ['portal_1']}
        with patch('seahub.portal.apis.SeaDBAPI', return_value=seadb_api), \
                patch('seahub.portal.apis.get_portal_issue', return_value=(issue, {})), \
                patch('seahub.portal.apis.get_ticket', return_value=(ticket, {})):
            resp = PortalIssueView.as_view()(request, project_uuid=str(project.uuid), issue_id=1)

        assert resp.status_code == 200
        # portal_1 already in linked_connection_records, should not add again
        ticket_update_calls = [c for c in seadb_api.update_rows.call_args_list
                               if c[0][1] == 'tickets']
        assert len(ticket_update_calls) == 0

    def test_link_ticket_invalid_id(self, factory, project_creator, real_project):
        project = real_project
        request = factory.put(
            f"/api/v1/portal/{project.uuid}/issues/1/",
            data={'linked_ticket': 'abc'},
            format='json'
        )
        request.user = project_creator

        seadb_api = Mock()
        issue = {'_pk': 1, 'linked_ticket': None}
        with patch('seahub.portal.apis.SeaDBAPI', return_value=seadb_api), \
                patch('seahub.portal.apis.get_portal_issue', return_value=(issue, {})):
            resp = PortalIssueView.as_view()(request, project_uuid=str(project.uuid), issue_id=1)

        assert resp.status_code == 400

    def test_link_ticket_not_found(self, factory, project_creator, real_project):
        project = real_project
        request = factory.put(
            f"/api/v1/portal/{project.uuid}/issues/1/",
            data={'linked_ticket': 99},
            format='json'
        )
        request.user = project_creator

        seadb_api = Mock()
        issue = {'_pk': 1, 'linked_ticket': None}
        with patch('seahub.portal.apis.SeaDBAPI', return_value=seadb_api), \
                patch('seahub.portal.apis.get_portal_issue', return_value=(issue, {})), \
                patch('seahub.portal.apis.get_ticket', return_value=(None, {})):
            resp = PortalIssueView.as_view()(request, project_uuid=str(project.uuid), issue_id=1)

        assert resp.status_code == 404

    def test_unlink_ticket_success(self, factory, project_creator, real_project):
        project = real_project
        request = factory.put(
            f"/api/v1/portal/{project.uuid}/issues/1/",
            data={'linked_ticket': None},
            format='json'
        )
        request.user = project_creator

        seadb_api = Mock()
        issue = {'_pk': 1, 'linked_ticket': 10}
        ticket = {'_pk': 10, 'linked_connection_records': ['portal_1', '1_100']}
        with patch('seahub.portal.apis.SeaDBAPI', return_value=seadb_api), \
                patch('seahub.portal.apis.get_portal_issue', return_value=(issue, {})), \
                patch('seahub.portal.apis.get_ticket', return_value=(ticket, {})):
            resp = PortalIssueView.as_view()(request, project_uuid=str(project.uuid), issue_id=1)

        assert resp.status_code == 200
        # Should clear portal issue's linked_ticket
        portal_update = seadb_api.update_rows.call_args_list[-1]
        portal_rows = portal_update[0][2]
        assert any(r['row'].get('linked_ticket') is None for r in portal_rows)
        # Should remove portal_1 from ticket's linked_connection_records
        ticket_update = seadb_api.update_rows.call_args_list[0]
        ticket_rows = ticket_update[0][2]
        assert 'portal_1' not in ticket_rows[0]['row']['linked_connection_records']
        assert '1_100' in ticket_rows[0]['row']['linked_connection_records']

    def test_unlink_ticket_no_current_link(self, factory, project_creator, real_project):
        project = real_project
        request = factory.put(
            f"/api/v1/portal/{project.uuid}/issues/1/",
            data={'linked_ticket': None},
            format='json'
        )
        request.user = project_creator

        seadb_api = Mock()
        issue = {'_pk': 1, 'linked_ticket': None}
        with patch('seahub.portal.apis.SeaDBAPI', return_value=seadb_api), \
                patch('seahub.portal.apis.get_portal_issue', return_value=(issue, {})):
            resp = PortalIssueView.as_view()(request, project_uuid=str(project.uuid), issue_id=1)

        assert resp.status_code == 200
        # Should set linked_ticket to None on portal issue
        portal_update = seadb_api.update_rows.call_args_list[-1]
        portal_rows = portal_update[0][2]
        assert any(r['row'].get('linked_ticket') is None for r in portal_rows)


@pytest.mark.django_db
class TestPortalIssueViewCustomer:

    def _get(self, factory, project):
        return factory.get(f"/api/v1/portal/{project.uuid}/issues/1/")

    def test_internal_user_gets_customer_id(self, factory, real_project, project_creator):
        request = self._get(factory, real_project)
        request.user = project_creator
        issue = {'_pk': 1, 'customer_id': 7}
        columns = [{'name': 'customer_id', 'key': 'customer_id', 'type': 'int64'}]

        with patch('seahub.portal.permissions.PortalIssuePermission.has_permission', return_value=True), \
                patch('seahub.portal.apis.get_portal_issue', return_value=(issue, [])), \
                patch('seahub.portal.apis.can_access_portal_issue', return_value=True), \
                patch('seahub.portal.apis.list_portal_issue_comments_records', return_value=(issue, columns, '')), \
                patch('seahub.portal.apis.convert_select_field_names_to_option_ids'), \
                patch('seahub.portal.apis.is_project_user', return_value=True):
            resp = PortalIssueView.as_view()(request, project_uuid=str(real_project.uuid), issue_id=1)

        assert resp.status_code == 200
        assert resp.data['issue']['customer_id'] == 7
        assert any(column.get('name') == 'customer_id' for column in resp.data['columns'])

    def test_external_user_does_not_get_customer_id(self, factory, real_project):
        request = self._get(factory, real_project)
        request.user = SimpleNamespace(is_authenticated=False, is_active=False, username='external@example.com')
        issue = {'_pk': 1, 'customer_id': 7}
        columns = [{'name': 'customer_id', 'key': 'customer_id', 'type': 'int64'}]

        with patch('seahub.portal.permissions.PortalIssuePermission.has_permission', return_value=True), \
                patch('seahub.portal.apis.get_portal_issue', return_value=(issue, [])), \
                patch('seahub.portal.apis.can_access_portal_issue', return_value=True), \
                patch('seahub.portal.apis.list_portal_issue_comments_records', return_value=(issue, columns, '')), \
                patch('seahub.portal.apis.convert_select_field_names_to_option_ids'), \
                patch('seahub.portal.apis.is_project_user', return_value=False):
            resp = PortalIssueView.as_view()(request, project_uuid=str(real_project.uuid), issue_id=1)

        assert resp.status_code == 200
        assert 'customer_id' not in resp.data['issue']
        assert all(column.get('name') != 'customer_id' for column in resp.data['columns'])


@pytest.mark.django_db
class TestPortalIssuesViewPut:

    def test_put_invalid_row_id(self, factory, project_creator, real_project):
        project = real_project
        request = factory.put(
            f"/api/v1/portal/{project.uuid}/issues/",
            data={'issues_data': [{'row_id': 'abc', 'row': {'state': 'closed'}}]},
            format='json'
        )
        request.user = project_creator

        resp = PortalIssuesView.as_view()(request, project_uuid=str(project.uuid))

        assert resp.status_code == 400
        assert resp.data['error_msg'] == 'row_id invalid.'


@pytest.mark.django_db
class TestPortalIssueTypeAPIView:

    def test_put_updates_color_from_request_data(self, factory, project_creator, real_project):
        project = real_project
        request = factory.put(
            f"/api/v1/portal/{project.uuid}/portal-issues/types/type-1/",
            data={'color': '#000000', 'text_color': '#ffffff'},
            format='multipart'
        )
        request.user = project_creator

        seadb_api = Mock()
        base_metadata = {
            'tables': [{
                'id': 'table1',
                'columns': [{
                    'name': 'type',
                    'key': 'type_key',
                    'data': {'options': [{'id': 'type-1', 'name': 'Bug'}]},
                }],
            }]
        }

        with patch('seahub.portal.portal_issue_types.SeaDBAPI', return_value=seadb_api), \
                patch('seahub.portal.portal_issue_types.get_current_table_metadata', return_value=base_metadata['tables'][0]), \
                patch('seahub.portal.portal_issue_types.update_select_option') as mock_update_select_option:
            seadb_api.get_base_metadata.return_value = base_metadata
            resp = PortalIssueTypeAPIView.as_view()(request, project_uuid=str(project.uuid), type_id='type-1')

        assert resp.status_code == 200
        update_data = mock_update_select_option.call_args[0][-1]
        assert update_data['color'] == '#000000'
        assert update_data['text_color'] == '#ffffff'


@pytest.mark.django_db
class TestPortalIssueSubstateAPIView:

    def test_put_updates_fields_from_request_data(self, factory, project_creator, real_project):
        project = real_project
        request = factory.put(
            f"/api/v1/portal/{project.uuid}/portal-issues/substates/sub-1/",
            data={
                'description': 'Updated description',
                'color': '#000000',
                'text_color': '#ffffff',
                'parent_id': 'state-closed',
            },
            format='multipart'
        )
        request.user = project_creator

        seadb_api = Mock()
        table_meta = {
            'id': 'table1',
            'columns': [{
                'name': 'substate',
                'key': 'substate_key',
                'data': {
                    'options': [{'id': 'sub-1', 'name': 'New'}],
                    'cascade_settings': {'state-open': ['sub-1'], 'state-closed': []},
                },
            }],
        }

        with patch('seahub.portal.portal_issue_substates.SeaDBAPI', return_value=seadb_api), \
                patch('seahub.portal.portal_issue_substates.get_current_table_metadata', return_value=table_meta), \
                patch('seahub.portal.portal_issue_substates.update_select_option') as mock_update_select_option:
            seadb_api.get_base_metadata.return_value = {'tables': [table_meta]}
            resp = PortalIssueSubstateAPIView.as_view()(request, project_uuid=str(project.uuid), substate_id='sub-1')

        assert resp.status_code == 200
        update_data = mock_update_select_option.call_args[0][-1]
        assert update_data['description'] == 'Updated description'
        assert update_data['color'] == '#000000'
        assert update_data['text_color'] == '#ffffff'
