import io
import json
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from django.core.cache import cache
from django.db import DatabaseError
from django.http import HttpResponse
from django.template.loader import get_template
from django.test import Client
from django.urls import include, path, resolve

from seahub.portal.apis import PortalSettingsView
from seahub.portal.chat import widget_auth
from seahub.portal.chat.widget_config import list_chat_widgets
from seahub.portal.chat.widget_reply import WidgetRun, WidgetRunLost
from seahub.portal.models import PortalChatMessages, PortalChatSessions, PortalCustomDomain, PortalDomainAlias
from seahub.portal.visitor_session import _sign_visitor_uuid, create_visitor_session
from seahub.project.models import Projects


pytestmark = pytest.mark.django_db
PORTAL_HOST = 'support.example.net'
EMBED_ORIGIN = 'https://www.customer.example'
ANSWER = 'See [the guide](https://docs.example.net/reset).'
SOURCES = [{'title': 'Password guide', 'url': 'https://docs.example.net/reset'}]


@pytest.fixture
def widget(settings, real_project, monkeypatch):
    settings.ROOT_URLCONF = 'seahub.urls'
    settings.ENABLE_PORTAL_DOMAIN = False
    settings.SEAQA_WEB_SERVICE_URL = f'https://{PORTAL_HOST}'
    settings.ALLOWED_HOSTS = ['*']
    alias = PortalDomainAlias.objects.ensure_alias(real_project.uuid)
    widget_id = f'w_{uuid4().hex}'
    row = {'enabled': True, 'allowed_origin': EMBED_ORIGIN}
    real_project.settings = json.dumps({'portal': {
        'enable_portal': True,
        'allow_anonymous': True,
        'chat_allowed_sources': {'connection_ids': [15, 16], 'extra_sources': ['knowledge_base', 'ticket']},
        'chat_widgets': {widget_id: row},
    }})
    real_project.save(update_fields=['settings'])
    client = Client(HTTP_HOST=PORTAL_HOST, REMOTE_ADDR=f'fd00::{uuid4().hex[:4]}')
    base_path = f'/widget/v1/{alias.prefix}/{widget_id}/'
    chat_path = f'/api/v1/portal/{real_project.uuid}/chat/'
    upstream = Mock(return_value={'ai_reply': ANSWER, 'sources': SOURCES, 'thought_process': 'not for the client'})
    validation = Mock(return_value={'valid': True, 'reason': ''})
    monkeypatch.setattr('seahub.portal.chat.apis.validate_chat_input', validation)
    monkeypatch.setattr('seahub.portal.chat.apis.get_ai_reply', upstream)
    monkeypatch.setattr('seahub.portal.chat.apis.check_ai_limit', lambda _: False)
    return SimpleNamespace(
        widget_id=widget_id, alias=alias, client=client, project=real_project, row=row, path=base_path,
        chat=chat_path, sessions=chat_path + 'sessions/', upstream=upstream, validation=validation,
    )


def bootstrap(widget):
    return widget.client.post(widget.path + 'bootstrap/', secure=True, HTTP_ORIGIN=f'https://{PORTAL_HOST}')


def create_session(widget):
    issued = bootstrap(widget)
    assert issued.status_code == 200, issued.content
    assert issued['Cache-Control'] == 'no-store'
    assert not issued.cookies
    headers = {'HTTP_AUTHORIZATION': 'Widget ' + issued.json()['token'], 'secure': True}
    created = widget.client.post(widget.sessions, {}, content_type='application/json', **headers)
    assert created.status_code == 201, created.content
    session_uuid = created.json()['session']['session_uuid']
    assert created.json() == {'session': {'session_uuid': session_uuid}}
    return session_uuid, headers


def send(widget, session, headers, stream=False, **extra):
    return widget.client.post(
        widget.chat, {'session_uuid': session, 'query': 'How do I reset my password?', 'stream': stream, **extra},
        content_type='application/json', **headers,
    )


def history(widget, session, headers):
    return widget.client.get(f'{widget.sessions}{session}/messages/', **headers)


def update_settings(factory, user, project, data):
    project_uuid = str(project.uuid)
    request = factory.post(f'/api/v1/portal/{project_uuid}/settings/', data=data, format='json')
    request.user = user
    return PortalSettingsView.as_view()(request, project_uuid=project_uuid)


