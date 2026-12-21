import React, { useCallback, useEffect, useRef, useState } from 'react';
import { I18nextProvider } from 'react-i18next';
import { createRoot } from 'react-dom/client';
import i18n from '@/_i18n/i18n-seafile-editor';
import ChatIcon from '@/assets/icons/chat.svg';
import CloseIcon from '@/assets/icons/close.svg';
import NewChatIcon from '@/assets/icons/new-chat.svg';
import Chat from '@/project/main-panel/ask/chat';
import { resolveWidgetImage } from './utils/image';
import './widget.css';

const gettext = text => window.gettext ? window.gettext(text) : text;
const MESSAGE_TYPE = 'seaticket-widget-v1';
const CHAT_LIMIT = 4000;
const SESSION_TIMEOUT_MS = 15000;
const REPLY_TIMEOUT_MS = 6 * 60 * 1000;

function messageFor(code) {
  switch (code) {
    case 'invalid_request': return gettext('Check your question and try again.');
    case 'question_rejected': return gettext('This question could not be accepted.');
    case 'widget_session_expired': return gettext('This chat has expired.');
    case 'widget_unavailable':
    case 'session_not_found': return gettext('Chat is currently unavailable.');
    case 'quota_exceeded': return gettext('Chat has reached its usage limit.');
    case 'rate_limited': return gettext('Too many requests. Try again later.');
    case 'chat_running': return gettext('Another question was already in progress. Your new question was not sent.');
    case 'reply_not_saved': return gettext('The answer could not be saved. Your question was not sent again.');
    case 'upstream_unavailable': return gettext('Unable to answer right now. Try again later.');
    default: return gettext('The answer could not be confirmed. Your question was not sent again.');
  }
}

async function request(url, { token, data, method = 'GET', signal } = {}) {
  const headers = { Accept: 'application/json' };
  if (token) headers.Authorization = `Widget ${token}`;
  if (data !== undefined) headers['Content-Type'] = 'application/json';
  const response = await fetch(url, {
    method, headers, credentials: 'omit', cache: 'no-store', redirect: 'error', signal,
    body: data === undefined ? undefined : JSON.stringify(data),
  });
  if (!response.ok) {
    const body = await response.json().catch(() => ({}));
    const fallback = {
      400: 'invalid_request', 401: 'widget_session_expired', 402: 'quota_exceeded', 403: 'widget_unavailable',
      404: 'widget_unavailable', 409: 'chat_running', 429: 'rate_limited', 502: 'upstream_unavailable',
    };
    throw new Error(body.error_code || fallback[response.status] || 'unconfirmed');
  }
  return response;
}

async function withRequestDeadline(timeoutMs, run) {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), timeoutMs);
  try {
    return await run(controller.signal);
  } finally {
    clearTimeout(timeout);
  }
}

