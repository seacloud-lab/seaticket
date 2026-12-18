import datetime
import json
import hmac
import hashlib
import os
import pytest
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock, call, patch
from uuid import uuid4

from seahub.project.connections import (
    ProjectConnectionsView,
    ProjectConnectionView,
    ProjectConnectionSyncView,
    ProjectConnectionDetailsView,
    ProjectConnectionMetaView,
    ProjectConnectionLogView,
    ProjectConnectionDeleteEmailView,
    ProjectConnectionsStatusView,
    ProjectConfluenceOauthStatusView,
    ProjectConnectionRecordView,
    ProjectConnectionRecordsView,
    GithubWebhookView,
    DiscourseWebhookView,
    ConnectionFileView,
    ProjectEmailOAuthQueryView,
    QueryIOStatus,
)
from seahub.project.views import email_oauth, email_oauth_callback
from seahub.project.oauth_utils import EmailOAuthUtils
from seahub.project.utils import extract_email_addresses_to_display, get_email_oauth_callback_url
from seahub.project.agent import AgentActionConfirmView
from seahub.seadb_models.models import SchemaTables
from seahub.project.models import ProjectAPIToken, ProjectConnectionOauth
from seahub.project.token_apis import (
    ProjectConnectionDetailByTokenView, ProjectConnectionListByTokenView,
    ProjectConnectionRowDetailByTokenView,
)
from seahub.portal.models import PortalCustomer
from seahub.project.constants import ConnectionType, EMAIL_ACCOUNT_TYPE_SHARED, EMAIL_OAUTH_CONFIGS
from seahub.utils.storage import FileNotFound
from seahub.settings import GITHUB_WEBHOOK_SECRET
from seahub import settings


class DummySession(dict):
    modified = False


def test_io_status_requires_authentication(factory):
    request = factory.get('/api/v1/query-io-status/', {'task_id': 'task-1'})
    with patch('seahub.project.connections.query_io_task_status') as query_status:
        response = QueryIOStatus.as_view()(request)

    assert response.status_code in (401, 403)
    query_status.assert_not_called()


class TestEmailOAuthUtils:

    def test_oauthlib_relaxes_token_scope_validation(self):
        assert os.environ['OAUTHLIB_RELAX_TOKEN_SCOPE'] == '1'

    def test_oauth_scopes_include_mailbox_write_permissions(self):
        assert EMAIL_OAUTH_CONFIGS['Gmail']['scopes']['personal'][0] == \
            'https://www.googleapis.com/auth/gmail.modify'
        assert 'Mail.ReadWrite' in EMAIL_OAUTH_CONFIGS['Microsoft']['scopes']['personal']
        assert 'Mail.ReadWrite.Shared' in EMAIL_OAUTH_CONFIGS['Microsoft']['scopes'][EMAIL_ACCOUNT_TYPE_SHARED]

    @pytest.mark.parametrize('provider,account_type,expected_scopes', [
        ('Gmail', 'personal', [
            'https://www.googleapis.com/auth/gmail.modify',
            'https://www.googleapis.com/auth/gmail.settings.basic',
        ]),
        ('Microsoft', 'personal', ['offline_access', 'Mail.ReadWrite', 'Mail.Send', 'openid', 'profile', 'email', 'User.Read']),
        ('Microsoft', 'shared', ['offline_access', 'Mail.ReadWrite.Shared', 'Mail.Send.Shared', 'openid', 'profile', 'email', 'User.Read']),
    ])
    def test_platform_scopes_include_identity_permissions(
            self, provider, account_type, expected_scopes):
        provider_config = EMAIL_OAUTH_CONFIGS[provider]
        with patch.object(settings, provider_config['client_id_setting'], 'platform-id', create=True), \
                patch.object(settings, provider_config['client_secret_setting'], 'platform-secret', create=True):
            oauth_config = EmailOAuthUtils._get_oauth_config(provider, account_type)
        assert oauth_config['scopes'] == expected_scopes

    def test_get_oauth_session_ignores_expired_transactions(self):
        now = datetime.datetime(2026, 8, 3, tzinfo=datetime.timezone.utc)
        current_timestamp = now.timestamp()
        request = SimpleNamespace(session=DummySession({
            'oauth_email_connection': {
                'expired-state': {'created_at': current_timestamp - 601},
                'active-state': {'created_at': current_timestamp},
            }
        }))

        with patch('seahub.project.oauth_utils.timezone.now', return_value=now):
            oauth_data = EmailOAuthUtils.get_oauth_session(request, 'active-state')
            expired_data = EmailOAuthUtils.get_oauth_session(request, 'expired-state')

        assert oauth_data == {'created_at': current_timestamp}
        assert expired_data is None
        # The lookup must not write: this is called by the 2s polling endpoint,
        # and a write there can save a stale snapshot over the callback's
        # just-written failure. The prune is still applied on write paths.
        assert request.session.modified is False

    @pytest.mark.parametrize('provider,account_type', [
        ('Gmail', 'personal'), ('Microsoft', 'personal'), ('Microsoft', 'shared'),
    ])
    def test_oauth_uses_platform_config_only(self, factory, provider, account_type):
        config = {
            'server_provider': provider, 'account_type': account_type,
            'sender_email': 'shared@example.com', 'sender_name': 'Support',
        }
        request = factory.post('/', data={'name': 'Mail', 'config': config}, format='json')
        provider_config = EMAIL_OAUTH_CONFIGS[provider]
        with patch.object(settings,
                          provider_config['client_id_setting'], 'platform-id', create=True), \
                patch.object(settings,
                             provider_config['client_secret_setting'], 'platform-secret', create=True):
            payload, error = EmailOAuthUtils.build_email_oauth_config(request)
            assert error is None
            assert payload['oauth_config']['client_id'] == 'platform-id'
            assert payload['oauth_config']['client_secret'] == 'platform-secret'
            assert payload['oauth_config']['authority_url'] == provider_config['authority_url']
            assert payload['oauth_config']['token_url'] == provider_config['token_url']
            expected_scopes = list(provider_config['scopes'][account_type])
            expected_scopes.extend(provider_config['identity_scopes'])
            assert payload['oauth_config']['scopes'] == list(dict.fromkeys(expected_scopes))
            assert ('sender_email' in payload['config']) == (account_type != 'personal')
            assert EmailOAuthUtils._get_oauth_config(provider, account_type) == payload['oauth_config']

    @pytest.mark.parametrize('config', [
        {'server_provider': 'Gmail', 'account_type': 'shared'},
        {'server_provider': 'Microsoft', 'account_type': 'shared', 'sender_email': ''},
        {'server_provider': 'Microsoft', 'account_type': 'shared', 'sender_email': 'invalid'},
    ])
    def test_rejects_invalid_account_configuration(self, factory, config):
        request = factory.post('/', data={'name': 'Mail', 'config': config}, format='json')
        payload, error = EmailOAuthUtils.build_email_oauth_config(request)
        assert payload is None
        assert error.status_code == 400

    @pytest.mark.parametrize('provider,account_type', [('Microsoft', 'shared')])
    def test_callback_preserves_specified_sender(self, factory, user, provider, account_type):
        transaction = TestProjectEmailOAuthCallbackView._oauth_transaction('project-id')
        transaction['config'] = {
            'server_provider': provider, 'account_type': account_type,
            'sender_email': 'shared@example.com', 'sender_name': 'Support',
        }
        request = factory.get('/?state=state-1')
        request.user = user
        request.session = DummySession({'oauth_email_connection': {'state-1': transaction}})
        oauth_session = Mock()
        oauth_session.fetch_token.return_value = {'access_token': 'access', 'refresh_token': 'refresh', 'expires_at': 123456}
        with patch('seahub.project.views.Projects.objects.get_project_by_uuid', return_value=Mock()), \
                patch('seahub.project.views.check_project_admin_permission', return_value=True), \
                patch('seahub.project.views.OAuth2Session', return_value=oauth_session), \
                patch('seahub.project.views.fetch_oauth_email_sender_info') as profile, \
                patch('seahub.project.views.render'):
            email_oauth_callback(request)
        profile.assert_not_called()
        result = request.session['oauth_email_connection']['state-1']
        assert result['status'] == 'authorized'
        assert result['config']['sender_email'] == 'shared@example.com'
        assert result['config']['sender_name'] == 'Support'

    @pytest.mark.parametrize('changed_key,value', [
        ('sender_email', 'other@example.com'), ('account_type', 'personal'),
    ])
    def test_modify_rejects_mailbox_and_authorization_changes(self, factory, user, changed_key, value):
        config = {'server_provider': 'Microsoft', 'account_type': 'shared',
                   'sender_email': 'shared@example.com'}
        record = Mock(type='email', config=json.dumps(config))
        request = factory.put('/', data={'config': json.dumps({changed_key: value})}, format='json')
        request.user = user
        with patch('seahub.project.connections.Projects.objects.get_project_by_uuid', return_value=Mock()), \
                patch('seahub.project.connections.check_project_admin_permission', return_value=True), \
                patch('seahub.project.connections.ProjectConnections.objects.get_connection_in_project_by_id', return_value=record), \
                patch.object(ProjectConnectionView, 'throttle_classes', []), \
                patch('seahub.project.connections.ProjectConnections.objects.modify') as modify:
            result = ProjectConnectionView.as_view()(request, project_uuid='project-id', connection_id=1)
        assert result.status_code == 400
        modify.assert_not_called()



class TestProjectConnectionsView:

    def test_get_feature_not_enabled(self, factory, no_org_user, real_project):
        project = real_project
        request = factory.get(f"/api/v1/project/{project.uuid}/connections/")
        request.user = no_org_user

        resp = ProjectConnectionsView.as_view()(request, project_uuid=project.uuid)

        assert resp.status_code == 403

    def test_get_project_not_found(self, factory, project_creator):
        project_uuid = '00000000-0000-0000-0000-000000000000'
        request = factory.get(f"/api/v1/project/{project_uuid}/connections/")
        request.user = project_creator

        resp = ProjectConnectionsView.as_view()(request, project_uuid=project_uuid)

        assert resp.status_code == 404

    def test_get_permission_denied(self, factory, no_org_user, real_project):
        project = real_project
        request = factory.get(f"/api/v1/project/{project.uuid}/connections/")
        request.user = no_org_user

        resp = ProjectConnectionsView.as_view()(request, project_uuid=project.uuid)

        assert resp.status_code == 403

    def test_get_success(self, factory, project_creator, real_project, site_connection):
        project = real_project
        request = factory.get(f"/api/v1/project/{project.uuid}/connections/")
        request.user = project_creator

        resp = ProjectConnectionsView.as_view()(request, project_uuid=project.uuid)

        assert resp.status_code == 200
        assert 'records' in resp.data
        assert site_connection.id in [r['id'] for r in resp.data['records']]

    def test_get_non_admin_returns_connection_config_allowlist(self, factory, project_creator, real_project, connection_factory):
        connection = connection_factory(connection_type='discourse_forum', config={
            'url': 'https://forum.example.com',
            'api_token': 'secret-token',
            'server_provider': 'Gmail',
            'unknown_public_field': 'not-allowed',
        })
        request = factory.get(f'/api/v1/project/{real_project.uuid}/connections/')
        request.user = project_creator

        with patch('seahub.project.connections.check_project_admin_permission', return_value=False):
            resp = ProjectConnectionsView.as_view()(request, project_uuid=real_project.uuid)

        assert resp.status_code == 200
        record = next(item for item in resp.data['records'] if item['id'] == connection.id)
        assert record['config'] == {'url': 'https://forum.example.com'}

    def test_post_feature_not_enabled(self, factory, no_org_user, real_project):
        project = real_project
        request = factory.post(f"/api/v1/project/{project.uuid}/connections/", data={})
        request.user = no_org_user

        resp = ProjectConnectionsView.as_view()(request, project_uuid=project.uuid)

        assert resp.status_code == 403

    def test_post_project_admin_does_not_need_can_add_project(self, factory, project_creator, real_project):
        project = real_project
        project_creator.permissions = type(project_creator.permissions)(can_add_project=lambda: False)

        request = factory.post(
            f"/api/v1/project/{project.uuid}/connections/",
            data={'name': 'c1', 'config': '{}', 'type': 'site'},
        )
        request.user = project_creator

        record = Mock(id=11)
        record.to_dict.return_value = {'id': 11, 'name': 'c1', 'type': 'site'}
        with patch('seahub.project.connections.create_connection', return_value=(record, None)), \
                patch('seahub.project.connections.add_connection_sync_task'):
            resp = ProjectConnectionsView.as_view()(request, project_uuid=project.uuid)

        assert resp.status_code == 201

    def test_post_missing_name(self, factory, project_creator, real_project):
        project = real_project
        request = factory.post(f"/api/v1/project/{project.uuid}/connections/", data={'config': '{}', 'type': 'site'})
        request.user = project_creator

        resp = ProjectConnectionsView.as_view()(request, project_uuid=project.uuid)

        assert resp.status_code == 400

    def test_post_missing_config(self, factory, project_creator, real_project):
        project = real_project
        request = factory.post(f"/api/v1/project/{project.uuid}/connections/", data={'name': 'c1', 'type': 'site'})
        request.user = project_creator

        resp = ProjectConnectionsView.as_view()(request, project_uuid=project.uuid)

        assert resp.status_code == 400

    def test_post_type_not_support(self, factory, project_creator, real_project):
        project = real_project
        request = factory.post(
            f"/api/v1/project/{project.uuid}/connections/",
            data={'name': 'c1', 'config': '{}', 'type': 'not_support'}
        )
        request.user = project_creator

        resp = ProjectConnectionsView.as_view()(request, project_uuid=project.uuid)

        assert resp.status_code == 404

    def test_post_project_not_found(self, factory, project_creator):
        project_uuid = '00000000-0000-0000-0000-000000000000'
        request = factory.post(f"/api/v1/project/{project_uuid}/connections/", data={'name': 'c1', 'config': '{}', 'type': 'site'})
        request.user = project_creator

        resp = ProjectConnectionsView.as_view()(request, project_uuid=project_uuid)

        assert resp.status_code == 404

    def test_post_admin_permission_denied(self, factory, auth_user, real_project):
        project = real_project
        request = factory.post(
            f"/api/v1/project/{project.uuid}/connections/",
            data={'name': 'c1', 'config': '{}', 'type': 'site'}
        )
        request.user = auth_user

        resp = ProjectConnectionsView.as_view()(request, project_uuid=project.uuid)

        assert resp.status_code == 403

    def test_post_enable_create_false(self, factory, project_creator, real_project):
        project = real_project
        request = factory.post(
            f"/api/v1/project/{project.uuid}/connections/",
            data={'name': 'c1', 'config': '{}', 'type': 'site'}
        )
        request.user = project_creator

        with patch('seahub.project.connections.ProjectConnections.objects.enable_create', return_value=False):
            resp = ProjectConnectionsView.as_view()(request, project_uuid=project.uuid)

        assert resp.status_code == 500

    def test_post_create_success_site(self, factory, project_creator, real_project):
        project = real_project
        request = factory.post(f"/api/v1/project/{project.uuid}/connections/", data={'name': 'c1', 'config': '{}', 'type': 'site'})
        request.user = project_creator

        record = Mock()
        record.id = 11
        record.to_dict.return_value = {'id': 11, 'name': 'c1', 'type': 'site'}

        seadb_api = Mock()

        with patch('seahub.project.connections.ProjectConnections.objects.create', return_value=record), \
                patch('seahub.project.seadb_api.SeaDBAPI', return_value=seadb_api), \
                patch('seahub.seadb_models.utils.init_seadb_tables_from_schema'), \
                patch('seahub.project.connections.add_connection_sync_task') as add_task_mock:
            resp = ProjectConnectionsView.as_view()(request, project_uuid=project.uuid)

        assert resp.status_code == 201
        assert 'record' in resp.data
        assert resp.data['record']['id'] == 11
        add_task_mock.assert_called_once()

    @pytest.mark.parametrize('provider', ['Gmail', 'Microsoft'])
    def test_post_email_associates_callback_oauth_record(
            self, factory, project_creator, real_project, connection_factory,
            provider):
        state = 'state-1'
        connection_factory(
            connection_type='email',
            name='existing-mail-conn',
            config={'username': 'existing@example.com', 'password': 'password'},
        )
        request = factory.post(
            f'/api/v1/project/{real_project.uuid}/connections/',
            data={
                'name': 'mail-conn',
                'type': 'email',
                'config': json.dumps({
                    'server_provider': provider,
                    'account_type': 'personal',
                    'sync_years': 2,
                }),
                'oauth_state': state,
            },
        )
        request.user = project_creator
        request.session = DummySession({
            'oauth_email_connection': {
                state: {
                    'created_at': datetime.datetime.now().timestamp(),
                    'project_uuid': real_project.uuid,
                    'status': 'authorized',
                    'name': 'mail-conn',
                    'config': {
                        'server_provider': provider,
                        'account_type': 'personal',
                        'sync_years': 5,
                    },
                    'access_token': 'access-token',
                    'refresh_token': 'refresh-token',
                    'expires_at': 123456,
                },
            },
        })

        record = Mock(id=11)
        record.to_dict.return_value = {'id': 11, 'name': 'mail-conn', 'type': 'email'}
        with patch('seahub.project.connections.create_connection', return_value=(record, None)) as create_connection_mock, \
                patch.object(settings, EMAIL_OAUTH_CONFIGS[provider]['client_id_setting'], 'platform-id', create=True), \
                patch.object(settings, EMAIL_OAUTH_CONFIGS[provider]['client_secret_setting'], 'platform-secret', create=True), \
                patch('seahub.project.connections.ProjectConnectionOauth.objects.upsert_connection_token') as upsert_connection_token_mock:
            resp = ProjectConnectionsView.as_view()(request, project_uuid=real_project.uuid)

        assert resp.status_code == 201
        created_config = create_connection_mock.call_args.args[4]
        assert created_config['sync_years'] == 2
        assert created_config['server_provider'] == provider
        upsert_connection_token_mock.assert_called_once_with(
            real_project.uuid, 11, 'access-token', 123456, 'refresh-token'
        )
        oauth_data = request.session['oauth_email_connection'][state]
        assert oauth_data['status'] == 'success'
        assert oauth_data['connection_id'] == 11

    def test_post_confluence_requires_workspace_id(self, factory, project_creator, real_project):
        project = real_project
        request = factory.post(
            f"/api/v1/project/{project.uuid}/connections/",
            data={'name': 'cf1', 'config': json.dumps({}), 'type': 'confluence'}
        )
        request.user = project_creator

        resp = ProjectConnectionsView.as_view()(request, project_uuid=project.uuid)

        assert resp.status_code == 400
        assert resp.data['error_msg'] == 'workspace_id invalid.'

    def test_post_confluence_requires_oauth(self, factory, project_creator, real_project):
        project = real_project
        request = factory.post(
            f"/api/v1/project/{project.uuid}/connections/",
            data={'name': 'cf1', 'config': json.dumps({'workspace_id': 'workspace-1'}), 'type': 'confluence'}
        )
        request.user = project_creator

        resp = ProjectConnectionsView.as_view()(request, project_uuid=project.uuid)

        assert resp.status_code == 400
        assert resp.data['error_msg'] == 'Confluence OAuth authorization is required.'

    def test_post_general_task_does_not_require_table(self, factory, project_creator, real_project):
        request = factory.post(
            f'/api/v1/project/{real_project.uuid}/connections/',
            data={
                'name': 'tasks',
                'config': json.dumps({'base_url': 'https://adapter.example.com/tasks/product-tasks/'}),
                'type': 'general_task',
            },
        )
        request.user = project_creator

        record = Mock()
        record.id = 11
        record.to_dict.return_value = {'id': 11, 'name': 'tasks', 'type': 'general_task'}

        with patch('seahub.project.utils.ENABLE_GENERAL_TASK', True), \
                patch('seahub.project.connections.ProjectConnections.objects.create', return_value=record), \
                patch('seahub.project.seadb_api.SeaDBAPI'), \
                patch('seahub.seadb_models.utils.init_seadb_tables_from_schema'), \
                patch('seahub.project.connections.add_connection_sync_task'):
            resp = ProjectConnectionsView.as_view()(request, project_uuid=real_project.uuid)

        assert resp.status_code == 201