def test_admin_adds_and_lists_installation_without_deployment_config(factory, project_creator, real_project, settings):
    settings.ENABLE_PORTAL_DOMAIN = False
    settings.SEAQA_WEB_SERVICE_URL = f'https://{PORTAL_HOST}'
    settings.ROOT_URLCONF = 'seahub.urls'
    real_project.settings = json.dumps({'portal': {'enable_portal': True, 'allow_anonymous': True}})
    real_project.save(update_fields=['settings'])
    response = update_settings(factory, project_creator, real_project, {'chat_widget': {'allowed_origin': EMBED_ORIGIN}})

    assert response.status_code == 200, response.data
    install, = response.data['chat_widgets']
    assert install['enabled'] and install['allowed_origin'] == EMBED_ORIGIN
    alias = PortalDomainAlias.objects.get_by_project_uuid(real_project.uuid)
    assert alias is not None
    assert f'data-frame-url="https://{PORTAL_HOST}/widget/v1/{alias.prefix}/{install["id"]}/"' in install['embed_code']
    real_project.refresh_from_db()
    assert real_project.get_settings()['portal']['chat_widgets'][install['id']] == {
        'allowed_origin': EMBED_ORIGIN, 'enabled': True,
    }
    response = update_settings(factory, project_creator, real_project, {'portal_name': 'Help Center'})
    assert response.status_code == 200
    request = factory.get(f'/api/v1/portal/{real_project.uuid}/settings/')
    request.user = project_creator
    response = PortalSettingsView.as_view()(request, project_uuid=str(real_project.uuid))
    assert response.status_code == 200
    assert response.data['portal_name'] == 'Help Center'
    assert response.data['chat_widgets'] == [install]


@pytest.mark.parametrize('origin', [
    None, 'http://www.customer.example', 'https://www.customer.example/',
    'https://*.customer.example', 'https://www.customer.example/guide',
    'https://USER@www.customer.example', f'https://{PORTAL_HOST}', EMBED_ORIGIN,
])
def test_add_widget_rejects_invalid_same_or_duplicate_origin(widget, factory, project_creator, origin):
    response = update_settings(factory, project_creator, widget.project, {'chat_widget': {'allowed_origin': origin}})
    assert response.status_code == 400
    widget.project.refresh_from_db()
    assert widget.project.get_settings()['portal']['chat_widgets'] == {widget.widget_id: widget.row}


def test_install_cannot_be_changed_by_non_admin(widget, factory, auth_user):
    response = update_settings(factory, auth_user, widget.project, {'chat_widget': {'remove': widget.widget_id}})
    assert response.status_code == 403
    assert bootstrap(widget).status_code == 200


def test_widget_requires_correct_portal_alias(widget):
    other_project = Projects.objects.create_project(
        username=widget.project.creator, workspace=widget.project.workspace, name='Another portal',
    )
    other_project.settings = json.dumps({'portal': {'enable_portal': True, 'allow_anonymous': True}})
    other_project.save(update_fields=['settings'])
    other_alias = PortalDomainAlias.objects.ensure_alias(other_project.uuid)
    for path in (
        f'/widget/v1/{widget.widget_id}/',
        f'/widget/v1/unknown-portal/{widget.widget_id}/',
        f'/widget/v1/{other_alias.prefix}/{widget.widget_id}/',
    ):
        assert widget.client.get(path, secure=True).status_code == 404
        assert widget.client.post(path + 'bootstrap/', secure=True, HTTP_ORIGIN=f'https://{PORTAL_HOST}').status_code == 404


def test_widget_uses_portal_sources_and_return_shape(widget):
    session, headers = create_session(widget)
    response = send(widget, session, headers)
    assert response.status_code == 200, response.content
    reply = response.json()
    assert reply['ai_reply'] == ANSWER
    assert reply['sources'] == SOURCES
    assert set(reply) == {'ai_reply', 'sources', 'user_message_id', 'ai_reply_message_id'}
    args = widget.upstream.call_args.args[0]
    assert args['connection_ids'] == [15, 16]
    assert args['extra_sources'] == ['knowledge_base', 'ticket']
    assert args['scenario'] == 'portal-chat'
    messages = history(widget, session, headers).json()
    assert not messages['running_task']
    assert [message['role'] for message in messages['messages']] == ['user', 'assistant']
    assert messages['messages'][0]['id'] == reply['user_message_id']
    assert messages['messages'][-1]['id'] == reply['ai_reply_message_id']
    assert messages['messages'][-1]['content'] == ANSWER
    assert messages['messages'][-1]['sources'] == SOURCES
    assert all(set(message) == {'id', 'content', 'role', 'sources'} for message in messages['messages'])