function Widget({ hostOrigin, bootstrapUrl, portalName }) {
  const [connected, setConnected] = useState(false);
  const [access, setAccess] = useState(null);
  const [expired, setExpired] = useState(false);
  const [messages, setMessages] = useState([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [recoverable, setRecoverable] = useState(false);
  const input = useRef(null);
  const session = useRef(null);
  const pendingCheck = useRef(null);
  const operation = useRef(false);
  const useStreaming = useRef(typeof ReadableStream !== 'undefined' && typeof TextDecoder !== 'undefined');

  useEffect(() => {
    if (window.parent === window || window.parent !== window.top) return;
    const onMessage = event => {
      if (event.origin !== hostOrigin || event.source !== window.parent || event.data?.type !== MESSAGE_TYPE) return;
      if (event.data.action === 'init') setConnected(true);
      if (event.data.action === 'focus') input.current?.focusInput();
    };
    window.addEventListener('message', onMessage);
    window.parent.postMessage({ type: MESSAGE_TYPE, action: 'ready' }, hostOrigin);
    return () => window.removeEventListener('message', onMessage);
  }, [hostOrigin]);

  useEffect(() => {
    if (!connected) return;
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 15000);
    request(bootstrapUrl, { method: 'POST', signal: controller.signal })
      .then(response => response.json())
      .then(setAccess)
      .catch(err => setError(messageFor(err.message === 'rate_limited' ? 'rate_limited' : 'widget_unavailable')))
      .finally(() => clearTimeout(timeout));
    return () => controller.abort();
  }, [bootstrapUrl, connected]);

  const resolveImage = useCallback(src => {
    return resolveWidgetImage(src, access?.image_url, access?.token, window.location.href);
  }, [access]);

  function handleError(err) {
    if (err.message === 'widget_session_expired') setExpired(true);
    setError(messageFor(err.message));
  }

  async function syncHistory() {
    const { token, sessions_url: sessionsUrl } = access;
    for (const delay of [0, 400, 1000, 2000, 3500]) {
      if (delay) await new Promise(resolve => setTimeout(resolve, delay));
      const history = await withRequestDeadline(4000, async signal => {
        const response = await request(`${sessionsUrl}${session.current}/messages/`, { token, signal });
        return response.json();
      });
      setMessages(history.messages);
      if (history.running_task) continue;

      const pending = pendingCheck.current;
      pendingCheck.current = null;
      if (pending) {
        const latestPair = history.messages.filter(item => item.id > pending.baseline);
        if (latestPair.length === 2 && latestPair[0].role === 'user' && latestPair[0].content === pending.query &&
            latestPair[1].role === 'assistant') setError('');
      }
      return true;
    }
    return false;
  }

  async function send({ message }, receiveReply) {
    const query = message.trim();
    if (!access || expired || operation.current || recoverable || !query || query.length > CHAT_LIMIT) return;
    operation.current = true;
    setError('');
    setBusy(true);
    const baseline = messages.reduce((max, message) => Math.max(max, Number(message.id) || 0), 0);
    let posted = false;
    try {
      // Keep the deadline active until the shared reader finishes the response body.
      await withRequestDeadline(REPLY_TIMEOUT_MS, signal => receiveReply(query, async () => {
        const { token, chat_url: chatUrl, sessions_url: sessionsUrl, streaming_response: streamingResponse } = access;
        if (!session.current) {
          session.current = await withRequestDeadline(SESSION_TIMEOUT_MS, async sessionSignal => {
            const response = await request(sessionsUrl, { token, data: {}, method: 'POST', signal: sessionSignal });
            return (await response.json()).session.session_uuid;
          });
        }
        posted = true;
        return request(chatUrl, {
          method: 'POST', token, signal,
          data: { query, session_uuid: session.current, stream: streamingResponse !== false && useStreaming.current },
        });
      }));
    } catch (err) {
      if (err.message === 'unreadable_stream') useStreaming.current = false;
      handleError(!posted && err.name === 'AbortError' ? new Error('upstream_unavailable') : err);
      const definitive = ['widget_session_expired', 'widget_unavailable', 'session_not_found',
        'invalid_request', 'question_rejected', 'rate_limited', 'quota_exceeded'];
      if ((!posted || definitive.includes(err.message) || err.message === 'chat_running') && !input.current?.getProblem()) {
        input.current?.setAsk([query]);
      }
      if (posted && session.current && !definitive.includes(err.message)) {
        pendingCheck.current = err.message === 'chat_running' ? null : { baseline, query };
        try {
          setRecoverable(!(await syncHistory()));
        } catch (syncError) {
          if (syncError.message === 'widget_session_expired') handleError(syncError);
          else setRecoverable(true);
        }
      }
    } finally {
      setBusy(false);
      operation.current = false;
    }
  }

  async function checkHistory() {
    if (operation.current) return;
    operation.current = true;
    setBusy(true);
    try {
      setRecoverable(!(await syncHistory()));
    } catch (err) {
      handleError(err);
    } finally {
      operation.current = false;
      setBusy(false);
    }
  }

  function newChat() {
    if (operation.current) return;
    session.current = null;
    pendingCheck.current = null;
    input.current?.clearInput();
    setMessages([]);
    setRecoverable(false);
    setError('');
    input.current?.focusInput();
  }

  function close() {
    window.parent.postMessage({ type: MESSAGE_TYPE, action: 'close' }, hostOrigin);
  }

  const notice = error && (
    <div className="widget-notice" role="status">
      {error}
      {(expired || !access) && <button type="button" onClick={() => window.location.reload()}>{gettext('Start again')}</button>}
      {recoverable && !expired && <button type="button" onClick={checkHistory} disabled={busy}>{gettext('Check messages')}</button>}
    </div>
  );

  return (
    <main className="widget-chat" onKeyDown={event => { if (event.key === 'Escape' && !event.nativeEvent.isComposing) close(); }}>
      <header className="widget-header">
        <ChatIcon className="widget-mark" aria-hidden="true" />
        <h1>{portalName}</h1>
        <button type="button" disabled={busy || !access || expired || (!messages.length && !recoverable)} onClick={newChat}
          title={gettext('New chat')} aria-label={gettext('New chat')}>
          <NewChatIcon aria-hidden="true" />
        </button>
        <button type="button" onClick={close} title={gettext('Close chat')} aria-label={gettext('Close chat')}>
          <CloseIcon aria-hidden="true" />
        </button>
      </header>
      {access ? (
        <Chat conversation={{
          messages,
          onMessagesChange: setMessages,
          inputRef: input,
          readOnly: expired,
          isReply: busy || recoverable,
          inputLabel: gettext('Your question'),
          placeholder: gettext('Ask a question...'),
          maxLength: CHAT_LIMIT,
          notice,
          sendMessage: send,
          resolveImage,
        }} />
      ) : (
        notice || <p className="widget-status" role="status">{gettext('Connecting...')}</p>
      )}
    </main>
  );
}

const element = document.getElementById('portal-widget');
createRoot(element).render(
  <I18nextProvider i18n={i18n}><Widget {...element.dataset} /></I18nextProvider>
);