class TestProjectConnectionView:

    def test_github_config_cannot_use_unapproved_installation(
            self, factory, project_creator, real_project, connection_factory):
        connection = connection_factory(connection_type='github_issue', config={
            'installation_id': '42', 'repository': 'https://github.com/acme/repo',
        })
        request = factory.put('/', {'config': json.dumps({'installation_id': '99'})}, format='json')
        request.user = project_creator
        with patch('seahub.project.connections.ProjectConnections.objects.modify') as modify:
            response = ProjectConnectionView.as_view()(
                request, project_uuid=str(real_project.uuid), connection_id=str(connection.id),
            )
        assert response.status_code == 403
        modify.assert_not_called()

    def test_get_project_not_found(self, factory, project_creator, site_connection):
        project_uuid = '00000000-0000-0000-0000-000000000000'
        request = factory.get(f"/api/v1/project/{project_uuid}/connections/{site_connection.id}/")
        request.user = project_creator

        resp = ProjectConnectionView.as_view()(request, project_uuid=project_uuid, connection_id=site_connection.id)

        assert resp.status_code == 404

    def test_get_permission_denied(self, factory, no_org_user, real_project, site_connection):
        project = real_project
        request = factory.get(f"/api/v1/project/{project.uuid}/connections/{site_connection.id}/")
        request.user = no_org_user

        resp = ProjectConnectionView.as_view()(request, project_uuid=project.uuid, connection_id=site_connection.id)

        assert resp.status_code == 403

    def test_get_connection_not_found(self, factory, project_creator, real_project):
        project = real_project
        request = factory.get(f"/api/v1/project/{project.uuid}/connections/99999/")
        request.user = project_creator

        resp = ProjectConnectionView.as_view()(request, project_uuid=project.uuid, connection_id='99999')

        assert resp.status_code == 404

    def test_get_success(self, factory, project_creator, real_project, site_connection):
        project = real_project
        request = factory.get(f"/api/v1/project/{project.uuid}/connections/{site_connection.id}/")
        request.user = project_creator

        resp = ProjectConnectionView.as_view()(request, project_uuid=project.uuid, connection_id=str(site_connection.id))

        assert resp.status_code == 200
        assert resp.data['record']['id'] == site_connection.id

    def test_get_non_admin_returns_connection_config_allowlist(self, factory, project_creator, real_project, connection_factory):
        connection = connection_factory(connection_type='seafile', config={
            'server_url': 'https://seafile.example.com',
            'repo_id': 'repo-123',
            'api_token': 'secret-token',
            'unknown_public_field': 'not-allowed',
        })
        request = factory.get(f'/api/v1/project/{real_project.uuid}/connections/{connection.id}/')
        request.user = project_creator

        with patch('seahub.project.connections.check_project_admin_permission', return_value=False):
            resp = ProjectConnectionView.as_view()(
                request, project_uuid=real_project.uuid, connection_id=str(connection.id)
            )

        assert resp.status_code == 200
        assert resp.data['record']['config'] == {
            'server_url': 'https://seafile.example.com',
            'repo_id': 'repo-123',
        }

    def test_get_non_admin_can_see_github_repository_not_installation_id(
            self, factory, project_creator, real_project, connection_factory):
        connection = connection_factory(connection_type='github_issue', config={
            'repository': 'https://github.com/example/repo',
            'installation_id': '12345',
            'webhook_secret': 'secret',
        })
        request = factory.get(f'/api/v1/project/{real_project.uuid}/connections/{connection.id}/')
        request.user = project_creator

        with patch('seahub.project.connections.check_project_admin_permission', return_value=False):
            resp = ProjectConnectionView.as_view()(
                request, project_uuid=real_project.uuid, connection_id=str(connection.id)
            )

        assert resp.status_code == 200
        assert resp.data['record']['config'] == {
            'repository': 'https://github.com/example/repo',
        }

    def test_get_admin_includes_connection_config(self, factory, project_creator, real_project, connection_factory):
        connection = connection_factory(config={'api_token': 'secret-token'})
        request = factory.get(f'/api/v1/project/{real_project.uuid}/connections/{connection.id}/')
        request.user = project_creator

        resp = ProjectConnectionView.as_view()(
            request, project_uuid=real_project.uuid, connection_id=str(connection.id)
        )

        assert resp.status_code == 200
        assert resp.data['record']['config']['api_token'] == 'secret-token'


class TestProjectConnectionListByTokenView:
    def test_get_does_not_return_connection_config(self, factory, project_creator, real_project, connection_factory):
        connection_factory(config={'api_token': 'secret-token'})
        api_token = ProjectAPIToken.objects.add(real_project, 'test-app', project_creator.username, 'rw')
        request = factory.get(
            '/api/v1/project/connection-list/',
            HTTP_AUTHORIZATION=f'Token {api_token.token}',
        )

        resp = ProjectConnectionListByTokenView.as_view()(request)

        assert resp.status_code == 200
        assert resp.data['records']
        assert all('config' not in record for record in resp.data['records'])

    def test_put_project_admin_does_not_need_can_add_project(self, factory, project_creator, real_project, site_connection):
        project = real_project
        project_creator.permissions = type(project_creator.permissions)(can_add_project=lambda: False)

        request = factory.put(f"/api/v1/project/{project.uuid}/connections/{site_connection.id}/", data={'name': 'c2'}, format='json')
        request.user = project_creator

        resp = ProjectConnectionView.as_view()(request, project_uuid=project.uuid, connection_id=site_connection.id)

        assert resp.status_code == 200
        site_connection.refresh_from_db()
        assert site_connection.name == 'c2'

    def test_put_admin_permission_denied(self, factory, auth_user, real_project, site_connection):
        project = real_project
        request = factory.put(f"/api/v1/project/{project.uuid}/connections/{site_connection.id}/", data={'name': 'c2'}, format='json')
        request.user = auth_user

        resp = ProjectConnectionView.as_view()(request, project_uuid=project.uuid, connection_id=site_connection.id)

        assert resp.status_code == 403

    def test_put_enable_modify_false(self, factory, project_creator, real_project, site_connection):
        project = real_project
        request = factory.put(
            f"/api/v1/project/{project.uuid}/connections/{site_connection.id}/",
            data={'config': '{"a": 1}'},
            format='json'
        )
        request.user = project_creator

        with patch('seahub.project.connections.ProjectConnections.objects.enable_modify', return_value=False):
            resp = ProjectConnectionView.as_view()(request, project_uuid=project.uuid, connection_id=str(site_connection.id))

        assert resp.status_code == 400

    def test_put_success(self, factory, project_creator, real_project, site_connection):
        project = real_project
        request = factory.put(
            f"/api/v1/project/{project.uuid}/connections/{site_connection.id}/",
            data={'name': 'c2'},
            format='json'
        )
        request.user = project_creator

        resp = ProjectConnectionView.as_view()(request, project_uuid=project.uuid, connection_id=str(site_connection.id))

        assert resp.status_code == 200
        assert resp.data['record']['name'] == 'c2'
        assert resp.data['record']['id'] == site_connection.id

        site_connection.refresh_from_db()
        assert site_connection.name == 'c2'

    def test_put_allows_general_task_resource_change(
        self, factory, project_creator, real_project, connection_factory
    ):
        connection = connection_factory(
            connection_type='general_task',
            config={
                'base_url': 'https://adapter.example.com/tasks/product-tasks/',
            },
        )
        request = factory.put(
            f'/api/v1/project/{real_project.uuid}/connections/{connection.id}/',
            data={'config': json.dumps({'base_url': 'https://adapter.example.com/tasks/delivery-tasks/'})},
            format='json',
        )
        request.user = project_creator

        resp = ProjectConnectionView.as_view()(
            request, project_uuid=real_project.uuid, connection_id=connection.id
        )

        assert resp.status_code == 200
        connection.refresh_from_db()
        assert json.loads(connection.config)['base_url'] == 'https://adapter.example.com/tasks/delivery-tasks/'

    def test_delete_admin_permission_denied(self, factory, auth_user, real_project, site_connection):
        project = real_project
        request = factory.delete(f"/api/v1/project/{project.uuid}/connections/{site_connection.id}/", data={}, format='json')
        request.user = auth_user

        resp = ProjectConnectionView.as_view()(request, project_uuid=project.uuid, connection_id=site_connection.id)

        assert resp.status_code == 403

    def test_delete_success_without_can_add_project(self, factory, project_creator, real_project, site_connection):
        project = real_project
        project_creator.permissions = type(project_creator.permissions)(can_add_project=lambda: False)
        request = factory.delete(
            f"/api/v1/project/{project.uuid}/connections/{site_connection.id}/",
            data={},
            format='json'
        )
        request.user = project_creator

        resp = ProjectConnectionView.as_view()(request, project_uuid=project.uuid, connection_id=str(site_connection.id))

        assert resp.status_code == 200
        assert resp.data['success'] is True

        site_connection.refresh_from_db()
        assert site_connection.deleted is True