def test_widget_and_portal_send_the_same_ai_parameters(widget):
    sources = [{
        **SOURCES[0], 'connection_id': 15, '_id': 42, 'path': 'internal-guide',
        'mtime': '2026-07-01T12:00:00Z', 'type': 'knowledge_base', 'ai_summary': 'Guide summary',
        'private_field': {'raw_notes': 'Internal metadata'},
    }]
    widget.upstream.return_value['sources'] = sources
    project_settings = widget.project.get_settings()
    project_settings['prompt'] = 'Product support'
    project_settings['portal']['chat_prompt'] = 'Answer from the help center.'
    widget.project.settings = json.dumps(project_settings)
    widget.project.save(update_fields=['settings'])

    session, headers = create_session(widget)
    widget_reply = send(widget, session, headers)
    assert widget_reply.status_code == 200, widget_reply.content

    username = create_visitor_session()['visitor_uuid']
    widget.client.cookies['portal_visitor_session'] = _sign_visitor_uuid(username)
    portal_session = PortalChatSessions.objects.create_session(
        project_uuid=widget.project.uuid, session_name='Portal chat', username=username,
    )
    portal_reply = send(widget, portal_session.session_uuid, {'secure': True})
    assert portal_reply.status_code == 200, portal_reply.content

    for mock in (widget.validation, widget.upstream):
        widget_params, portal_params = [call.args[0] for call in mock.call_args_list]
        per_session = {'session_uuid', 'message_id'}
        assert {k: v for k, v in widget_params.items() if k not in per_session} == {
            k: v for k, v in portal_params.items() if k not in per_session
        }
        assert widget_params['project_prompt'] == 'Product support'
        assert widget_params['portal_chat_prompt'] == 'Answer from the help center.'

    assert widget_reply.json()['ai_reply'] == portal_reply.json()['ai_reply']
    assert portal_reply.json()['attachments'] == []
    assert portal_reply.json()['sources'] == sources
    portal_history = history(widget, portal_session.session_uuid, {'secure': True}).json()['messages'][-1]
    assert portal_history['sources'] == sources
    assert 'attachments' in portal_history and 'as_context' in portal_history
    public_sources = [{
        **SOURCES[0], 'updated_at': '2026-07-01T12:00:00Z', 'type': 'knowledge_base', 'ai_summary': 'Guide summary',
    }]
    assert widget_reply.json()['sources'] == public_sources
    assert history(widget, session, headers).json()['messages'][-1]['sources'] == public_sources


@pytest.mark.parametrize('check,value,status,code', [
    ('check_anonymous_chat_rate_limit', 'anonymous limit', 429, 'rate_limited'),
    ('get_project_portal_chat_credit_used', float('inf'), 429, 'rate_limited'),
    ('check_ai_limit', True, 402, 'quota_exceeded'),
])
def test_widget_portal_quota_rejections_do_not_record_a_reply(widget, monkeypatch, check, value, status, code):
    session, headers = create_session(widget)
    monkeypatch.setattr(f'seahub.portal.chat.apis.{check}', Mock(return_value=value))

    response = send(widget, session, headers, stream=True)

    assert response.status_code == status
    assert response.json() == {'error_code': code}
    widget.validation.assert_not_called()
    widget.upstream.assert_not_called()
    assert history(widget, session, headers).json() == {'messages': [], 'running_task': False}


def test_widget_rejects_invalid_question_without_recording_a_reply(widget):
    session, headers = create_session(widget)
    widget.validation.return_value = {'valid': False, 'reason': 'Internal validation reason'}

    response = send(widget, session, headers, stream=True)

    assert response.status_code == 400
    assert response.json() == {'error_code': 'question_rejected'}
    widget.upstream.assert_not_called()
    assert history(widget, session, headers).json() == {'messages': [], 'running_task': False}


