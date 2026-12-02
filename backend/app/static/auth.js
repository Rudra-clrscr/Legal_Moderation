/* SVM Astra AI pages: API paths and sign-in, shared by every page in app/static.
 *
 * 1. Paths. The pages call "/api/...". On the server they live under a path of a shared domain
 *    (e.g. https://…/svm/profile.html), where "/api" would reach another app. Every "/api/..."
 *    call is rewritten relative to the page: /svm/api/... there, /api/... locally.
 * 2. Sign-in. On the server every /api call needs a BONC Admin / SuperAdmin AuthToken
 *    (Authorization: Bearer). When the API answers 401, this asks for the token once, keeps it
 *    for this browser tab only (sessionStorage), and adds it to every API call. Locally sign-in
 *    is off, the API never answers 401, and nothing is shown.
 *
 * Load it before the page's own scripts:  <script src="auth.js"></script>
 */
(function () {
  'use strict';
  const KEY = 'svm_auth_token';
  const store = {
    get() { try { return sessionStorage.getItem(KEY) || ''; } catch (e) { return ''; } },
    set(v) { try { v ? sessionStorage.setItem(KEY, v) : sessionStorage.removeItem(KEY); } catch (e) { /* private mode */ } },
  };

  function apiUrl(u) {
    if (typeof u === 'string' && (u === '/api' || u.startsWith('/api/') || u.startsWith('/api?'))) {
      return new URL(u.slice(1), document.baseURI).href;
    }
    return u;
  }
  function isApi(u) {
    try {
      const url = new URL(typeof u === 'string' ? u : u.url, document.baseURI);
      return url.origin === location.origin && url.pathname.startsWith(new URL('api/', document.baseURI).pathname);
    } catch (e) { return false; }
  }

  // --- fetch -----------------------------------------------------------------------------
  const realFetch = window.fetch.bind(window);
  window.fetch = function (input, init) {
    input = apiUrl(input);
    if (!isApi(input)) return realFetch(input, init);
    const token = store.get();
    if (token) {
      init = { ...(init || {}) };
      const headers = new Headers(init.headers || (input instanceof Request ? input.headers : undefined));
      headers.set('Authorization', 'Bearer ' + token);
      init.headers = headers;
    }
    return realFetch(input, init).then(res => { if (res.status === 401) needSignIn(token); return res; });
  };

  // --- XMLHttpRequest (resume upload with progress) ----------------------------------------
  const realOpen = XMLHttpRequest.prototype.open;
  XMLHttpRequest.prototype.open = function (method, url, ...rest) {
    url = apiUrl(url);
    realOpen.call(this, method, url, ...rest);
    if (isApi(url)) {
      const token = store.get();
      if (token) this.setRequestHeader('Authorization', 'Bearer ' + token);
      this.addEventListener('load', () => { if (this.status === 401) needSignIn(token); });
    }
  };

  // --- Sign-in dialog --------------------------------------------------------------------
  let dialog = null;
  function needSignIn(sentToken) {
    if (sentToken) store.set('');  // the token we sent was refused (expired or wrong)
    open(sentToken ? 'Your sign-in has expired or the token was not accepted. Paste a new AuthToken.' : '');
  }

  function open(message) {
    if (!document.body) { document.addEventListener('DOMContentLoaded', () => open(message), { once: true }); return; }
    if (!dialog) build();
    dialog.querySelector('.svm-auth-msg').textContent = message || '';
    dialog.querySelector('.svm-auth-msg').hidden = !message;
    if (!dialog.open) dialog.showModal();
    dialog.querySelector('textarea').focus();
  }

  function build() {
    const css = document.createElement('style');
    css.textContent = `
      .svm-auth{border:0;border-radius:14px;padding:0;width:min(440px,calc(100vw - 32px));box-shadow:0 20px 60px rgba(0,0,0,.25);font:14px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif;color:#1c2333;background:#fff}
      .svm-auth::backdrop{background:rgba(15,23,42,.45)}
      .svm-auth form{padding:22px 22px 18px;display:grid;gap:12px}
      .svm-auth h2{margin:0;font-size:18px}
      .svm-auth p{margin:0;color:#5b6475}
      .svm-auth textarea{width:100%;box-sizing:border-box;min-height:84px;resize:vertical;border:1px solid #cfd5e1;border-radius:10px;padding:10px;font:12px/1.4 ui-monospace,Consolas,monospace;color:inherit;background:#fff}
      .svm-auth .svm-auth-msg{color:#b42318;background:#fef3f2;border-radius:8px;padding:8px 10px}
      .svm-auth .row{display:flex;gap:8px;justify-content:flex-end;align-items:center}
      .svm-auth button{border-radius:9px;padding:8px 16px;font:600 14px system-ui,sans-serif;cursor:pointer;border:1px solid #cfd5e1;background:#fff;color:#1c2333}
      .svm-auth button.primary{background:#1d4ed8;border-color:#1d4ed8;color:#fff}
      .svm-auth button:disabled{opacity:.6;cursor:default}
      .svm-auth-chip{position:fixed;right:12px;bottom:12px;z-index:9999;display:flex;gap:8px;align-items:center;background:#fff;border:1px solid #cfd5e1;border-radius:999px;padding:4px 6px 4px 12px;font:12px system-ui,sans-serif;color:#5b6475;box-shadow:0 4px 14px rgba(0,0,0,.08)}
      .svm-auth-chip button{border:0;background:#eef2ff;color:#1d4ed8;border-radius:999px;padding:3px 10px;font:600 12px system-ui,sans-serif;cursor:pointer}
      @media (prefers-color-scheme: dark){
        .svm-auth,.svm-auth textarea,.svm-auth button,.svm-auth-chip{background:#1b2130;color:#e6e9f0;border-color:#3a4256}
        .svm-auth p,.svm-auth-chip{color:#a9b1c3}
        .svm-auth .svm-auth-msg{background:#3b1d1d;color:#fca5a5}
        .svm-auth-chip button{background:#26304a;color:#93b4ff}
      }`;
    document.head.appendChild(css);
    dialog = document.createElement('dialog');
    dialog.className = 'svm-auth';
    dialog.innerHTML = `
      <form method="dialog">
        <h2>Sign in to SVM Astra AI</h2>
        <p>Paste the AuthToken of a BONC <b>Admin</b> or <b>SuperAdmin</b> account. It is kept for this browser tab only.</p>
        <p class="svm-auth-msg" role="alert" hidden></p>
        <textarea placeholder="eyJhbGciOi…" spellcheck="false" autocomplete="off" aria-label="AuthToken"></textarea>
        <div class="row">
          <button type="button" value="cancel">Cancel</button>
          <button type="submit" class="primary">Sign in</button>
        </div>
      </form>`;
    const msg = dialog.querySelector('.svm-auth-msg');
    const area = dialog.querySelector('textarea');
    const submit = dialog.querySelector('button.primary');
    dialog.querySelector('button[value="cancel"]').addEventListener('click', () => dialog.close());
    area.addEventListener('keydown', e => { if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); submit.click(); } });
    dialog.querySelector('form').addEventListener('submit', async e => {
      e.preventDefault();
      const token = area.value.trim().replace(/^Bearer\s+/i, '');
      if (!token) { area.focus(); return; }
      submit.disabled = true; submit.textContent = 'Checking…';
      try {
        const res = await realFetch(new URL('api/profile/fields', document.baseURI), { headers: { Authorization: 'Bearer ' + token } });
        if (res.ok) { store.set(token); location.reload(); return; }
        msg.textContent = res.status === 403 ? 'This account is not an Admin or SuperAdmin.'
          : res.status === 401 ? 'That token was not accepted. Check that it is complete and not expired.'
          : `Sign-in could not be checked (HTTP ${res.status}). Try again.`;
      } catch (err) {
        msg.textContent = 'Could not reach the server. Check your connection and try again.';
      }
      msg.hidden = false;
      submit.disabled = false; submit.textContent = 'Sign in';
    });
    document.body.appendChild(dialog);
  }

  // Signed-in chip with "Sign out" (only when a token is in use, i.e. never locally).
  function chip() {
    if (!store.get() || document.querySelector('.svm-auth-chip')) return;
    if (!dialog) build();
    const el = document.createElement('div');
    el.className = 'svm-auth-chip';
    el.innerHTML = '<span>Signed in</span><button type="button">Sign out</button>';
    el.querySelector('button').addEventListener('click', () => { store.set(''); location.reload(); });
    document.body.appendChild(el);
  }

  // Ask at once instead of on the first failed action: one cheap admin call when the page opens.
  document.addEventListener('DOMContentLoaded', () => {
    chip();
    window.fetch('/api/profile/fields').catch(() => {});
  });
})();