class TestProjectEmailOAuthCallbackView:

    @staticmethod
    def _oauth_transaction(project_uuid, state='state-1'):
        return {
            'oauth_state': state,
            'project_uuid': project_uuid,
            'created_at': datetime.datetime.now().timestamp(),
            'status': 'in-progress',
            'name': 'mail-conn',
            'config': {
                'server_provider': 'Microsoft',
                'account_type': 'personal',
            },
            'oauth_config': {
                'client_id': 'cid',
                'client_secret': 'secret',
                'token_url': 'https://login.microsoftonline.com/common/oauth2/v2.0/token',
                'scopes': ['User.Read', 'Mail.Read', 'Mail.Send', 'offline_access'],
            },
            'connection_id': None,
            'error_msg': '',
        }

    def test_callback_fetches_sender_profile_for_microsoft(self, factory, project_creator, real_project):
        project = real_project
        session = DummySession({
            'oauth_email_connection': {
                'state-1': self._oauth_transaction(project.uuid),
            }
        })
        request = factory.get(
            '/api/v1/connections/email/oauth/callback/?state=state-1'
        )
        request.user = project_creator
        request.session = session
        request.is_mobile = False
        request.is_tablet = False

        oauth_session = Mock()
        oauth_session.fetch_token.return_value = {
            'refresh_token': 'refresh-1',
            'access_token': 'access-1',
            'expires_at': 123456,
        }
        record = SimpleNamespace(id=123)

        with patch('seahub.project.views.OAuth2Session', return_value=oauth_session) as oauth_session_cls, \
                patch('seahub.project.views.fetch_oauth_email_sender_info', return_value={
                    'sender_name': 'Adele Vance',
                    'sender_email': 'adele@example.com',
                    'username': 'adele@example.com',
                }) as fetch_sender_mock, \
                patch('seahub.project.views.ProjectConnectionOauth.objects.upsert_token') as upsert_mock:
            resp = email_oauth_callback(request)

        assert resp.status_code == 200
        assert oauth_session_cls.call_args.kwargs['scope'] == [
            'User.Read', 'Mail.Read', 'Mail.Send', 'offline_access'
        ]
        final_config = request.session['oauth_email_connection']['state-1']['config']
        assert final_config['sender_name'] == 'Adele Vance'
        assert final_config['sender_email'] == 'adele@example.com'
        assert final_config['username'] == 'adele@example.com'
        assert request.session.modified is True
        fetch_sender_mock.assert_called_once()
        assert oauth_session.fetch_token.call_args.kwargs['authorization_response'] == \
            get_email_oauth_callback_url() + '?state=state-1'
        upsert_mock.assert_not_called()
        assert request.session['oauth_email_connection']['state-1']['access_token'] == 'access-1'
        assert request.session['oauth_email_connection']['state-1']['refresh_token'] == 'refresh-1'
        assert request.session['oauth_email_connection']['state-1']['expires_at'] == 123456
        assert request.session['oauth_email_connection']['state-1']['status'] == 'authorized'

    def test_callback_failure_is_saved_without_type_error(self, factory, project_creator, real_project, caplog):
        session = DummySession({
            'oauth_email_connection': {
                'state-1': self._oauth_transaction(real_project.uuid),
            }
        })
        request = factory.get('/api/v1/connections/email/oauth/callback/?state=state-1')
        request.user = project_creator
        request.session = session
        request.is_mobile = False
        request.is_tablet = False

        oauth_session = Mock()
        sensitive_value = 'sensitive-oauth-error-details'
        error = Exception(sensitive_value)
        error.client_secret = sensitive_value
        oauth_session.fetch_token.side_effect = error

        with patch('seahub.project.views.OAuth2Session', return_value=oauth_session):
            resp = email_oauth_callback(request)

        assert resp.status_code == 200
        oauth_data = request.session['oauth_email_connection']['state-1']
        assert oauth_data['status'] == 'failure'
        assert oauth_data['error_msg'] == 'Failed to request token, please check your connection configurations'
        assert 'Email OAuth token exchange failed' in caplog.text
        assert sensitive_value not in caplog.text
        assert session['oauth_email_connection']['state-1']['oauth_config']['token_url'] not in caplog.text
        assert all(record.exc_info is None for record in caplog.records)

    def test_callback_only_updates_transaction_for_its_state(self, factory, project_creator, real_project):
        session = DummySession({
            'oauth_email_connection': {
                'state-1': self._oauth_transaction(real_project.uuid),
                'state-2': self._oauth_transaction('missing-project', state='state-2'),
            }
        })
        request = factory.get('/api/v1/connections/email/oauth/callback/?state=state-2')
        request.user = project_creator
        request.session = session
        request.is_mobile = False
        request.is_tablet = False

        resp = email_oauth_callback(request)

        assert resp.status_code == 200
        assert request.session['oauth_email_connection']['state-1']['status'] == 'in-progress'
        assert request.session['oauth_email_connection']['state-2']['status'] == 'failure'

    def _transaction_with_status(self, project_uuid, status, state='state-1'):
        transaction = self._oauth_transaction(project_uuid, state=state)
        transaction['status'] = status
        return transaction

    def _build_callback_request(self, factory, project_creator, real_project, query, status):
        session = DummySession({
            'oauth_email_connection': {
                'state-1': self._transaction_with_status(real_project.uuid, status),
            }
        })
        request = factory.get('/api/v1/connections/email/oauth/callback/?' + query)
        request.user = project_creator
        request.session = session
        request.is_mobile = False
        request.is_tablet = False
        return request

    def test_repeat_callback_on_authorized_transaction_is_idempotent(
            self, factory, project_creator, real_project):
        # Reproduces the bug: the success path pops oauth_config, so a repeat
        # visit used to fall through to the oauth_config check, report
        # 'Invalid request', and clobber the transaction into 'failure' --
        # which then also blocked connection creation.
        request = self._build_callback_request(
            factory, project_creator, real_project, 'state=state-1&code=used-code', 'authorized')

        with patch('seahub.project.views.OAuth2Session') as oauth_session_cls:
            resp = email_oauth_callback(request)

        assert resp.status_code == 200
        oauth_session_cls.assert_not_called()
        assert request.session['oauth_email_connection']['state-1']['status'] == 'authorized'
        assert request.session.modified is False

    def test_repeat_callback_on_created_connection_shows_success(
            self, factory, project_creator, real_project):
        request = self._build_callback_request(
            factory, project_creator, real_project, 'state=state-1&code=used-code', 'success')

        with patch('seahub.project.views.OAuth2Session') as oauth_session_cls:
            resp = email_oauth_callback(request)

        assert resp.status_code == 200
        oauth_session_cls.assert_not_called()
        assert request.session['oauth_email_connection']['state-1']['status'] == 'success'

    def test_failed_transaction_can_be_retried(self, factory, project_creator, real_project):
        # A failure may occur before the code is redeemed (oauthlib raises on
        # insecure transport before any HTTP call), so a repeat visit must not
        # be frozen on the stored error.
        request = self._build_callback_request(
            factory, project_creator, real_project, 'state=state-1&code=retry-code', 'failure')

        oauth_session = Mock()
        oauth_session.fetch_token.side_effect = Exception('still failing')
        with patch('seahub.project.views.OAuth2Session', return_value=oauth_session):
            resp = email_oauth_callback(request)

        assert resp.status_code == 200
        oauth_session.fetch_token.assert_called_once()

    def test_provider_error_is_surfaced_without_token_exchange(
            self, factory, project_creator, real_project):
        # Passing a provider error to fetch_token makes oauthlib raise inside
        # the token exchange, which used to surface as the misleading
        # 'Failed to request token, please check your connection configurations'.
        request = self._build_callback_request(
            factory, project_creator, real_project,
            'state=state-1&error=server_error&error_description=AADSTS90033', 'in-progress')

        with patch('seahub.project.views.OAuth2Session') as oauth_session_cls:
            resp = email_oauth_callback(request)

        assert resp.status_code == 200
        oauth_session_cls.assert_not_called()
        stored = request.session['oauth_email_connection']['state-1']
        assert stored['status'] == 'failure'
        assert 'AADSTS90033' in stored['error_msg']


class TestProjectEmailOAuthViews:

    def test_login_uses_server_config_and_returns_state(self, factory, project_creator, real_project):
        request = factory.post(
            f'/api/v1/project/{real_project.uuid}/connections/email/oauth/login/',
            data={
                'name': 'mail-conn',
                'config': {
                    'server_provider': 'Microsoft',
                    'account_type': 'personal',
                },
            },
            format='json',
        )
        request.user = project_creator
        request.session = DummySession()

        oauth_session = Mock()
        oauth_session.authorization_url.return_value = ('https://provider.example/authorize?state=state-1', 'state-1')

        with patch('seahub.project.oauth_utils.EmailOAuthUtils._get_oauth_config', return_value={
            'client_id': 'cid', 'client_secret': 'secret',
            'authority_url': 'https://login.microsoftonline.com/common/oauth2/v2.0/authorize',
            'token_url': 'https://login.microsoftonline.com/common/oauth2/v2.0/token',
            'scopes': ['User.Read'], 'authority_args': {'prompt': 'consent'},
        }), patch('seahub.project.views.OAuth2Session', return_value=oauth_session) as oauth_session_cls:
            resp = email_oauth(request, project_uuid=real_project.uuid)

        assert resp.status_code == 200
        assert json.loads(resp.content)['state'] == 'state-1'
        assert request.session['oauth_email_connection']['state-1']['project_uuid'] == real_project.uuid
        assert oauth_session_cls.call_args.kwargs['scope'] == ['User.Read']
        assert oauth_session_cls.call_args.kwargs['redirect_uri'] == get_email_oauth_callback_url()

    def test_query_requires_matching_transaction_project(self, factory, project_creator, real_project):
        request = factory.get(
            f'/api/v1/project/{real_project.uuid}/connections/email/oauth/query/?state=state-1'
        )
        request.user = project_creator
        request.session = DummySession({
            'oauth_email_connection': {
                'state-1': TestProjectEmailOAuthCallbackView._oauth_transaction('another-project'),
            }
        })

        resp = ProjectEmailOAuthQueryView.as_view()(request, project_uuid=real_project.uuid)

        assert resp.status_code == 404


class TestProjectConnectionReplyEmailView:

    def test_reply_email_persists_refreshed_oauth_tokens(self, factory, project_creator, real_project, connection_factory):
        project = real_project
        config = {
            'server_provider': 'Microsoft',
            'sender_name': 'Sender',
            'sender_email': 'sender@example.com',
            'username': 'sender@example.com',
            'account_type': 'personal',
        }
        connection = connection_factory(connection_type='email', config=config)
        request = factory.post(
            f"/api/v1/project/{project.uuid}/connections/{connection.id}/reply-email/",
            data={'content': 'reply', 'email_id': 1},
            format='json',
        )
        request.user = project_creator

        target_email = {
            '_pk': 1,
            'thread_id': 10,
            'email_from': 'customer@example.com',
            'title': 'Hello',
            'message_id': '<msg-1@example.com>',
            'origin_thread_id': 'thread-origin',
        }
        email_seadb_api = Mock()
        email_seadb_api.get_email_by_pk.return_value = target_email
        email_seadb_api.save_reply_email.return_value = 88

        def mutate_config(_send_config, _send_info, _oauth_token, _oauth_config):
            return {
                'success': True,
                'message_id': '<reply@example.com>',
                'oauth_updated': True,
                'oauth_token': {'access_token': 'new-access', 'refresh_token': 'new-refresh', 'expires_at': 999999},
            }

        with patch('seahub.project.connections.SeaDBAPI'), \
                patch('seahub.project.connections.EmailSeaDBAPI', return_value=email_seadb_api), \
                patch('seahub.project.connections.ProjectConnectionOauth.objects.get_by_connection_id', return_value=Mock(
                    access_token='old-access', refresh_token='old-refresh', expires_at=datetime.datetime.now()
                )), \
                patch('seahub.project.connections.EmailOAuthUtils._get_oauth_config', return_value={'client_id': 'cid'}), \
                patch('seahub.project.connections.toggle_send_email', side_effect=mutate_config):
            from seahub.project.connections import ProjectConnectionReplyEmailView
            resp = ProjectConnectionReplyEmailView.as_view()(request, project_uuid=project.uuid, connection_id=connection.id)

        assert resp.status_code == 200
        connection.refresh_from_db()
        saved_config = json.loads(connection.config)
        assert 'access_token' not in saved_config
        assert 'refresh_token' not in saved_config


class TestProjectConnectionDeleteEmailView:

    def test_delete_oauth_email_persists_refreshed_tokens(
            self, factory, project_creator, real_project, connection_factory):
        project = real_project
        config = {
            'server_provider': 'Gmail',
            'account_type': 'personal',
            'sender_email': 'sender@example.com',
        }
        connection = connection_factory(connection_type='email', config=config)
        request = factory.post(
            f'/api/v1/project/{project.uuid}/connections/{connection.id}/delete-email/',
            data={'thread_id': 10}, format='json',
        )
        request.user = project_creator

        email_seadb_api = Mock()
        email_seadb_api.get_emails_by_thread_id.return_value = [{
            '_pk': 1, 'message_id': '<message-1@example.com>', 'is_sender': False,
        }]
        oauth_record = Mock(
            access_token='old-access', refresh_token='old-refresh', expires_at=datetime.datetime.now()
        )
        refreshed_token = {
            'access_token': 'new-access',
            'refresh_token': 'new-refresh',
            'expires_at': 999999,
        }

        with patch('seahub.project.connections.SeaDBAPI'), \
                patch('seahub.project.connections.EmailSeaDBAPI', return_value=email_seadb_api), \
                patch('seahub.project.connections.ProjectConnectionOauth.objects.get_by_connection_id',
                      return_value=oauth_record), \
                patch('seahub.project.connections.EmailOAuthUtils._get_oauth_config',
                      return_value={'client_id': 'cid'}), \
                patch('seahub.project.connections.move_emails_to_trash', return_value={
                    'moved_count': 1, 'oauth_updated': True, 'oauth_token': refreshed_token,
                }) as move_mock, \
                patch('seahub.project.connections.ProjectConnectionOauth.objects.upsert_connection_token') as upsert_mock:
            resp = ProjectConnectionDeleteEmailView.as_view()(
                request, project_uuid=project.uuid, connection_id=connection.id
            )

        assert resp.status_code == 200
        move_mock.assert_called_once_with(
            config, ['<message-1@example.com>'],
            {'access_token': 'old-access', 'refresh_token': 'old-refresh', 'expires_at': oauth_record.expires_at.timestamp()},
            {'client_id': 'cid'},
        )
        upsert_mock.assert_called_once_with(
            project.uuid, connection.id, 'new-access', 999999, 'new-refresh'
        )
        email_seadb_api.mark_emails_deleted.assert_called_once_with(connection.id, [1])

    def test_delete_oauth_email_requires_authorization(
            self, factory, project_creator, real_project, connection_factory):
        project = real_project
        connection = connection_factory(connection_type='email', config={
            'server_provider': 'Microsoft', 'account_type': 'personal', 'sender_email': 'sender@example.com',
        })
        request = factory.post(
            f'/api/v1/project/{project.uuid}/connections/{connection.id}/delete-email/',
            data={'thread_id': 10}, format='json',
        )
        request.user = project_creator

        with patch('seahub.project.connections.ProjectConnectionOauth.objects.get_by_connection_id', return_value=None), \
                patch('seahub.project.connections.move_emails_to_trash') as move_mock:
            resp = ProjectConnectionDeleteEmailView.as_view()(
                request, project_uuid=project.uuid, connection_id=connection.id
            )

        assert resp.status_code == 400
        assert resp.data['error_msg'] == 'Email OAuth authorization is required.'
        move_mock.assert_not_called()