def test_widget_image_uses_existing_proxy_and_checks_visitor(widget, monkeypatch):
    session, headers = create_session(widget)
    original = f'/file/project/{widget.project.uuid}/attachments/ticket/12/guide.png'
    widget.upstream.return_value = {'ai_reply': f'![Guide]({original})'}
    answer = send(widget, session, headers).json()['ai_reply']
    proxy = answer.removeprefix('![Guide](').removesuffix(')')
    assert proxy.startswith(f'/file/portal-chat-image/{widget.project.uuid}/?token=')
    monkeypatch.setattr('seahub.portal.chat.apis.get_project_file_metadata', Mock())
    file_mock = Mock(return_value=io.BytesIO(b'png'))
    monkeypatch.setattr('seahub.portal.chat.apis.get_project_file', file_mock)
    _, other_headers = create_session(widget)
    assert widget.client.get(proxy, **other_headers).status_code == 403
    file_mock.assert_not_called()
    response = widget.client.get(proxy, **headers)
    assert response.status_code == 200
    assert response['Content-Type'] == 'image/png'
    assert response['Cache-Control'] == 'no-store'
    file_mock.assert_called_once_with(str(widget.project.uuid), 'attachments/ticket/12/guide.png')


def test_widget_rejects_bad_hosts_fields_and_other_visitors(widget):
    assert bootstrap(widget).status_code == 200
    assert widget.client.post(widget.path + 'bootstrap/', secure=True, HTTP_ORIGIN=EMBED_ORIGIN).status_code == 403
    assert widget.client.post(widget.path + 'bootstrap/', secure=True, HTTP_HOST='other.example.net').status_code == 404
    session, headers = create_session(widget)
    _, other_headers = create_session(widget)
    assert history(widget, session, other_headers).status_code == 404
    assert send(widget, session, other_headers).json() == {'error_code': 'session_not_found'}
    assert send(widget, session, headers, attachments=[]).status_code == 400
    assert send(widget, session, headers, connection_ids=[99]).status_code == 400
    assert send(widget, session, headers, clear_context=False).status_code == 400
    assert send(widget, session, headers, stream='true').status_code == 400
    assert widget.client.get(widget.chat, **headers).status_code == 403
    assert widget.client.get(widget.sessions, **headers).status_code == 403
    assert widget.client.get(widget.sessions, HTTP_AUTHORIZATION='Widget', secure=True).status_code == 401
    assert widget.client.get(widget.sessions.replace(str(widget.project.uuid), str(uuid4())), **headers).status_code == 403
    assert widget.client.post(widget.sessions, {}, **{**headers, 'HTTP_HOST': 'other.example.net'}).status_code == 403
    widget.upstream.assert_not_called()


@pytest.mark.parametrize('setting,value', [('allow_anonymous', False), ('enable_password_protection', True)])
def test_non_public_portal_frame_does_not_bootstrap(widget, monkeypatch, setting, value):
    session, headers = create_session(widget)
    project_settings = widget.project.get_settings()
    project_settings['portal'][setting] = value
    widget.project.settings = json.dumps(project_settings)
    widget.project.save(update_fields=['settings'])
    rendered = Mock(side_effect=lambda request, template, context, status: HttpResponse('Widget', status=status))
    monkeypatch.setattr('seahub.portal.chat.widget_views.render', rendered)

    page = widget.client.get(widget.path, secure=True)
    assert page.status_code == 403
    assert rendered.call_args.args[2]['bootstrap_url'] == ''
    assert f'frame-ancestors {EMBED_ORIGIN}' in page['Content-Security-Policy']
    assert bootstrap(widget).status_code == 403
    assert send(widget, session, headers).status_code == 401
    widget.upstream.assert_not_called()


def test_disabling_install_pauses_access_until_reenabled(widget, factory, project_creator):
    def change(operation):
        response = update_settings(factory, project_creator, widget.project, {'chat_widget': operation})
        assert response.status_code == 200, response.data
        return response.data['chat_widgets']

    session, headers = create_session(widget)
    disabled, = change({'id': widget.widget_id, 'enabled': False})
    assert not disabled['enabled'] and not disabled['embed_code']
    assert widget.client.get(widget.path, secure=True).status_code == 404
    assert bootstrap(widget).status_code == 404
    assert history(widget, session, headers).status_code == 401

    enabled, = change({'id': widget.widget_id, 'enabled': True})
    assert enabled['enabled'] and enabled['embed_code']
    assert history(widget, session, headers).status_code == 200
    assert bootstrap(widget).status_code == 200

    assert change({'remove': widget.widget_id}) == []
    assert bootstrap(widget).status_code == 404
    assert history(widget, session, headers).status_code == 401


@pytest.mark.parametrize('method,suffix,data', [
    ('put', '', {'session_name': 'New title'}),
    ('delete', '', {}),
    ('post', 'generate-title/', {'query': 'Question', 'ai_reply': 'Answer'}),
])
def test_session_management_does_not_accept_widget_credentials(widget, method, suffix, data):
    session, headers = create_session(widget)
    response = getattr(widget.client, method)(
        f'{widget.sessions}{session}/{suffix}', data, content_type='application/json', **headers,
    )
    assert response.status_code == 401
    assert PortalChatSessions.objects.get(session_uuid=session).session_name == 'Website chat'


