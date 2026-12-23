(() => {
  'use strict';
  const script = document.currentScript;
  if (!script?.dataset.frameUrl || window.self !== window.top) return;
  let url;
  try {
    url = new URL(script.dataset.frameUrl);
  } catch {
    return;
  }
  if (!['https:', 'http:'].includes(url.protocol) || url.origin === location.origin || url.username || url.password) return;

  const protocol = 'seaticket-widget-v1';
  const label = script.dataset.label || 'Support chat';
  const launcher = document.createElement('div');
  launcher.hidden = true;
  const shadow = launcher.attachShadow({ mode: 'open' });
  const css = document.createElement('link');
  css.rel = 'stylesheet';
  css.href = new URL('loader.css', script.src).href;
  css.onload = () => { launcher.hidden = false; };
  const toggle = document.createElement('button');
  toggle.type = 'button';
  toggle.className = 'launcher';
  toggle.setAttribute('aria-label', label);
  toggle.setAttribute('aria-expanded', 'false');
  toggle.setAttribute('aria-controls', 'seaticket-chat-panel');
  toggle.title = label;
  const icon = document.createElement('img');
  icon.src = new URL('chat.svg', script.src).href;
  icon.alt = '';
  icon.width = 24;
  icon.height = 24;
  toggle.append(icon);

  const panel = document.createElement('section');
  panel.id = 'seaticket-chat-panel';
  panel.className = 'panel';
  panel.setAttribute('aria-label', label);
  panel.hidden = true;
  const status = document.createElement('div');
  status.className = 'status';
  status.setAttribute('role', 'status');
  const frameSlot = document.createElement('div');
  frameSlot.className = 'frame-slot';
  const footer = document.createElement('footer');
  try {
    const portalUrl = new URL(script.dataset.portalUrl);
    if (portalUrl.origin === url.origin) {
      const link = document.createElement('a');
      link.href = portalUrl.href;
      link.target = '_blank';
      link.rel = 'noopener noreferrer';
      link.textContent = script.dataset.portalLabel || 'Open portal';
      footer.append(link);
    }
  } catch {
    // The standalone portal link is optional.
  }
  panel.append(status, frameSlot, footer);
  shadow.append(css, toggle, panel);

  let frame;
  let ready = false;
  let timer;
  function post(action) {
    frame?.contentWindow?.postMessage({ type: protocol, action }, url.origin);
  }

  function close() {
    panel.hidden = true;
    toggle.setAttribute('aria-expanded', 'false');
    toggle.focus();
  }

  function loadFrame() {
    frame = document.createElement('iframe');
    frame.title = label;
    frame.referrerPolicy = 'no-referrer';
    frame.setAttribute('sandbox', 'allow-scripts allow-same-origin allow-popups allow-popups-to-escape-sandbox');
    frame.className = 'frame-loading';
    frame.src = url.href;
    frameSlot.replaceChildren(frame);
    status.hidden = false;
    status.textContent = script.dataset.loadingLabel || 'Connecting...';
    clearTimeout(timer);
    timer = setTimeout(() => {
      if (ready) return;
      frame.remove();
      frame = null;
      const retry = document.createElement('button');
      retry.type = 'button';
      retry.className = 'retry';
      retry.textContent = script.dataset.retryLabel || 'Try again';
      retry.addEventListener('click', loadFrame);
      status.textContent = script.dataset.unavailableLabel || 'Chat is currently unavailable.';
      status.append(retry);
    }, 15000);
  }

  window.addEventListener('message', event => {
    if (event.origin !== url.origin || event.source !== frame?.contentWindow || event.data?.type !== protocol) return;
    if (event.data.action === 'ready') {
      ready = true;
      clearTimeout(timer);
      status.hidden = true;
      frame.classList.remove('frame-loading');
      post('init');
    } else if (ready && event.data.action === 'close') {
      close();
    }
  });
  toggle.addEventListener('click', () => {
    if (!panel.hidden) {
      close();
      return;
    }
    panel.hidden = false;
    toggle.setAttribute('aria-expanded', 'true');
    if (!frame) loadFrame();
    else if (ready) post('focus');
  });
  shadow.addEventListener('keydown', event => { if (event.key === 'Escape') close(); });
  if (document.body) document.body.append(launcher);
  else document.addEventListener('DOMContentLoaded', () => document.body.append(launcher), { once: true });
})();