class TestAgentActionConfirmView:

    def test_confirm_email_reply_persists_refreshed_oauth_tokens(self, factory, project_creator, real_project, connection_factory):
        project = real_project
        config = {
            'server_provider': 'Microsoft',
            'sender_name': 'Sender',
            'sender_email': 'sender@example.com',
            'username': 'sender@example.com',
            'account_type': 'personal',
        }
        connection = connection_factory(connection_type='email', config=config)
        request = factory.post(
            f"/api/v1/project/{project.uuid}/agent/runs/1/actions/2/confirm/",
            data={},
            format='json',
        )
        request.user = project_creator

        seadb_api = Mock()
        seadb_api.query_rows.return_value = {
            'results': [{
                'run_id': 1,
                'status': 'pending',
                'tool_name': 'suggest_reply',
                'target_item_type': 'email',
                'target_item_id': f'{connection.id}_10',
                'result': '',
                'suggestion_content': 'reply body',
            }]
        }

        email_thread = {'_pk': 10, 'title': 'Hello'}
        emails = [{
            '_pk': 1,
            'thread_id': 10,
            'email_from': 'customer@example.com',
            'title': 'Hello',
            'message_id': '<msg-1@example.com>',
            'origin_thread_id': 'thread-origin',
            'is_sender': False,
        }]
        email_seadb_api = Mock()
        email_seadb_api.get_thread_by_pk.return_value = email_thread
        email_seadb_api.get_emails_by_thread_id.return_value = emails
        email_seadb_api.save_reply_email.return_value = 77

        def mutate_config(_send_config, _send_info, _oauth_token, _oauth_config):
            return {
                'success': True,
                'message_id': '<reply@example.com>',
                'oauth_updated': True,
                'oauth_token': {'access_token': 'new-access', 'refresh_token': 'new-refresh', 'expires_at': 999999},
            }

        with patch('seahub.project.agent.agent.SeaDBAPI', return_value=seadb_api), \
                patch('seahub.project.agent.action_executor.EmailSeaDBAPI', return_value=email_seadb_api), \
                patch('seahub.project.agent.action_executor.ProjectConnectionOauth.objects.get_by_connection_id', return_value=Mock(
                    access_token='old-access', refresh_token='old-refresh', expires_at=datetime.datetime.now()
                )), \
                patch('seahub.project.agent.action_executor.EmailOAuthUtils._get_oauth_config', return_value={'client_id': 'cid'}), \
                patch('seahub.project.agent.action_executor.toggle_send_email', side_effect=mutate_config):
            resp = AgentActionConfirmView.as_view()(request, project_uuid=project.uuid, run_id='1', action_id='2')

        assert resp.status_code == 200
        connection.refresh_from_db()
        saved_config = json.loads(connection.config)
        assert 'access_token' not in saved_config
        assert 'refresh_token' not in saved_config

    def test_confirm_move_email_to_spam_success(self, factory, project_creator, real_project, connection_factory):
        project = real_project
        config = {
            'server_provider': 'general_email_provider',
            'username': 'sender@example.com',
            'password': 'secret',
            'imap_host': 'imap.example.com',
            'imap_port': 993,
        }
        connection = connection_factory(connection_type='email', config=config)
        request = factory.post(
            f"/api/v1/project/{project.uuid}/agent/runs/1/actions/2/confirm/",
            data={},
            format='json',
        )
        request.user = project_creator

        seadb_api = Mock()
        seadb_api.query_rows.return_value = {
            'results': [{
                'run_id': 1,
                'status': 'pending',
                'tool_name': 'suggest_move_to_spam',
                'target_item_type': 'email',
                'target_item_id': f'{connection.id}_10',
                'result': '',
                'suggestion_content': 'spam detection reason',
            }]
        }

        email_thread = {'_pk': 10, 'title': 'Sale 90% off', 'linked_ticket': None}
        emails = [{
            '_pk': 1,
            'thread_id': 10,
            'email_from': 'promo@example.com',
            'title': 'Sale 90% off',
            'message_id': '<spam-1@example.com>',
            'is_sender': False,
        }]
        email_seadb_api = Mock()
        email_seadb_api.get_thread_by_pk.return_value = email_thread
        email_seadb_api.get_emails_by_thread_id.return_value = emails

        with patch('seahub.project.agent.agent.SeaDBAPI', return_value=seadb_api), \
                patch('seahub.project.agent.action_executor.EmailSeaDBAPI', return_value=email_seadb_api), \
                patch(
                    'seahub.project.agent.action_executor.move_emails_to_junk',
                    return_value={'moved_count': 1, 'target_folder': 'Spam'},
                ) as move_mock:
            resp = AgentActionConfirmView.as_view()(request, project_uuid=project.uuid, run_id='1', action_id='2')

        assert resp.status_code == 200
        assert resp.data['status'] == 'executed'
        assert resp.data['approved_by'] == project_creator.username
        action_updates = [
            update_call for update_call in seadb_api.update_rows.call_args_list
            if update_call.args[1] == SchemaTables.AGENT_ACTIONS.table_name()
        ]
        assert action_updates[-1].args[2][0]['row']['approved_by'] == project_creator.username
        move_mock.assert_called_once_with(config, ['<spam-1@example.com>'], None, None)
        email_seadb_api.mark_thread_deleted.assert_called_once_with(connection.id, 10)

    def test_confirm_move_email_to_spam_fails_when_no_remote_message_matched(self, factory, project_creator, real_project, connection_factory):
        project = real_project
        config = {
            'server_provider': 'general_email_provider',
            'username': 'sender@example.com',
            'password': 'secret',
            'imap_host': 'imap.example.com',
            'imap_port': 993,
        }
        connection = connection_factory(connection_type='email', config=config)
        request = factory.post(
            f"/api/v1/project/{project.uuid}/agent/runs/1/actions/2/confirm/",
            data={},
            format='json',
        )
        request.user = project_creator

        seadb_api = Mock()
        seadb_api.query_rows.return_value = {
            'results': [{
                'run_id': 1,
                'status': 'pending',
                'tool_name': 'suggest_move_to_spam',
                'target_item_type': 'email',
                'target_item_id': f'{connection.id}_10',
                'result': '',
                'suggestion_content': 'spam detection reason',
            }]
        }

        email_thread = {'_pk': 10, 'title': 'Sale 90% off', 'linked_ticket': None}
        emails = [{
            '_pk': 1,
            'thread_id': 10,
            'email_from': 'promo@example.com',
            'title': 'Sale 90% off',
            'message_id': '<spam-1@example.com>',
            'is_sender': False,
        }]
        email_seadb_api = Mock()
        email_seadb_api.get_thread_by_pk.return_value = email_thread
        email_seadb_api.get_emails_by_thread_id.return_value = emails

        with patch('seahub.project.agent.agent.SeaDBAPI', return_value=seadb_api), \
                patch('seahub.project.agent.action_executor.EmailSeaDBAPI', return_value=email_seadb_api), \
                patch(
                    'seahub.project.agent.action_executor.move_emails_to_junk',
                    return_value={'moved_count': 0, 'target_folder': 'Spam'},
                ) as move_mock:
            resp = AgentActionConfirmView.as_view()(request, project_uuid=project.uuid, run_id='1', action_id='2')

        assert resp.status_code == 200
        assert resp.data['status'] == 'failed'
        assert 'no matching remote message was moved' in resp.data['result']
        move_mock.assert_called_once_with(config, ['<spam-1@example.com>'], None, None)
        email_seadb_api.mark_thread_deleted.assert_not_called()

    def test_confirm_move_oauth_email_to_spam_persists_refreshed_tokens(
            self, factory, project_creator, real_project, connection_factory):
        project = real_project
        config = {
            'server_provider': 'Microsoft',
            'account_type': 'personal',
            'sender_email': 'sender@example.com',
        }
        connection = connection_factory(connection_type='email', config=config)
        request = factory.post(
            f"/api/v1/project/{project.uuid}/agent/runs/1/actions/2/confirm/",
            data={}, format='json',
        )
        request.user = project_creator

        seadb_api = Mock()
        seadb_api.query_rows.return_value = {
            'results': [{
                'run_id': 1,
                'status': 'pending',
                'tool_name': 'suggest_move_to_spam',
                'target_item_type': 'email',
                'target_item_id': f'{connection.id}_10',
                'result': '',
                'suggestion_content': 'spam detection reason',
            }]
        }
        email_seadb_api = Mock()
        email_seadb_api.get_thread_by_pk.return_value = {'_pk': 10, 'linked_ticket': None}
        email_seadb_api.get_emails_by_thread_id.return_value = [{
            '_pk': 1,
            'message_id': '<spam-1@example.com>',
            'is_sender': False,
        }]
        oauth_record = Mock(
            access_token='old-access', refresh_token='old-refresh', expires_at=datetime.datetime.now()
        )
        refreshed_token = {
            'access_token': 'new-access',
            'refresh_token': 'new-refresh',
            'expires_at': 999999,
        }

        with patch('seahub.project.agent.agent.SeaDBAPI', return_value=seadb_api), \
                patch('seahub.project.agent.action_executor.EmailSeaDBAPI', return_value=email_seadb_api), \
                patch('seahub.project.agent.action_executor.ProjectConnectionOauth.objects.get_by_connection_id',
                      return_value=oauth_record), \
                patch('seahub.project.agent.action_executor.EmailOAuthUtils._get_oauth_config',
                      return_value={'client_id': 'cid'}), \
                patch('seahub.project.agent.action_executor.move_emails_to_junk', return_value={
                    'moved_count': 1, 'oauth_updated': True, 'oauth_token': refreshed_token,
                }) as move_mock, \
                patch('seahub.project.agent.action_executor.ProjectConnectionOauth.objects.upsert_connection_token') as upsert_mock:
            resp = AgentActionConfirmView.as_view()(request, project_uuid=project.uuid, run_id='1', action_id='2')

        assert resp.status_code == 200
        move_mock.assert_called_once_with(
            config, ['<spam-1@example.com>'],
            {'access_token': 'old-access', 'refresh_token': 'old-refresh', 'expires_at': oauth_record.expires_at.timestamp()},
            {'client_id': 'cid'},
        )
        upsert_mock.assert_called_once_with(
            project.uuid, connection.id, 'new-access', 999999, 'new-refresh'
        )

    def test_confirm_move_oauth_email_to_spam_requires_authorization(
            self, factory, project_creator, real_project, connection_factory):
        project = real_project
        connection = connection_factory(connection_type='email', config={
            'server_provider': 'Gmail', 'account_type': 'personal', 'sender_email': 'sender@example.com',
        })
        request = factory.post(
            f"/api/v1/project/{project.uuid}/agent/runs/1/actions/2/confirm/",
            data={}, format='json',
        )
        request.user = project_creator

        seadb_api = Mock()
        seadb_api.query_rows.return_value = {
            'results': [{
                'run_id': 1, 'status': 'pending', 'tool_name': 'suggest_move_to_spam',
                'target_item_type': 'email', 'target_item_id': f'{connection.id}_10', 'result': '',
            }]
        }
        email_seadb_api = Mock()
        email_seadb_api.get_thread_by_pk.return_value = {'_pk': 10, 'linked_ticket': None}
        email_seadb_api.get_emails_by_thread_id.return_value = [{
            '_pk': 1, 'message_id': '<spam-1@example.com>', 'is_sender': False,
        }]

        with patch('seahub.project.agent.agent.SeaDBAPI', return_value=seadb_api), \
                patch('seahub.project.agent.action_executor.EmailSeaDBAPI', return_value=email_seadb_api), \
                patch('seahub.project.agent.action_executor.ProjectConnectionOauth.objects.get_by_connection_id',
                      return_value=None), \
                patch('seahub.project.agent.action_executor.move_emails_to_junk') as move_mock:
            resp = AgentActionConfirmView.as_view()(request, project_uuid=project.uuid, run_id='1', action_id='2')

        assert resp.status_code == 200
        assert resp.data['status'] == 'failed'
        assert 'OAuth authorization is required' in resp.data['result']
        move_mock.assert_not_called()


class TestProjectConnectionSyncView:

    def test_post_connection_syncing(self, factory, project_creator, real_project, connection_factory):
        project = real_project
        connection = connection_factory(status=json.dumps({'last_sync_status': 'crawling'}))
        request = factory.post(f"/api/v1/project/{project.uuid}/connections/{connection.id}/sync/", data={})
        request.user = project_creator

        resp = ProjectConnectionSyncView.as_view()(request, project_uuid=project.uuid, connection_id=str(connection.id))

        assert resp.status_code == 429

    def test_post_manual_sync_failed_returns_error(self, factory, project_creator, real_project, connection_factory):
        project = real_project
        connection = connection_factory(status=json.dumps({'last_sync_status': 'pending'}))
        request = factory.post(f"/api/v1/project/{project.uuid}/connections/{connection.id}/sync/", data={})
        request.user = project_creator

        with patch('seahub.project.connections.manual_sync_connection', return_value=({'success': False, 'error_msg': 'bad'}, 400)):
            resp = ProjectConnectionSyncView.as_view()(request, project_uuid=project.uuid, connection_id=str(connection.id))

        assert resp.status_code == 400

    def test_post_success(self, factory, project_creator, real_project, connection_factory):
        project = real_project
        connection = connection_factory(status=json.dumps({'last_sync_status': 'pending'}))
        request = factory.post(f"/api/v1/project/{project.uuid}/connections/{connection.id}/sync/", data={})
        request.user = project_creator

        with patch('seahub.project.connections.manual_sync_connection', return_value=({'success': True}, 200)):
            resp = ProjectConnectionSyncView.as_view()(request, project_uuid=project.uuid, connection_id=str(connection.id))

        assert resp.status_code == 200
        assert resp.data['success'] is True


class TestProjectConnectionDetailsView:

    def test_get_missing_view_id(self, factory, project_creator, real_project, site_connection):
        project = real_project
        request = factory.get(f"/api/v1/project/{project.uuid}/connections/{site_connection.id}/details/")
        request.user = project_creator

        resp = ProjectConnectionDetailsView.as_view()(request, project_uuid=str(project.uuid), connection_id=site_connection.id)

        assert resp.status_code == 400

    def test_get_view_not_found(self, factory, project_creator, real_project, site_connection, mock_seadb_metadata):
        project = real_project
        request = factory.get(f"/api/v1/project/{project.uuid}/connections/{site_connection.id}/details/", {'view_id': 'v1'})
        request.user = project_creator

        resp = ProjectConnectionDetailsView.as_view()(request, project_uuid=str(project.uuid), connection_id=str(site_connection.id))

        assert resp.status_code == 404

    def test_get_success(self, factory, project_creator, real_project, site_connection, mock_seadb_metadata):
        project = real_project
        request = factory.get(
            f"/api/v1/project/{project.uuid}/connections/{site_connection.id}/details/",
            {'view_id': '0000', 'start': 'a', 'limit': 'b'}
        )
        request.user = project_creator

        with patch('seahub.project.connections.SeaDBAPI', return_value=Mock()), \
                patch('seahub.project.connection_reads.list_connection_view_records', return_value=([{'_pk': 1}], ['c'])) as list_mock:
            resp = ProjectConnectionDetailsView.as_view()(request, project_uuid=str(project.uuid), connection_id=str(site_connection.id))

        assert resp.status_code == 200
        assert 'records' in resp.data
        assert resp.data['records'][0]['_pk'] == 1
        list_mock.assert_called_once()