def test_widget_token_renews_idle_ttl_without_exceeding_absolute_expiry(widget, monkeypatch):
    clock = Mock(return_value=100)
    monkeypatch.setattr(widget_auth, 'time', SimpleNamespace(time=clock))
    session, headers = create_session(widget)
    key = widget_auth._token_key(headers['HTTP_AUTHORIZATION'].split()[1])
    touch = Mock(wraps=cache.touch)
    monkeypatch.setattr(cache, 'touch', touch)

    clock.return_value += widget_auth.IDLE_TIMEOUT - 1
    assert history(widget, session, headers).status_code == 200
    touch.assert_called_once_with(key, widget_auth.IDLE_TIMEOUT)

    clock.return_value = 100 + widget_auth.ABSOLUTE_TIMEOUT - 5
    assert history(widget, session, headers).status_code == 200
    touch.assert_called_with(key, 5)
    clock.return_value += 5
    assert history(widget, session, headers).json() == {
        'detail': 'Widget session expired.', 'error_code': 'widget_session_expired',
    }


def test_widget_rejects_token_when_idle_cache_entry_expires(widget):
    session, headers = create_session(widget)
    cache.delete(widget_auth._token_key(headers['HTTP_AUTHORIZATION'].split()[1]))
    response = history(widget, session, headers)
    assert response.status_code == 401
    assert response.json()['error_code'] == 'widget_session_expired'


def test_widget_bootstrap_rate_limit(widget, monkeypatch):
    monkeypatch.setitem(widget_auth.RATE_LIMITS, 'bootstrap', (1, 60, 120))
    monkeypatch.setattr(widget_auth, 'time', SimpleNamespace(time=lambda: 120))

    assert bootstrap(widget).status_code == 200
    response = bootstrap(widget)
    assert response.status_code == 429
    assert response.json() == {'error_code': 'rate_limited'}


@pytest.mark.parametrize('add_results,status', [([False, True, True, True], 200), ([False, False], 503)])
def test_widget_bootstrap_handles_missing_rate_counter(widget, monkeypatch, add_results, status):
    backend = SimpleNamespace(
        add=Mock(side_effect=add_results), incr=Mock(side_effect=ValueError('Key not found')), set=Mock(wraps=cache.set),
    )
    monkeypatch.setattr(widget_auth, 'cache', backend)
    response = bootstrap(widget)
    assert response.status_code == status
    assert backend.add.call_args_list[0] == backend.add.call_args_list[1]
    if status == 503:
        assert response.json() == {'error_code': 'rate_limit_unavailable'}
        backend.set.assert_not_called()


@pytest.mark.parametrize('meta', [{}, {'REMOTE_ADDR': None}, {'HTTP_X_FORWARDED_FOR': 42}, {'REMOTE_ADDR': 'invalid'}])
def test_widget_ip_tolerates_missing_and_invalid_metadata(meta):
    assert widget_auth.widget_ip(SimpleNamespace(META=meta)) == '-'


def test_widget_reloads_portal_sources_without_separate_approval(widget):
    session, headers = create_session(widget)
    project_settings = widget.project.get_settings()
    project_settings['portal']['chat_allowed_sources']['connection_ids'] = [16]
    widget.project.settings = json.dumps(project_settings)
    widget.project.save(update_fields=['settings'])
    assert history(widget, session, headers).status_code == 401
    new_session, new_headers = create_session(widget)
    assert send(widget, new_session, new_headers).status_code == 200
    assert widget.upstream.call_args.args[0]['connection_ids'] == [16]


@pytest.mark.parametrize('legacy', [{'approved_sources': {'connection_ids': [15]}}, {'approval_revision': 0}])
def test_widget_does_not_widen_legacy_installations(widget, legacy):
    project_settings = widget.project.get_settings()
    project_settings['portal']['chat_widgets'][widget.widget_id].update(legacy)
    widget.project.settings = json.dumps(project_settings)
    widget.project.save(update_fields=['settings'])
    assert bootstrap(widget).status_code == 404


def test_widget_uses_portal_stream_preference_when_not_overridden(widget):
    project_settings = widget.project.get_settings()
    project_settings['streaming_response'] = False
    widget.project.settings = json.dumps(project_settings)
    widget.project.save(update_fields=['settings'])
    assert bootstrap(widget).json()['streaming_response'] is False
    session, headers = create_session(widget)
    response = widget.client.post(widget.chat, {'session_uuid': session, 'query': 'hello'}, content_type='application/json', **headers)
    assert response.status_code == 200
    assert response.json()['ai_reply'] == ANSWER


def _stream(upstream, *entries):
    response = Mock()
    response.iter_lines.return_value = iter(entries)
    context = Mock()
    context.__enter__ = Mock(return_value=response)
    context.__exit__ = Mock(return_value=False)
    upstream.return_value = context
    return context


def test_stream_returns_deltas_before_commit_and_preserves_final_links(widget):
    session, headers = create_session(widget)
    sources = [None, {**SOURCES[0], '_id': 42, 'path': 'internal-guide'}]
    raw = _stream(
        widget.upstream,
        b'data: {"status":{"detail":"private upstream diagnostic"}}',
        b'data: {"answer":"See [the"}',
        b'data: {"answer":" guide](https://docs.example.net/reset)."}',
        ('data: ' + json.dumps({'results': {'answer': ANSWER, 'sources': sources}})).encode(),
    )
    response = send(widget, session, headers, stream=True)
    assert response.status_code == 200
    assert history(widget, session, headers).json()['running_task']
    assert send(widget, session, headers).status_code == 409
    widget.validation.assert_called_once()
    chunks = iter(response.streaming_content)
    assert json.loads(next(chunks).removeprefix(b'data: ')) == {'status': {'type': 'processing'}}
    assert json.loads(next(chunks).removeprefix(b'data: ')) == {'answer': 'See [the'}
    assert history(widget, session, headers).json() == {'messages': [], 'running_task': True}
    assert json.loads(next(chunks).removeprefix(b'data: ')) == {'answer': ' guide](https://docs.example.net/reset).'}
    result = json.loads(next(chunks).removeprefix(b'data: '))['results']
    assert result['ai_reply'] == ANSWER
    assert result['sources'] == [{}, SOURCES[0]]
    assert list(chunks) == [b'data: [DONE]\n\n']
    raw.__exit__.assert_called_once()
    messages = history(widget, session, headers).json()
    assert not messages['running_task']
    assert len(messages['messages']) == 2
    assert messages['messages'][-1]['content'] == ANSWER
    assert messages['messages'][-1]['sources'] == result['sources']


@pytest.mark.parametrize('stream', [False, True])
def test_upstream_failure_leaves_history_empty_and_allows_retry(widget, stream):
    session, headers = create_session(widget)
    success = widget.upstream.return_value
    if stream:
        _stream(
            widget.upstream,
            b'data: {"answer":"An unfinished reply"}',
            b'data: [ERROR: upstream_unavailable]',
            b'data: [DONE]',
        )
    else:
        widget.upstream.side_effect = RuntimeError('model failed')

    response = send(widget, session, headers, stream=stream)
    if stream:
        chunks = iter(response.streaming_content)
        assert json.loads(next(chunks).removeprefix(b'data: ')) == {'status': {'type': 'processing'}}
        assert json.loads(next(chunks).removeprefix(b'data: ')) == {'answer': 'An unfinished reply'}
        assert widget.upstream.call_args.args[0]['stream_error_events'] is True
        assert json.loads(next(chunks).removeprefix(b'data: ')) == {'error': {'code': 'upstream_unavailable'}}
        # A client can retry as soon as it reads the error, before the stream closes.
        assert history(widget, session, headers).json() == {'messages': [], 'running_task': False}
        assert list(chunks) == [b'data: [DONE]\n\n']
    else:
        assert response.status_code == 502
        assert response.json() == {'error_code': 'upstream_unavailable'}
        assert history(widget, session, headers).json() == {'messages': [], 'running_task': False}

    widget.upstream.side_effect = None
    widget.upstream.return_value = success
    retry = send(widget, session, headers)
    assert retry.status_code == 200, retry.content
    assert retry.json()['ai_reply_message_id']
    assert len(history(widget, session, headers).json()['messages']) == 2