class TestProjectConnectionReadsByToken:
    @pytest.fixture
    def token_header(self, real_project, project_creator):
        token = ProjectAPIToken.objects.add(real_project, 'connection-reader', project_creator.username, 'r')
        return {'HTTP_AUTHORIZATION': f'Token {token.token}'}

    @pytest.mark.parametrize('by_id', [True, False])
    def test_view_details(self, factory, real_project, site_connection, token_header, by_id):
        lookup = {'connection_id': site_connection.id} if by_id else {'name': site_connection.name, 'type': site_connection.type}
        request = factory.get('/api/v1/project/connection-details/', {
            **lookup, 'view_id': 'view-id', 'start': 3, 'limit': 4,
        }, **token_header)
        view = Mock()
        with patch('seahub.project.token_apis.SeaDBAPI') as seadb, \
                patch('seahub.project.connection_reads.ConnectionsViews.objects.get_view', return_value=view), \
                patch('seahub.project.connection_reads.list_connection_view_records', return_value=([{'_pk': 1}], ['column'])) as read:
            response = ProjectConnectionDetailByTokenView.as_view()(request)
        assert response.status_code == 200
        assert response.data == {'records': [{'_pk': 1}]}
        read.assert_called_once_with(seadb.return_value, str(real_project.uuid), site_connection, view, 3, 4)

    @pytest.mark.parametrize('source, reader, key', [
        ('github_issue', 'list_github_issue_record_details', '_pk'),
        ('notion', 'list_notion_record_details', 'record_id'),
        ('confluence', 'list_confluence_record_details', 'record_id'),
    ])
    def test_row_details_use_shared_reader(self, factory, real_project, connection_factory, token_header, source, reader, key):
        connection = connection_factory(connection_type=source)
        lookup = {'name': connection.name, 'type': connection.type} if key == '_pk' else {'connection_id': connection.id}
        request = factory.get('/api/v1/project/connection-row-details/', {**lookup, key: 12}, **token_header)
        record = {'_pk': 12}
        with patch('seahub.project.token_apis.SeaDBAPI') as seadb, \
                patch(f'seahub.project.connection_reads.{reader}', return_value=(record, ['column'], 'ticket')) as read:
            response = ProjectConnectionRowDetailByTokenView.as_view()(request)
        assert response.status_code == 200
        assert response.data == {'row_details': record}
        read.assert_called_once_with(seadb.return_value, str(real_project.uuid), connection.id, 12)

    def test_site_reads_url_and_content_once(self, factory, site_connection, token_header):
        request = factory.get('/api/v1/project/connection-row-details/', {
            'connection_id': site_connection.id, 'record_id': 12,
        }, **token_header)
        record = {'_pk': 12, 'url': 'https://example.com/page', 'content': 'page content'}
        with patch('seahub.project.token_apis.SeaDBAPI') as seadb:
            query = seadb.return_value.query_rows
            query.return_value = {'results': [record], 'metadata': []}
            response = ProjectConnectionRowDetailByTokenView.as_view()(request)
        assert response.status_code == 200
        assert response.data == {'row_details': record}
        query.assert_called_once()
        assert '`url`, `content`' in query.call_args.args[1]
        assert 'WHERE _pk = 12' in query.call_args.args[1]

    @pytest.mark.parametrize('params', [
        {}, {'url': 'https://example.com'}, {'record_id': 0}, {'_pk': 'invalid'}, {'record_id': 1, '_pk': 1},
    ])
    def test_row_details_require_one_positive_id(self, factory, site_connection, token_header, params):
        request = factory.get('/api/v1/project/connection-row-details/', {
            'connection_id': site_connection.id, **params,
        }, **token_header)
        with patch('seahub.project.token_apis.SeaDBAPI') as seadb:
            response = ProjectConnectionRowDetailByTokenView.as_view()(request)
        assert response.status_code == 400
        seadb.assert_not_called()

    @pytest.mark.parametrize('view_class, path', [
        (ProjectConnectionDetailByTokenView, '/api/v1/project/connection-details/'),
        (ProjectConnectionRowDetailByTokenView, '/api/v1/project/connection-row-details/'),
    ])
    @pytest.mark.parametrize('case, expected', [('other-project', 404), ('inactive', 404), ('deleted', 404), ('mixed', 400)])
    def test_connection_lookup_scope(self, factory, site_connection, token_header, view_class, path, case, expected):
        params = {'connection_id': site_connection.id, 'record_id': 12, 'view_id': 'view-id'}
        if case == 'mixed':
            params.update(name=site_connection.name, type=site_connection.type)
        else:
            field, value = {'other-project': ('project_uuid', uuid4()), 'inactive': ('is_active', False),
                            'deleted': ('deleted', True)}[case]
            setattr(site_connection, field, value)
            site_connection.save(update_fields=[field])
        request = factory.get(path, params, **token_header)
        with patch('seahub.project.token_apis.SeaDBAPI') as seadb:
            response = view_class.as_view()(request)
        assert response.status_code == expected
        seadb.assert_not_called()


class TestProjectConnectionMetaView:

    def test_get_permission_denied(self, factory, no_org_user, real_project, site_connection):
        project = real_project
        request = factory.get(f"/api/v1/project/{project.uuid}/connections/{site_connection.id}/meta/")
        request.user = no_org_user

        resp = ProjectConnectionMetaView.as_view()(
            request, project_uuid=str(project.uuid), connection_id=str(site_connection.id)
        )

        assert resp.status_code == 403

    def test_get_invalid_connection_type(self, factory, project_creator, real_project, site_connection):
        project = real_project
        request = factory.get(f"/api/v1/project/{project.uuid}/connections/{site_connection.id}/meta/")
        request.user = project_creator

        resp = ProjectConnectionMetaView.as_view()(
            request, project_uuid=str(project.uuid), connection_id=str(site_connection.id)
        )

        assert resp.status_code == 400

    def test_get_success(self, factory, project_creator, real_project, connection_factory):
        project = real_project
        connection = connection_factory(connection_type='general_task')
        request = factory.get(f"/api/v1/project/{project.uuid}/connections/{connection.id}/meta/")
        request.user = project_creator

        with patch('seahub.project.connections.SeaDBAPI', return_value=Mock()), \
                patch('seahub.project.connections.get_connection_columns', return_value=[{'key': 'status'}]), \
                patch('seahub.project.connections.get_connection_related_users', return_value=[
                    {'user_id': 'dev@example.com', 'email': 'dev@example.com', 'name': 'Dev User', 'avatar_url': '/avatar.png'}
                ]):
            resp = ProjectConnectionMetaView.as_view()(
                request, project_uuid=str(project.uuid), connection_id=str(connection.id)
            )

        assert resp.status_code == 200
        assert resp.data['related_users'][0]['email'] == 'dev@example.com'
        assert resp.data['columns'][0]['key'] == 'status'

    def test_get_linear_metadata_uses_related_users(self, factory, project_creator, real_project, connection_factory):
        connection = connection_factory(connection_type=ConnectionType.LINEAR.value, config={'team_id': 'team-1'})
        request = factory.get(f"/api/v1/project/{real_project.uuid}/connections/{connection.id}/meta/")
        request.user = project_creator
        related_users = [{
            'user_id': 'user-1', 'email': 'user-1', 'name': 'Linear User', 'avatar_url': '/avatar.png',
        }]

        with patch('seahub.project.connections.SeaDBAPI', return_value=Mock()), \
                patch('seahub.project.connections.get_connection_columns', return_value=[{'key': 'state'}]), \
                patch('seahub.project.connections.get_connection_related_users', return_value=related_users) as related_users_mock, \
                patch('seahub.project.connections.LinearAPI') as linear_api_cls:
            resp = ProjectConnectionMetaView.as_view()(
                request, project_uuid=str(real_project.uuid), connection_id=str(connection.id)
            )

        assert resp.status_code == 200
        assert resp.data['related_users'] == related_users
        related_users_mock.assert_called_once_with(
            str(real_project.uuid), str(connection.id), ConnectionType.LINEAR.value
        )
        linear_api_cls.assert_not_called()


class TestProjectConnectionLogView:

    def test_get_format_log(self, factory, project_creator, real_project, connection_factory):
        project = real_project
        connection = connection_factory(last_sync_log='\nline1\nline2')
        request = factory.get(f"/api/v1/project/{project.uuid}/connections/{connection.id}/logs/")
        request.user = project_creator

        resp = ProjectConnectionLogView.as_view()(request, project_uuid=project.uuid, connection_id=str(connection.id))

        assert resp.status_code == 200
        assert resp.data['last_sync_log'] == 'line1<br>line2'


class TestProjectConnectionsStatusView:

    def test_get_missing_connection_ids(self, factory, project_creator, real_project):
        project = real_project
        request = factory.get(f"/api/v1/project/{project.uuid}/connections/query-status/")
        request.user = project_creator

        resp = ProjectConnectionsStatusView.as_view()(request, project_uuid=project.uuid)

        assert resp.status_code == 400

    def test_get_success(self, factory, project_creator, real_project, connection_factory):
        project = real_project
        c1 = connection_factory(status='{}')
        c2 = connection_factory(status='{}')
        request = factory.get(
            f"/api/v1/project/{project.uuid}/connections/query-status/",
            {'connection_ids': f'{c1.id},{c2.id}'}
        )
        request.user = project_creator

        resp = ProjectConnectionsStatusView.as_view()(request, project_uuid=project.uuid)

        assert resp.status_code == 200
        assert str(c1.id) in [str(k) for k in resp.data.keys()]


class TestProjectConfluenceOauthStatusView:

    def test_get_returns_false_when_not_connected(self, factory, project_creator, real_project):
        project = real_project
        request = factory.get(f"/api/v1/project/{project.uuid}/confluence-oauth/")
        request.user = project_creator

        resp = ProjectConfluenceOauthStatusView.as_view()(request, project_uuid=project.uuid)

        assert resp.status_code == 200
        assert resp.data == {'connected': False}

    def test_get_returns_true_when_connected(self, factory, project_creator, real_project):
        project = real_project
        ProjectConnectionOauth.objects.create(
            project_uuid=project.uuid,
            type=ConnectionType.CONFLUENCE.value,
            access_token='access-token',
            refresh_token='refresh-token',
            expires_at=datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=1),
        )
        request = factory.get(f"/api/v1/project/{project.uuid}/confluence-oauth/")
        request.user = project_creator

        resp = ProjectConfluenceOauthStatusView.as_view()(request, project_uuid=project.uuid)

        assert resp.status_code == 200
        assert resp.data == {'connected': True}


class TestConnectionViewRecordParticipants:

    @staticmethod
    def _list_records(seadb_api, limit=1000):
        from seahub.seadb_models.utils import list_connection_view_records

        connection = SimpleNamespace(type=ConnectionType.EMAIL.value, id=23)
        columns = [{'name': '_pk'}, {'name': 'title'}]
        with patch('seahub.seadb_models.utils.get_connection_columns', return_value=columns), \
                patch('seahub.seadb_models.utils.view_data_2_sql', return_value='thread query'):
            records, _ = list_connection_view_records(
                seadb_api, 'project-uuid', connection, {}, start=0, limit=limit
            )
        return records

    def test_list_email_records_deduplicates_sender_domain_case_insensitively(self):
        seadb_api = Mock()
        seadb_api.query_rows.side_effect = [
            {'results': [{'_pk': 17, 'title': 'Thread'}]},
            {'results': [
                {'thread_id': 17, 'email_from': 'sales@EXAMPLE.com'},
                {'thread_id': 17, 'email_from': 'sales@example.com'},
            ]},
        ]
        records = self._list_records(seadb_api)

        assert len(records) == 1
        assert records[0]['participants'] == ['sales@EXAMPLE.com']

    def test_email_participants_reads_past_seadb_select_cap(self):
        threads = [{'_pk': thread_id} for thread_id in range(1, 12)]
        emails = [
            {
                '_pk': (thread_id - 1) * 1000 + index + 1,
                'thread_id': thread_id,
                'email_from': f'sender-{thread_id}@example.com',
                'modified_time': '2026-01-01 09:00:00',
            }
            for thread_id in range(1, 11)
            for index in range(1000)
        ]
        emails.append({
            '_pk': 10001,
            'thread_id': 11,
            'email_from': 'Late Sender <late@example.com>',
            'modified_time': '2026-01-01 10:00:00',
        })
        requested_pages = []

        def query_rows(project_uuid, sql, convert_keys):
            if sql == 'thread query':
                return {'results': threads}
            assert convert_keys is True
            assert 'ORDER BY `modified_time`, `_pk`' in sql
            offset, limit = (int(value) for value in sql.rsplit('LIMIT ', 1)[1].split(','))
            requested_pages.append((offset, limit))
            # Simulate SeaDB's cap even if the caller requests a larger LIMIT.
            return {'results': emails[offset:offset + min(limit, 10000)]}

        seadb_api = Mock()
        seadb_api.query_rows.side_effect = query_rows
        records = self._list_records(seadb_api)

        assert [record['participants'] for record in records] == [
            [f'sender-{thread_id}@example.com'] for thread_id in range(1, 11)
        ] + [['Late Sender <late@example.com>']]
        assert requested_pages == [(0, 10000), (10000, 10000)]

    def test_email_participants_batches_thread_ids(self):
        threads = [{'_pk': thread_id} for thread_id in range(1, 1002)]
        requested_batches = []

        def query_rows(project_uuid, sql, convert_keys):
            if sql == 'thread query':
                return {'results': threads}
            thread_ids_sql = sql.split(' IN (', 1)[1].split(')', 1)[0]
            batch_thread_ids = [int(value) for value in thread_ids_sql.split(',')]
            requested_batches.append(batch_thread_ids)
            if 1001 in batch_thread_ids:
                return {'results': [{'thread_id': 1001, 'email_from': 'last@example.com'}]}
            return {'results': []}

        seadb_api = Mock()
        seadb_api.query_rows.side_effect = query_rows
        records = self._list_records(seadb_api, limit=1001)

        assert requested_batches == [list(range(1, 1001)), [1001]]
        assert all(record['participants'] == [] for record in records[:-1])
        assert records[-1]['participants'] == ['last@example.com']

    def test_email_participants_discards_partial_batch_on_later_page_failure(self):
        seadb_api = Mock()
        seadb_api.query_rows.side_effect = [
            {'results': [
                {'_pk': 1, 'participants': ['stale@example.com']},
                {'_pk': 2},
            ]},
            {'results': [
                {'thread_id': 1, 'email_from': 'first@example.com'},
                {'thread_id': 1, 'email_from': 'second@example.com'},
            ]},
            RuntimeError('second page failed'),
            {'results': [{'thread_id': 2, 'email_from': 'complete@example.com'}]},
        ]

        with patch('seahub.seadb_models.email_participants.EMAIL_PARTICIPANT_THREAD_BATCH_SIZE', 1), \
                patch('seahub.seadb_models.email_participants.EMAIL_PARTICIPANTS_PAGE_SIZE', 2):
            records = self._list_records(seadb_api)

        assert records[0]['participants'] is None
        assert records[1]['participants'] == ['complete@example.com']
        assert seadb_api.query_rows.call_count == 4


class TestProjectConnectionRecordView:

    def test_get_discourse_record_returns_stored_markdown_as_content(
            self, factory, project_creator, real_project, connection_factory):
        project = real_project
        connection = connection_factory(connection_type='discourse_forum')
        replies = [
            {'post_number': 1, 'content': '**Opening post**'},
            {'post_number': 2, 'content': '![Screenshot](https://forum.example.test/uploads/image.png)'},
        ]
        seadb_api = Mock()
        seadb_api.query_rows.side_effect = [
            {'results': [{'topic_id': 42}], 'metadata': []},
            {'results': replies},
        ]
        request = factory.get(f'/api/v1/project/{project.uuid}/connections/{connection.id}/records/1/')
        request.user = project_creator

        with patch('seahub.project.connections.SeaDBAPI', return_value=seadb_api):
            response = ProjectConnectionRecordView.as_view()(
                request, project_uuid=project.uuid, connection_id=str(connection.id), record_id='1')

        assert response.status_code == 200
        assert response.data['record']['replies'] == replies
        assert seadb_api.query_rows.call_count == 2

    def test_email_address_display_decodes_names_and_quotes_special_characters(self):
        addresses = ', '.join([
            '=?utf-8?b?0JjQstCw0L0g0KLQtdGB0YLQvtCy?= <sender@example.invalid>',
            '"Recipient [Sales]" <recipient@example.invalid>',
            '"Comma, Recipient" <copy@example.invalid>',
            '"Sales; Europe" <sales@example.invalid>',
        ])

        assert extract_email_addresses_to_display(addresses) == [
            'Иван Тестов <sender@example.invalid>',
            '"Recipient [Sales]" <recipient@example.invalid>',
            '"Comma, Recipient" <copy@example.invalid>',
            '"Sales; Europe" <sales@example.invalid>',
        ]

    def test_get_email_record_returns_display_addresses_from_details_helper(
            self, factory, project_creator, real_project, connection_factory):
        project = real_project
        connection = connection_factory(connection_type='email')
        record = {'emails': [{
            'email_from': 'Иван Тестов <sender@example.invalid>',
            'email_to': '"Recipient [Sales]" <recipient@example.invalid>',
            'cc': '"Comma, Recipient" <copy@example.invalid>',
        }]}
        request = factory.get(
            f"/api/v1/project/{project.uuid}/connections/{connection.id}/records/1/")
        request.user = project_creator

        with patch('seahub.project.connections.SeaDBAPI', return_value=Mock()), \
                patch('seahub.project.connection_reads.list_email_record_details',
                      return_value=(record, [], 'Linked ticket')):
            response = ProjectConnectionRecordView.as_view()(
                request, project_uuid=project.uuid, connection_id=str(connection.id), record_id='1')

        assert response.status_code == 200
        assert response.data['linked_ticket_title'] == 'Linked ticket'
        assert response.data['record']['emails'][0] == {
            'email_from': 'Иван Тестов <sender@example.invalid>',
            'email_to': '"Recipient [Sales]" <recipient@example.invalid>',
            'cc': '"Comma, Recipient" <copy@example.invalid>',
        }

    def test_get_email_record_returns_sender_email(self, factory, project_creator, real_project, connection_factory):
        project = real_project
        connection = connection_factory(
            connection_type='email',
            config={'sender_email': 'sender@example.invalid', 'username': 'login@example.invalid'},
        )
        request = factory.get(
            f"/api/v1/project/{project.uuid}/connections/{connection.id}/records/1/")
        request.user = project_creator

        with patch('seahub.project.connections.SeaDBAPI', return_value=Mock()), \
                patch('seahub.project.connection_reads.list_email_record_details',
                      return_value=({'emails': []}, [], '')):
            response = ProjectConnectionRecordView.as_view()(
                request, project_uuid=project.uuid, connection_id=str(connection.id), record_id='1')

        assert response.status_code == 200
        assert response.data['sender_email'] == 'sender@example.invalid'

    def test_list_email_record_details_decodes_addresses_without_mutating_query_results(self):
        from seahub.seadb_models.utils import list_email_record_details

        original_email_row = {
            'email_from': '=?utf-8?b?0JjQstCw0L0g0KLQtdGB0YLQvtCy?= <sender@example.invalid>',
            'email_to': '"Recipient [Sales]" <recipient@example.invalid>',
            'cc': '"Comma, Recipient" <copy@example.invalid>',
        }
        seadb_api = Mock()
        seadb_api.query_rows.return_value = {'results': [original_email_row]}

        with patch('seahub.seadb_models.utils.get_email_record_by_pk',
                   return_value=({'title': 'Thread'}, [], '')):
            record, _, _ = list_email_record_details(seadb_api, 'project-uuid', 1, 2)

        assert record['emails'][0] == {
            'email_from': 'Иван Тестов <sender@example.invalid>',
            'email_to': '"Recipient [Sales]" <recipient@example.invalid>',
            'cc': '"Comma, Recipient" <copy@example.invalid>',
        }
        assert original_email_row['email_from'] == (
            '=?utf-8?b?0JjQstCw0L0g0KLQtdGB0YLQvtCy?= <sender@example.invalid>'
        )

    def test_get_type_invalid(self, factory, project_creator, real_project, connection_factory, site_connection):
        project = real_project
        request = factory.get(f"/api/v1/project/{project.uuid}/connections/{site_connection.id}/records/1/")
        request.user = project_creator

        connection = connection_factory(connection_type='site')
        connection.type = 'unknown'
        connection.name = 'c1'
        connection.save(update_fields=['type', 'name'])

        resp = ProjectConnectionRecordView.as_view()(request, project_uuid=project.uuid, connection_id=str(connection.id), record_id='1')

        assert resp.status_code == 400

    def test_get_site_success_no_file(self, factory, project_creator, real_project, site_connection):
        project = real_project
        request = factory.get(f"/api/v1/project/{project.uuid}/connections/{site_connection.id}/records/1/")
        request.user = project_creator

        seadb = Mock()

        with patch('seahub.project.connections.SeaDBAPI', return_value=seadb), \
                patch('seahub.project.connection_reads.list_site_record_details', return_value=({}, [], '')):
            resp = ProjectConnectionRecordView.as_view()(request, project_uuid=project.uuid, connection_id=str(site_connection.id), record_id='1')

        assert resp.status_code == 200


    def test_put_invalid_body(self, factory, project_creator, real_project, site_connection):
        project = real_project
        request = factory.put(f"/api/v1/project/{project.uuid}/connections/{site_connection.id}/records/1/", data=None, format='json')
        request.user = project_creator

        resp = ProjectConnectionRecordView.as_view()(request, project_uuid=project.uuid, connection_id=site_connection.id, record_id='1')

        assert resp.status_code == 400

    def test_put_type_not_supported(self, factory, project_creator, real_project, connection_factory):
        project = real_project
        connection = connection_factory(connection_type='site')
        connection.type = 'unknown'
        connection.save(update_fields=['type'])
        request = factory.put(
            f"/api/v1/project/{project.uuid}/connections/{connection.id}/records/1/",
            data={'outdated': True},
            format='json'
        )
        request.user = project_creator

        resp = ProjectConnectionRecordView.as_view()(request, project_uuid=project.uuid, connection_id=str(connection.id), record_id='1')

        assert resp.status_code == 400

    def test_put_success_no_fields(self, factory, project_creator, real_project, site_connection):
        project = real_project
        request = factory.put(
            f"/api/v1/project/{project.uuid}/connections/{site_connection.id}/records/1/",
            data={'foo': 1},
            format='json'
        )
        request.user = project_creator

        resp = ProjectConnectionRecordView.as_view()(request, project_uuid=project.uuid, connection_id=str(site_connection.id), record_id='1')

        assert resp.status_code == 200
        assert resp.data['success'] is True


class TestProjectConnectionRecordsView:

    def test_post_create_jira_issue(self, factory, project_creator, real_project, connection_factory):
        connection = connection_factory(
            connection_type=ConnectionType.JIRA_ISSUE.value,
            config={'site_id': 'site-1', 'project_key': 'SEA'},
        )
        request = factory.post(
            f'/api/v1/project/{real_project.uuid}/connections/{connection.id}/records/',
            data={'title': 'From ticket', 'description': 'Body', 'issue_type_id': '10001'},
            format='json',
        )
        request.user = project_creator
        oauth = SimpleNamespace(
            access_token='access', refresh_token='refresh', expires_at=None,
            save_refreshed_token=Mock(),
        )
        created_issue = {
            'id': '101', 'key': 'SEA-1',
            'fields': {
                'summary': 'From ticket', 'description': {'content': [{'content': [{'text': 'Body'}]}]},
                'status': {'name': 'To Do'}, 'priority': {'name': 'Medium'},
                'issuetype': {'name': 'Task'}, 'created': '2026-01-01T00:00:00Z',
                'updated': '2026-01-01T00:00:00Z',
            },
        }
        jira_api = Mock(access_token='access', refresh_token='refresh', expires_at=None)
        jira_api.create_issue.return_value = created_issue
        seadb = Mock()
        seadb.insert_rows.return_value = {'pks': [9]}

        with patch('seahub.project.connections.ProjectConnectionOauth.objects.get_by_project_uuid', return_value=oauth), \
                patch('seahub.project.connections.JiraAPI', return_value=jira_api), \
                patch('seahub.project.connections.SeaDBAPI', return_value=seadb):
            resp = ProjectConnectionRecordsView.as_view()(
                request, project_uuid=real_project.uuid, connection_id=str(connection.id)
            )

        assert resp.status_code == 201
        assert resp.data['row']['_pk'] == 9
        assert resp.data['row']['issue_key'] == 'SEA-1'
        assert seadb.insert_rows.call_args.args[1] == f'jira_issue_{connection.id}'
        jira_api.create_issue.assert_called_once_with(
            'site-1', 'SEA', 'From ticket', 'Body', '10001',
            priority_id=None, assignee_id=None, due_date=None,
        )

    def test_post_create_linear_issue(self, factory, project_creator, real_project, connection_factory):
        connection = connection_factory(
            connection_type=ConnectionType.LINEAR.value,
            config={'team_id': 'team-1'},
        )
        request = factory.post(
            f'/api/v1/project/{real_project.uuid}/connections/{connection.id}/records/',
            data={'title': 'From ticket', 'description': 'Body', 'priority': 2, 'label_ids': ['label-1']},
            format='json',
        )
        request.user = project_creator
        oauth = SimpleNamespace(
            access_token='access', refresh_token='refresh', expires_at=None,
            save_refreshed_token=Mock(),
        )
        created_issue = {
            'id': 'issue-1', 'identifier': 'SEA-1', 'title': 'From ticket', 'description': 'Body',
            'state': {'name': 'Todo'}, 'creator': {'name': 'User'}, 'labels': {'nodes': []},
            'priority': 2, 'createdAt': '2026-01-01T00:00:00Z', 'updatedAt': '2026-01-01T00:00:00Z',
        }
        linear_api = Mock(access_token='access', refresh_token='refresh')
        linear_api.create_issue.return_value = created_issue
        seadb = Mock()
        seadb.insert_rows.return_value = {'pks': [10]}

        with patch('seahub.project.connections.ProjectConnectionOauth.objects.get_by_project_uuid', return_value=oauth), \
                patch('seahub.project.connections.LinearAPI', return_value=linear_api), \
                patch('seahub.project.connections.SeaDBAPI', return_value=seadb):
            resp = ProjectConnectionRecordsView.as_view()(
                request, project_uuid=real_project.uuid, connection_id=str(connection.id)
            )

        assert resp.status_code == 201
        assert resp.data['row']['_pk'] == 10
        assert resp.data['row']['identifier'] == 'SEA-1'
        assert seadb.insert_rows.call_args.args[1] == f'linear_issue_{connection.id}'
        linear_api.create_issue.assert_called_once_with(
            'team-1', 'From ticket', 'Body', state_id=None, priority=2,
            assignee_id=None, label_ids=['label-1'], due_date=None,
        )

    def test_post_external_task_requires_oauth(self, factory, project_creator, real_project, connection_factory):
        connection = connection_factory(
            connection_type=ConnectionType.JIRA_ISSUE.value,
            config={'site_id': 'site-1', 'project_key': 'SEA'},
        )
        request = factory.post(
            f'/api/v1/project/{real_project.uuid}/connections/{connection.id}/records/',
            data={'title': 'From ticket', 'description': 'Body', 'issue_type_id': '10001'},
            format='json',
        )
        request.user = project_creator

        with patch('seahub.project.connections.ProjectConnectionOauth.objects.get_by_project_uuid', return_value=None):
            resp = ProjectConnectionRecordsView.as_view()(
                request, project_uuid=real_project.uuid, connection_id=str(connection.id)
            )

        assert resp.status_code == 400

    def test_put_records_data_invalid(self, factory, project_creator, real_project, site_connection):
        project = real_project
        request = factory.put(f"/api/v1/project/{project.uuid}/connections/{site_connection.id}/records/", data={}, format='json')
        request.user = project_creator

        resp = ProjectConnectionRecordsView.as_view()(request, project_uuid=project.uuid, connection_id=site_connection.id)

        assert resp.status_code == 400

    def test_put_success_skip_invalid_rows(self, factory, project_creator, real_project, site_connection):
        project = real_project
        request = factory.put(
            f"/api/v1/project/{project.uuid}/connections/{site_connection.id}/records/",
            data={'records_data': [{'row_id': None, 'row': {}}, {'row_id': '1', 'row': {}}]},
            format='json'
        )
        request.user = project_creator

        resp = ProjectConnectionRecordsView.as_view()(request, project_uuid=project.uuid, connection_id=str(site_connection.id))

        assert resp.status_code == 200
        assert resp.data['success'] is True