@pytest.mark.parametrize('stream', [False, True])
def test_second_write_failure_rolls_back_without_success(widget, monkeypatch, stream):
    session, headers = create_session(widget)
    if stream:
        _stream(widget.upstream, b'data: {"results":{"answer":"An answer"}}')
    create = PortalChatMessages.objects.create_message

    def write(session_uuid, message_id, role, content, **kwargs):
        if role == 'assistant':
            raise DatabaseError('simulated failure')
        return create(session_uuid, message_id, role, content, **kwargs)

    monkeypatch.setattr(PortalChatMessages.objects, 'create_message', write)
    response = send(widget, session, headers, stream=stream)
    if stream:
        body = b''.join(response.streaming_content)
        assert b'reply_not_saved' in body and b'results' not in body
    else:
        assert response.status_code == 503
        assert response.json() == {'error_code': 'reply_not_saved'}
    assert history(widget, session, headers).json() == {'messages': [], 'running_task': False}


def test_owner_can_renew_but_expired_owner_cannot_renew_or_release_successor(widget, monkeypatch):
    session_uuid, _ = create_session(widget)
    session = PortalChatSessions.objects.get(session_uuid=session_uuid)
    first, next_run = WidgetRun(session), WidgetRun(session)
    assert first.acquire()
    touch = Mock(wraps=cache.touch)
    monkeypatch.setattr(cache, 'touch', touch)
    first.renewed_at -= 20
    first.renew()
    touch.assert_called_once()
    assert not next_run.acquire()
    cache.delete(first.key)
    assert next_run.acquire()
    with pytest.raises(WidgetRunLost):
        first.renew(force=True)
    first.release()
    assert cache.get(next_run.key) == next_run.run_id
    next_run.release()


@pytest.mark.django_db(transaction=True)
def test_stream_closed_before_first_frame_releases_lease(widget):
    session, headers = create_session(widget)
    response = send(widget, session, headers, stream=True)
    response.close()
    assert history(widget, session, headers).json() == {'messages': [], 'running_task': False}
    widget.upstream.assert_not_called()


def test_named_widget_routes_and_canonical_domains(widget, settings):
    settings.ENABLE_PORTAL_DOMAIN = True
    settings.IS_PORTAL_MODE = True
    settings.PORTAL_SERVICE_ROOT_DOMAIN = 'portals.example.net'
    settings.SEATICKET_SERVER_HOSTNAME = PORTAL_HOST
    settings.ROOT_URLCONF = 'seahub.portal_site_urls'
    settings.MIDDLEWARE = ['seahub.portal.middleware.PortalDomainMiddleware', *settings.MIDDLEWARE]
    project_portal = widget.project.get_settings()['portal']
    matched_host = f'{widget.alias.prefix}.portals.example.net'
    for urlconf in ('seahub.urls', 'seahub.portal_site_urls'):
        assert resolve(widget.path, urlconf=urlconf).url_name == 'portal-chat-widget'
        assert resolve(widget.path + 'bootstrap/', urlconf=urlconf).url_name == 'portal-chat-widget-bootstrap'
    for host, expected in ((PORTAL_HOST, 404), ('unknown.example.net', 404), (matched_host, 200)):
        response = widget.client.post(widget.path + 'bootstrap/', secure=True, HTTP_HOST=host, HTTP_ORIGIN=f'https://{host}')
        assert response.status_code == expected, response.content

    custom_host = 'custom-support.example.net'
    assert f'data-frame-url="https://{matched_host}{widget.path}"' in list_chat_widgets(widget.project.uuid, project_portal)[0]['embed_code']
    PortalCustomDomain.objects.create(domain=custom_host, project_uuid=widget.project.uuid, verified=True)
    assert f'data-frame-url="https://{custom_host}{widget.path}"' in list_chat_widgets(widget.project.uuid, project_portal)[0]['embed_code']
    page = widget.client.get(widget.path, secure=True, HTTP_HOST=matched_host)
    assert page.status_code == 404
    assert page['Cache-Control'] == 'no-store'
    assert 'Content-Security-Policy' not in page
    rejected = widget.client.post(widget.path + 'bootstrap/', secure=True, HTTP_HOST=matched_host, HTTP_ORIGIN=f'https://{matched_host}')
    assert rejected.status_code == 404
    assert rejected.json() == {'error_code': 'widget_unavailable'}
    accepted = widget.client.post(widget.path + 'bootstrap/', secure=True, HTTP_HOST=custom_host, HTTP_ORIGIN=f'https://{custom_host}')
    assert accepted.status_code == 200, accepted.content