class TestConnectionFileView:

    def test_get_file_not_found(self, factory, project_creator, real_project, site_connection):
        project = real_project
        request = factory.get(f"/api/v1/project/{project.uuid}/connections/{site_connection.id}/file/f.txt")
        request.user = project_creator

        with patch('seahub.project.connections.get_connection_file_metadata', side_effect=FileNotFound()):
            resp = ConnectionFileView.as_view()(request, project_uuid=str(project.uuid), connection_id=site_connection.id, file_path='f.txt')

        assert resp.status_code == 404

    def test_get_download_flag_sets_attachment_disposition(self, factory, project_creator, real_project, site_connection):
        project = real_project
        file_path = 'email/12/report.pdf'
        request = factory.get(
            f"/api/v1/project/{project.uuid}/connections/{site_connection.id}/file/{file_path}?download=1"
        )
        request.user = project_creator

        with patch('seahub.project.connections.get_connection_file_metadata', return_value={}), \
                patch('seahub.project.connections.get_connection_file', return_value=BytesIO(b'pdf')), \
                patch('seahub.project.connections.check_project_permission', return_value=True):
            response = ConnectionFileView.as_view()(
                request,
                project_uuid=str(project.uuid),
                connection_id=site_connection.id,
                file_path=file_path,
            )

        assert response.status_code == 200
        assert response['Content-Disposition'] == 'attachment; filename="report.pdf"'
        assert response['Content-Type'] == 'application/octet-stream'
        assert response['X-Content-Type-Options'] == 'nosniff'

    def test_get_html_without_download_flag_forces_download(self, factory, project_creator, real_project, site_connection):
        project = real_project
        file_path = 'email/12/message.html'
        request = factory.get(
            f"/api/v1/project/{project.uuid}/connections/{site_connection.id}/file/{file_path}"
        )
        request.user = project_creator

        with patch('seahub.project.connections.get_connection_file_metadata', return_value={}), \
                patch('seahub.project.connections.get_connection_file', return_value=BytesIO(b'<script>attack()</script>')), \
                patch('seahub.project.connections.check_project_permission', return_value=True):
            response = ConnectionFileView.as_view()(
                request,
                project_uuid=str(project.uuid),
                connection_id=site_connection.id,
                file_path=file_path,
            )

        assert response.status_code == 200
        assert response['Content-Disposition'] == 'attachment; filename="message.html"'
        assert response['Content-Type'] == 'application/octet-stream'
        assert response['X-Content-Type-Options'] == 'nosniff'

    def test_get_raster_image_without_download_flag_keeps_inline_preview(self, factory, project_creator, real_project, site_connection):
        project = real_project
        file_path = 'email/12/image.png'
        request = factory.get(
            f"/api/v1/project/{project.uuid}/connections/{site_connection.id}/file/{file_path}"
        )
        request.user = project_creator

        with patch('seahub.project.connections.get_connection_file_metadata', return_value={}), \
                patch('seahub.project.connections.get_connection_file', return_value=BytesIO(b'png')), \
                patch('seahub.project.connections.check_project_permission', return_value=True):
            response = ConnectionFileView.as_view()(
                request,
                project_uuid=str(project.uuid),
                connection_id=site_connection.id,
                file_path=file_path,
            )

        assert response.status_code == 200
        assert response['Content-Type'] == 'image/png'
        assert 'Content-Disposition' not in response
        assert response['X-Content-Type-Options'] == 'nosniff'


class TestGithubWebhookView:
    def _signature(self, secret, body):
        return 'sha256=' + hmac.new(secret.encode(), msg=body, digestmod=hashlib.sha256).hexdigest()

    def test_post_signature_verification_failed(self, factory, connection_factory):
        request = factory.post(
            f'/webhook/github/',
            data={},
            format='json',
            HTTP_X_HUB_SIGNATURE_256='sha256=bad',
            HTTP_X_GITHUB_EVENT='issues',
        )
        resp = GithubWebhookView.as_view()(request)
        assert resp.status_code == 403

    def test_post_ignore_event(self, factory, connection_factory):
        payload = {'installation': {'id': 12345}, 'repository': {'html_url': 'https://github.com/xxx/xxx'}}
        request = factory.post(
            f'/webhook/github/',
            data=payload,
            format='json',
            HTTP_X_GITHUB_EVENT='ping',
            HTTP_X_HUB_SIGNATURE_256='sha256=ok',
        )
        request.META['HTTP_X_HUB_SIGNATURE_256'] = self._signature(GITHUB_WEBHOOK_SECRET, request.body)
        resp = GithubWebhookView.as_view()(request)
        assert resp.status_code == 200

    def test_post_success_calls_update(self, factory, connection_factory):
        payload = {'action': 'opened', 'issue': {'id': 1}, 'installation': {'id': 12345}, 'repository': {'html_url': 'https://github.com/xxx/xxx'}}
        request = factory.post(
            f'/webhook/github/',
            data=payload,
            format='json',
            HTTP_X_GITHUB_EVENT='issues',
            HTTP_X_HUB_SIGNATURE_256='sha256=ok',
        )
        record = Mock()
        record.id = 11
        record.to_dict.return_value = {'id': 11, 'config': {"html_url": "https://github.com/xxx/xxx", "installation_id": "123456"}}

        request.META['HTTP_X_HUB_SIGNATURE_256'] = self._signature(GITHUB_WEBHOOK_SECRET, request.body)
        with patch('seahub.project.connections.ProjectGithubAppInstallation.objects.get_installation_by_installation_id', return_value=record),\
                patch('seahub.project.connections.update_github_issue_by_webhook') as update_mock:
            resp = GithubWebhookView.as_view()(request)
        assert resp.status_code == 200
        update_mock.assert_called_once()


class TestDiscourseWebhookView:
    def _signature(self, secret, body):
        return 'sha256=' + hmac.new(secret.encode(), msg=body, digestmod=hashlib.sha256).hexdigest()

    def test_post_missing_event_header(self, factory, connection_factory):
        connection = connection_factory(connection_type='discourse_forum', config={'webhook_secret': 's'})
        request = factory.post(
            f'/webhook/discourse?connection_id={connection.id}',
            data={},
            format='json',
            HTTP_X_DISCOURSE_EVENT_SIGNATURE='sha256=ok',
        )
        request.META['HTTP_X_DISCOURSE_EVENT_SIGNATURE'] = self._signature('s', request.body)
        resp = DiscourseWebhookView.as_view()(request)
        assert resp.status_code == 400

    def test_post_success_calls_update(self, factory, connection_factory):
        connection = connection_factory(connection_type='discourse_forum', config={'webhook_secret': 's'})
        request = factory.post(
            f'/webhook/discourse?connection_id={connection.id}',
            data={'x': 1},
            format='json',
            HTTP_X_DISCOURSE_EVENT='post_created',
            HTTP_X_DISCOURSE_EVENT_SIGNATURE='sha256=ok',
        )
        request.META['HTTP_X_DISCOURSE_EVENT_SIGNATURE'] = self._signature('s', request.body)
        with patch('seahub.project.connections.update_discourse_topic_by_webhook') as update_mock:
            resp = DiscourseWebhookView.as_view()(request)
        assert resp.status_code == 200
        update_mock.assert_called_once()


class TestProjectConnectionRecordUpdate:

    def test_put_update_outdated_success_calls_update_rows(self, factory, project_creator, real_project, site_connection):
        project = real_project
        request = factory.put(
            f"/api/v1/project/{project.uuid}/connections/{site_connection.id}/records/1/",
            data={'outdated': True},
            format='json'
        )
        request.user = project_creator

        seadb = Mock()

        with patch('seahub.project.connections.SeaDBAPI', return_value=seadb):
            resp = ProjectConnectionRecordView.as_view()(request, project_uuid=project.uuid, connection_id=str(site_connection.id), record_id='1')

        assert resp.status_code == 200
        assert seadb.update_rows.call_count == 1

    def test_put_update_rows_exception(self, factory, project_creator, real_project, site_connection):
        project = real_project
        request = factory.put(
            f"/api/v1/project/{project.uuid}/connections/{site_connection.id}/records/1/",
            data={'outdated': True},
            format='json'
        )
        request.user = project_creator

        seadb = Mock()
        seadb.update_rows.side_effect = Exception('err')

        with patch('seahub.project.connections.SeaDBAPI', return_value=seadb):
            resp = ProjectConnectionRecordView.as_view()(request, project_uuid=project.uuid, connection_id=str(site_connection.id), record_id='1')

        assert resp.status_code == 500

    def test_put_batch_update_success_calls_update_rows(self, factory, project_creator, real_project, site_connection):
        project = real_project
        request = factory.put(
            f"/api/v1/project/{project.uuid}/connections/{site_connection.id}/records/",
            data={'records_data': [{'row_id': '1', 'row': {'outdated': True}}]},
            format='json'
        )
        request.user = project_creator

        seadb = Mock()

        with patch('seahub.project.connections.SeaDBAPI', return_value=seadb):
            resp = ProjectConnectionRecordsView.as_view()(request, project_uuid=project.uuid, connection_id=str(site_connection.id))

        assert resp.status_code == 200
        assert seadb.update_rows.call_count == 1

    def test_put_batch_update_email_unread_cascades_to_emails(
            self, factory, project_creator, real_project, connection_factory):
        project = real_project
        connection = connection_factory(connection_type='email')
        request = factory.put(
            f"/api/v1/project/{project.uuid}/connections/{connection.id}/records/",
            data={'records_data': [{'row_id': '10', 'row': {'unread': False}}]},
            format='json'
        )
        request.user = project_creator

        seadb = Mock()

        with patch('seahub.project.connections.SeaDBAPI', return_value=seadb):
            resp = ProjectConnectionRecordsView.as_view()(
                request, project_uuid=project.uuid, connection_id=str(connection.id))

        assert resp.status_code == 200
        seadb.update_rows.assert_called_once()
        seadb.query_rows.assert_called_once_with(
            project.uuid,
            f"UPDATE `email_{connection.id}` SET unread = ? WHERE thread_id IN (?)",
            params=[False, 10],
        )

    def test_put_batch_update_email_unread_cascades_by_unread_value(
            self, factory, project_creator, real_project, connection_factory):
        project = real_project
        connection = connection_factory(connection_type='email')
        request = factory.put(
            f"/api/v1/project/{project.uuid}/connections/{connection.id}/records/",
            data={'records_data': [
                {'row_id': '10', 'row': {'unread': False}},
                {'row_id': '11', 'row': {'unread': False}},
                {'row_id': '12', 'row': {'unread': True}},
            ]},
            format='json'
        )
        request.user = project_creator

        seadb = Mock()

        with patch('seahub.project.connections.SeaDBAPI', return_value=seadb):
            resp = ProjectConnectionRecordsView.as_view()(
                request, project_uuid=project.uuid, connection_id=str(connection.id))

        assert resp.status_code == 200
        seadb.query_rows.assert_has_calls([
            call(
                project.uuid,
                f"UPDATE `email_{connection.id}` SET unread = ? WHERE thread_id IN (?, ?)",
                params=[False, 10, 11],
            ),
            call(
                project.uuid,
                f"UPDATE `email_{connection.id}` SET unread = ? WHERE thread_id IN (?)",
                params=[True, 12],
            ),
        ])
        assert seadb.query_rows.call_count == 2

    def test_put_batch_update_email_unread_cascade_failure_returns_error(
            self, factory, project_creator, real_project, connection_factory):
        project = real_project
        connection = connection_factory(connection_type='email')
        request = factory.put(
            f"/api/v1/project/{project.uuid}/connections/{connection.id}/records/",
            data={'records_data': [{'row_id': '10', 'row': {'unread': True}}]},
            format='json'
        )
        request.user = project_creator

        seadb = Mock()
        seadb.query_rows.side_effect = Exception('cascade failed')

        with patch('seahub.project.connections.SeaDBAPI', return_value=seadb):
            resp = ProjectConnectionRecordsView.as_view()(
                request, project_uuid=project.uuid, connection_id=str(connection.id))

        assert resp.status_code == 500
        seadb.update_rows.assert_called_once()
        seadb.query_rows.assert_called_once_with(
            project.uuid,
            f"UPDATE `email_{connection.id}` SET unread = ? WHERE thread_id IN (?)",
            params=[True, 10],
        )