@pytest.mark.parametrize('scheme,configured_port,host_port,origin_port,canonical_port', [
    ('https', ':443', '', '', ''),
    ('https', ':443', ':443', '', ''),
    ('https', '', '', ':443', ''),
    ('https', ':8443', ':8443', ':8443', ':8443'),
    ('http', ':80', '', '', ''),
])
def test_widget_normalizes_portal_ports(
    widget, settings, monkeypatch, scheme, configured_port, host_port, origin_port, canonical_port,
):
    settings.SEAQA_WEB_SERVICE_URL = f'{scheme}://{PORTAL_HOST}{configured_port}/support/'
    settings.STATIC_URL = '/static/'
    monkeypatch.setattr('seahub.portal.chat.widget_views.render', Mock(return_value=HttpResponse('Widget')))
    canonical_origin = f'{scheme}://{PORTAL_HOST}{canonical_port}'
    install, = list_chat_widgets(widget.project.uuid, widget.project.get_settings()['portal'])
    assert f'src="{canonical_origin}/static/widget/v1/loader.js"' in install['embed_code']
    assert f'data-frame-url="{canonical_origin}{widget.path}"' in install['embed_code']

    request_options = {'secure': scheme == 'https', 'HTTP_HOST': PORTAL_HOST + host_port}
    assert widget.client.get(widget.path, **request_options).status_code == 200
    response = widget.client.post(
        widget.path + 'bootstrap/', HTTP_ORIGIN=f'{scheme}://{PORTAL_HOST}{origin_port}', **request_options,
    )
    assert response.status_code == 200, response.content


@pytest.mark.parametrize('origin', [
    '', 'null', f'http://{PORTAL_HOST}', f'https://{PORTAL_HOST}:8443', f'https://{PORTAL_HOST}/',
    f'https://{PORTAL_HOST}?key=value', f'https://user@{PORTAL_HOST}',
])
def test_widget_rejects_invalid_origins_after_normalization(widget, settings, origin):
    settings.SEAQA_WEB_SERVICE_URL = f'https://{PORTAL_HOST}:443'
    response = widget.client.post(widget.path + 'bootstrap/', secure=True, HTTP_ORIGIN=origin)
    assert response.status_code == 403


@pytest.mark.parametrize('static_url,loader_url', [
    ('/support/static/', f'https://{PORTAL_HOST}/support/static/widget/v1/loader.js'),
    ('https://assets.example.net/static/', 'https://assets.example.net/static/widget/v1/loader.js'),
])
def test_widget_routes_include_site_root(widget, settings, monkeypatch, static_url, loader_url):
    urlconf = ModuleType('test_widget_site_root')
    urlconf.urlpatterns = [path('support/', include('seahub.portal.urls'))]
    settings.ROOT_URLCONF = urlconf
    settings.SITE_ROOT = '/support/'
    settings.STATIC_URL = static_url
    rendered = Mock(return_value=HttpResponse('Widget'))
    monkeypatch.setattr('seahub.portal.chat.widget_views.render', rendered)
    frame_url = '/support' + widget.path
    install, = list_chat_widgets(widget.project.uuid, widget.project.get_settings()['portal'])
    assert f'src="{loader_url}"' in install['embed_code']
    assert f'data-frame-url="https://{PORTAL_HOST}{frame_url}"' in install['embed_code']
    page = widget.client.get(frame_url, secure=True)
    assert page.status_code == 200
    bootstrap_url = rendered.call_args.args[2]['bootstrap_url']
    assert bootstrap_url == frame_url + 'bootstrap/'
    response = widget.client.post(bootstrap_url, secure=True, HTTP_ORIGIN=f'https://{PORTAL_HOST}')
    assert response.status_code == 200, response.content
    assert response.json()['chat_url'] == '/support' + widget.chat
    assert response.json()['sessions_url'] == '/support' + widget.sessions


def test_widget_frame_is_the_only_embeddable_endpoint(widget, monkeypatch):
    rendered = Mock(return_value=HttpResponse('Widget'))
    monkeypatch.setattr('seahub.portal.chat.widget_views.render', rendered)
    response = widget.client.get(widget.path, secure=True)
    assert response.status_code == 200
    assert f'frame-ancestors {EMBED_ORIGIN}' in response['Content-Security-Policy']
    assert response['Cache-Control'] == 'no-store'
    assert rendered.call_args.args[2]['bootstrap_url'] == widget.path + 'bootstrap/'
    assert get_template(rendered.call_args.args[1])
    assert 'Content-Security-Policy' not in bootstrap(widget)
    assert widget.client.get(widget.path, secure=True, HTTP_HOST='not-the-portal.example.net').status_code == 404