class TestProjectConnectionRecordCustomer:

    def _put(self, factory, project_creator, project, connection, data):
        request = factory.put(
            f"/api/v1/project/{project.uuid}/connections/{connection.id}/records/10/",
            data=data,
            format='json'
        )
        request.user = project_creator

        seadb = Mock()

        with patch('seahub.project.connections.SeaDBAPI', return_value=seadb):
            resp = ProjectConnectionRecordView.as_view()(
                request, project_uuid=project.uuid, connection_id=str(connection.id), record_id='10')

        return resp, seadb

    def _put_batch(self, factory, project_creator, project, connection, rows):
        request = factory.put(
            f"/api/v1/project/{project.uuid}/connections/{connection.id}/records/",
            data={'records_data': rows},
            format='json'
        )
        request.user = project_creator

        seadb = Mock()

        with patch('seahub.project.connections.SeaDBAPI', return_value=seadb):
            resp = ProjectConnectionRecordsView.as_view()(
                request, project_uuid=project.uuid, connection_id=str(connection.id))

        return resp, seadb

    def test_put_stores_the_customer(self, factory, project_creator, real_project, connection_factory):
        project = real_project
        connection = connection_factory(connection_type='email')
        customer = PortalCustomer.objects.create(project_uuid=str(project.uuid), name='Acme')

        resp, seadb = self._put(factory, project_creator, project, connection, {'customer_id': str(customer.id)})

        assert resp.status_code == 200
        row = seadb.update_rows.call_args[0][2][0]
        assert row['pk'] == 10
        assert row['row']['customer_id'] == customer.id

    def test_put_clears_the_customer(self, factory, project_creator, real_project, connection_factory):
        project = real_project
        connection = connection_factory(connection_type='email')

        resp, seadb = self._put(factory, project_creator, project, connection, {'customer_id': ''})

        assert resp.status_code == 200
        assert seadb.update_rows.call_args[0][2][0]['row']['customer_id'] is None

    def test_put_returns_404_for_an_unknown_customer(self, factory, project_creator, real_project, connection_factory):
        project = real_project
        connection = connection_factory(connection_type='email')

        resp, seadb = self._put(factory, project_creator, project, connection, {'customer_id': '12345'})

        assert resp.status_code == 404
        seadb.update_rows.assert_not_called()

    def test_put_returns_404_for_a_disabled_customer(self, factory, project_creator, real_project, connection_factory):
        project = real_project
        connection = connection_factory(connection_type='email')
        customer = PortalCustomer.objects.create(
            project_uuid=str(project.uuid), name='Acme', status=PortalCustomer.STATUS_DISABLED)

        resp, seadb = self._put(factory, project_creator, project, connection, {'customer_id': str(customer.id)})

        assert resp.status_code == 404
        seadb.update_rows.assert_not_called()

    def test_put_returns_404_for_a_customer_of_another_project(
            self, factory, project_creator, real_project, connection_factory):
        project = real_project
        connection = connection_factory(connection_type='email')
        other = PortalCustomer.objects.create(project_uuid='00000000-0000-0000-0000-000000000001', name='Acme')

        resp, seadb = self._put(factory, project_creator, project, connection, {'customer_id': str(other.id)})

        assert resp.status_code == 404
        seadb.update_rows.assert_not_called()

    def test_put_returns_400_for_a_non_numeric_customer(
            self, factory, project_creator, real_project, connection_factory):
        project = real_project
        connection = connection_factory(connection_type='email')

        resp, seadb = self._put(factory, project_creator, project, connection, {'customer_id': 'Acme'})

        assert resp.status_code == 400
        seadb.update_rows.assert_not_called()

    def test_put_stores_the_customer_when_a_received_email_domain_matches(
            self, factory, project_creator, real_project, connection_factory):
        project = real_project
        connection = connection_factory(connection_type='email')
        customer = PortalCustomer.objects.create(
            project_uuid=str(project.uuid), name='Acme', email_domain='acme.com')

        seadb = Mock()
        seadb.query_rows.return_value = {'results': [
            {'email_from': 'Bob <bob@ACME.com>'},
            {'email_from': 'carol@other.com'},
        ]}
        request = factory.put(
            f"/api/v1/project/{project.uuid}/connections/{connection.id}/records/10/",
            data={'customer_id': str(customer.id)}, format='json')
        request.user = project_creator
        with patch('seahub.project.connections.SeaDBAPI', return_value=seadb):
            resp = ProjectConnectionRecordView.as_view()(
                request, project_uuid=project.uuid, connection_id=str(connection.id), record_id='10')

        assert resp.status_code == 200
        assert seadb.update_rows.call_args[0][2][0]['row']['customer_id'] == customer.id
        sql = seadb.query_rows.call_args[0][1]
        assert "`is_sender` = false" in sql
        assert '`thread_id` = 10' in sql

    def test_put_reads_later_pages_when_the_thread_exceeds_the_page_size(
            self, factory, project_creator, real_project, connection_factory):
        project = real_project
        connection = connection_factory(connection_type='email')
        customer = PortalCustomer.objects.create(
            project_uuid=str(project.uuid), name='Acme', email_domain='acme.com')

        seadb = Mock()
        seadb.query_rows.side_effect = [
            {'results': [{'email_from': 'a@other.com'}, {'email_from': 'b@other.com'}]},
            {'results': [{'email_from': 'c@acme.com'}]},
        ]
        request = factory.put(
            f"/api/v1/project/{project.uuid}/connections/{connection.id}/records/10/",
            data={'customer_id': str(customer.id)}, format='json')
        request.user = project_creator
        with patch('seahub.seadb_models.email_seadb_api.EMAIL_DOMAIN_PAGE_SIZE', 2), \
                patch('seahub.project.connections.SeaDBAPI', return_value=seadb):
            resp = ProjectConnectionRecordView.as_view()(
                request, project_uuid=project.uuid, connection_id=str(connection.id), record_id='10')

        assert resp.status_code == 200
        assert seadb.query_rows.call_count == 2
        assert 'OFFSET 2' in seadb.query_rows.call_args_list[1][0][1]

    def test_put_returns_400_when_no_received_email_domain_matches(
            self, factory, project_creator, real_project, connection_factory):
        project = real_project
        connection = connection_factory(connection_type='email')
        customer = PortalCustomer.objects.create(
            project_uuid=str(project.uuid), name='Acme', email_domain='acme.com')

        seadb = Mock()
        seadb.query_rows.return_value = {'results': [{'email_from': 'bob@other.com'}]}
        request = factory.put(
            f"/api/v1/project/{project.uuid}/connections/{connection.id}/records/10/",
            data={'customer_id': str(customer.id)}, format='json')
        request.user = project_creator
        with patch('seahub.project.connections.SeaDBAPI', return_value=seadb):
            resp = ProjectConnectionRecordView.as_view()(
                request, project_uuid=project.uuid, connection_id=str(connection.id), record_id='10')

        assert resp.status_code == 400
        assert resp.data['error_msg'] == 'Customer email domain does not match the email.'
        seadb.update_rows.assert_not_called()

    def test_put_returns_400_when_the_thread_has_no_received_email(
            self, factory, project_creator, real_project, connection_factory):
        project = real_project
        connection = connection_factory(connection_type='email')
        customer = PortalCustomer.objects.create(
            project_uuid=str(project.uuid), name='Acme', email_domain='acme.com')

        seadb = Mock()
        seadb.query_rows.return_value = {'results': []}
        request = factory.put(
            f"/api/v1/project/{project.uuid}/connections/{connection.id}/records/10/",
            data={'customer_id': str(customer.id)}, format='json')
        request.user = project_creator
        with patch('seahub.project.connections.SeaDBAPI', return_value=seadb):
            resp = ProjectConnectionRecordView.as_view()(
                request, project_uuid=project.uuid, connection_id=str(connection.id), record_id='10')

        assert resp.status_code == 400
        seadb.update_rows.assert_not_called()

    def test_put_skips_the_domain_check_when_the_customer_has_no_email_domain(
            self, factory, project_creator, real_project, connection_factory):
        project = real_project
        connection = connection_factory(connection_type='email')
        customer = PortalCustomer.objects.create(project_uuid=str(project.uuid), name='Acme')

        resp, seadb = self._put(factory, project_creator, project, connection, {'customer_id': str(customer.id)})

        assert resp.status_code == 200
        seadb.query_rows.assert_not_called()

    def test_put_clears_the_customer_without_reading_the_email(
            self, factory, project_creator, real_project, connection_factory):
        project = real_project
        connection = connection_factory(connection_type='email')

        resp, seadb = self._put(factory, project_creator, project, connection, {'customer_id': ''})

        assert resp.status_code == 200
        seadb.query_rows.assert_not_called()

    def test_put_batch_stores_the_customer(self, factory, project_creator, real_project, connection_factory):
        project = real_project
        connection = connection_factory(connection_type='email')
        customer = PortalCustomer.objects.create(project_uuid=str(project.uuid), name='Acme')

        resp, seadb = self._put_batch(
            factory, project_creator, project, connection,
            [{'row_id': '10', 'row': {'customer_id': str(customer.id)}}])

        assert resp.status_code == 200
        assert seadb.update_rows.call_args[0][2][0]['row']['customer_id'] == customer.id

    def test_put_batch_returns_404_for_an_unknown_customer(
            self, factory, project_creator, real_project, connection_factory):
        project = real_project
        connection = connection_factory(connection_type='email')

        resp, seadb = self._put_batch(
            factory, project_creator, project, connection,
            [{'row_id': '10', 'row': {'customer_id': '12345'}}])

        assert resp.status_code == 404
        seadb.update_rows.assert_not_called()

    def test_put_batch_returns_400_when_no_received_email_domain_matches(
            self, factory, project_creator, real_project, connection_factory):
        project = real_project
        connection = connection_factory(connection_type='email')
        customer = PortalCustomer.objects.create(
            project_uuid=str(project.uuid), name='Acme', email_domain='acme.com')

        seadb = Mock()
        seadb.query_rows.return_value = {'results': [{'email_from': 'bob@other.com'}]}
        request = factory.put(
            f"/api/v1/project/{project.uuid}/connections/{connection.id}/records/",
            data={'records_data': [{'row_id': '10', 'row': {'customer_id': str(customer.id)}}]},
            format='json')
        request.user = project_creator
        with patch('seahub.project.connections.SeaDBAPI', return_value=seadb):
            resp = ProjectConnectionRecordsView.as_view()(
                request, project_uuid=project.uuid, connection_id=str(connection.id))

        assert resp.status_code == 400
        assert resp.data['error_msg'] == 'Customer email domain does not match the email.'
        seadb.update_rows.assert_not_called()

    def test_put_batch_stores_the_customer_when_a_received_email_domain_matches(
            self, factory, project_creator, real_project, connection_factory):
        project = real_project
        connection = connection_factory(connection_type='email')
        customer = PortalCustomer.objects.create(
            project_uuid=str(project.uuid), name='Acme', email_domain='acme.com')

        seadb = Mock()
        seadb.query_rows.return_value = {'results': [{'email_from': 'bob@acme.com'}]}
        request = factory.put(
            f"/api/v1/project/{project.uuid}/connections/{connection.id}/records/",
            data={'records_data': [{'row_id': '10', 'row': {'customer_id': str(customer.id)}}]},
            format='json')
        request.user = project_creator
        with patch('seahub.project.connections.SeaDBAPI', return_value=seadb):
            resp = ProjectConnectionRecordsView.as_view()(
                request, project_uuid=project.uuid, connection_id=str(connection.id))

        assert resp.status_code == 200
        assert seadb.update_rows.call_args[0][2][0]['row']['customer_id'] == customer.id


class TestProjectConnectionRecordsTicketStatus:

    @staticmethod
    def _metadata():
        return [
            {
                'key': 'k_state',
                'name': 'state',
                'data': {'options': [
                    {'id': '0001', 'name': 'open'},
                    {'id': '0002', 'name': 'closed'},
                ]},
            },
            {
                'key': 'k_substate',
                'name': 'substate',
                'data': {
                    'cascade_settings': {'0001': ['0010', '0011'], '0002': ['0014']},
                    'options': [
                        {'id': '0010', 'name': 'New'},
                        {'id': '0011', 'name': 'Working on'},
                        {'id': '0014', 'name': 'Completed'},
                    ],
                },
            },
        ]

    def _create_task_from_ticket(self, factory, project_creator, real_project, connection_factory,
                                 ticket, seadb=None, metadata=None):
        connection = connection_factory(connection_type=ConnectionType.GENERAL_TASK.value, config={})
        request = factory.post(
            f'/api/v1/project/{real_project.uuid}/connections/{connection.id}/records/',
            data={'title': 'From ticket', 'description': {'text': 'Body'}, 'linked_ticket': ticket['_pk']},
            format='json',
        )
        request.user = project_creator
        if seadb is None:
            seadb = Mock()
            seadb.insert_rows.return_value = {'pks': [9]}

        with patch('seahub.project.connections.create_general_task_via_adapter',
                   return_value={'id': 't1', 'title': 'From ticket'}), \
                patch('seahub.project.connections.build_general_task_row_data',
                      return_value={'title': 'From ticket'}), \
                patch('seahub.project.connections.SeaDBAPI', return_value=seadb), \
                patch('seahub.project.connections.get_ticket',
                      return_value=(ticket, metadata or self._metadata())), \
                patch('seahub.project.connections.check_ticket_link_changes',
                      return_value=(Mock(), {})), \
                patch('seahub.project.connections.sync_links_in_connection'), \
                patch('seahub.tickets.ticket_utils.send_ticket_update_msg') as send_ticket_update, \
                patch('seahub.tickets.ticket_utils.send_data_update_msg') as send_data_update:
            resp = ProjectConnectionRecordsView.as_view()(
                request, project_uuid=real_project.uuid, connection_id=str(connection.id))

        return resp, seadb, connection, send_ticket_update, send_data_update

    @staticmethod
    def _ticket_rows(seadb):
        return [c.args[2] for c in seadb.update_rows.call_args_list if c.args[1] == 'tickets']

    def test_open_ticket_moves_to_working_on(self, factory, project_creator, real_project, connection_factory):
        ticket = {'_pk': 11, 'state': 'open', 'substate': 'New', 'linked_connection_records': []}

        resp, seadb, connection, send_ticket_update, send_data_update = self._create_task_from_ticket(
            factory, project_creator, real_project, connection_factory, ticket)

        assert resp.status_code == 201
        ticket_rows = self._ticket_rows(seadb)
        assert len(ticket_rows) == 1
        row = ticket_rows[0][0]['row']
        assert row['linked_connection_records'] == [f'{connection.id}_9']
        assert row['substate'] == 'Working on'
        assert row['modified_time']
        assert 'state' not in row
        assert 'closed_time' not in row

        assert resp.data['ticket']['substate'] == '0011'
        assert resp.data['ticket']['modified_time']
        assert 'state' not in resp.data['ticket']

        status_activity = [
            a for a in resp.data['activities'] if a['activity_type'] == 'substate_changed']
        assert len(status_activity) == 1
        assert status_activity[0]['old_value'] == '0010'
        assert status_activity[0]['new_value'] == '0011'
        assert status_activity[0]['field_key'] == 'k_substate'
        assert 'field_name' not in status_activity[0]

        send_ticket_update.assert_called_once_with(real_project.uuid, updated=1)
        event = send_data_update.call_args.kwargs['event']
        assert event['type'] == 'ticket_updated'
        assert event['new_value'] == {'substate': 'Working on'}

    def test_closed_ticket_is_reopened(self, factory, project_creator, real_project, connection_factory):
        ticket = {'_pk': 11, 'state': 'closed', 'substate': 'Completed', 'linked_connection_records': []}

        resp, seadb, connection, send_ticket_update, send_data_update = self._create_task_from_ticket(
            factory, project_creator, real_project, connection_factory, ticket)

        assert resp.status_code == 201
        row = self._ticket_rows(seadb)[0][0]['row']
        assert row['state'] == 'open'
        assert row['substate'] == 'Working on'
        assert row['closed_time'] == ''

        assert resp.data['ticket']['state'] == '0001'
        assert resp.data['ticket']['substate'] == '0011'
        assert resp.data['ticket']['closed_time'] == ''

        status_activity = [
            a for a in resp.data['activities'] if a['activity_type'] == 'state_substate_changed']
        assert len(status_activity) == 1
        assert status_activity[0]['old_value'] == {'k_state': '0002', 'k_substate': '0014'}
        assert status_activity[0]['new_value'] == {'k_state': '0001', 'k_substate': '0011'}
        assert status_activity[0]['field_key'] == 'k_state_k_substate'

        event = send_data_update.call_args.kwargs['event']
        assert event['type'] == 'ticket_reopened'

    def test_state_follows_working_on_parent_state(
            self, factory, project_creator, real_project, connection_factory):
        metadata = self._metadata()
        metadata[1]['data']['cascade_settings'] = {'0001': ['0010'], '0002': ['0011', '0014']}
        ticket = {'_pk': 11, 'state': 'open', 'substate': 'New', 'linked_connection_records': []}

        resp, seadb, connection, send_ticket_update, send_data_update = self._create_task_from_ticket(
            factory, project_creator, real_project, connection_factory, ticket, metadata=metadata)

        assert resp.status_code == 201
        row = self._ticket_rows(seadb)[0][0]['row']
        assert row['state'] == 'closed'
        assert row['substate'] == 'Working on'
        assert row['closed_time']

        assert resp.data['ticket']['state'] == '0002'
        assert resp.data['ticket']['substate'] == '0011'

        event = send_data_update.call_args.kwargs['event']
        assert event['type'] == 'ticket_closed'

    def test_ticket_already_working_on_is_untouched(
            self, factory, project_creator, real_project, connection_factory):
        ticket = {'_pk': 11, 'state': 'open', 'substate': 'Working on', 'linked_connection_records': []}

        resp, seadb, connection, send_ticket_update, send_data_update = self._create_task_from_ticket(
            factory, project_creator, real_project, connection_factory, ticket)

        assert resp.status_code == 201
        row = self._ticket_rows(seadb)[0][0]['row']
        assert row == {'linked_connection_records': [f'{connection.id}_9']}
        assert 'ticket' not in resp.data
        assert not [a for a in resp.data['activities'] if a['activity_type'] == 'substate_changed']
        send_ticket_update.assert_not_called()
        send_data_update.assert_not_called()

    def test_status_activity_failure_does_not_fail_creation(
            self, factory, project_creator, real_project, connection_factory):
        ticket = {'_pk': 11, 'state': 'open', 'substate': 'New', 'linked_connection_records': []}
        seadb = Mock()

        def insert_rows(base_id, table_name, rows):
            if table_name == 'ticket_activities' and rows[0].get('activity_type') == 'substate_changed':
                raise RuntimeError('activity insert failed')
            return {'pks': [9]}

        seadb.insert_rows.side_effect = insert_rows

        resp, seadb, connection, send_ticket_update, send_data_update = self._create_task_from_ticket(
            factory, project_creator, real_project, connection_factory, ticket, seadb=seadb)

        assert resp.status_code == 201
        assert self._ticket_rows(seadb)[0][0]['row']['substate'] == 'Working on'
        assert resp.data['ticket']['substate'] == '0011'
        send_ticket_update.assert_called_once_with(real_project.uuid, updated=1)
