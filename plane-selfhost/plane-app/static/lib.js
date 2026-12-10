/* Shared helpers for the company apps that talk to org-api (org, tasks, home, admin, dashboard).
   Served at /apps/lib.js; a page includes it with <script src="/apps/lib.js"></script> and
   <link rel="stylesheet" href="/apps/lib.css">, then calls App.boot().

   The older page (blank, attendance analytics) is self-contained and carries its own copy of the
   boot code; this file is the same logic in one place for the newer ones. */
const App = (() => {
  const $ = (id) => document.getElementById(id);
  const PARAMS = new URLSearchParams(location.search);
  const EMBED = PARAMS.get('embed') === '1';
  const TZ = (() => { try { return Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC'; } catch { return 'UTC'; } })();
  const WANTED_WORKSPACE = PARAMS.get('workspace') || (() => { try { return localStorage.getItem('plane-apps.workspace'); } catch { return null; } })();
  const state = { me: null, workspace: null, workspaces: [], who: null };

  if (PARAMS.get('theme')) document.documentElement.dataset.theme = PARAMS.get('theme');
  document.addEventListener('DOMContentLoaded', () => {
    if (!EMBED) return;
    document.body.classList.add('embed');
    // Inside Plane's page area: links to Plane itself leave the frame instead of nesting Plane in Plane.
    document.addEventListener('click', (e) => {
      const a = e.target.closest && e.target.closest('a[href]'); if (!a || a.target) return;
      const u = new URL(a.href, location.href);
      if (u.origin === location.origin && !(u.pathname === location.pathname && u.hash)) a.target = '_top';
    }, true);
  });

  // ---- DOM ------------------------------------------------------------------------------
  /** el('div', 'card', 'text') or el('button', {class: 'small', onclick: fn, title: '…'}, child, child…) */
  function el(tag, attrs, ...children) {
    const e = document.createElement(tag);
    if (typeof attrs === 'string') e.className = attrs;
    else if (attrs) for (const [k, v] of Object.entries(attrs)) {
      if (v === null || v === undefined || v === false) continue;
      if (k === 'class') e.className = v;
      else if (k === 'dataset') Object.assign(e.dataset, v);
      else if (k.startsWith('on') && typeof v === 'function') e.addEventListener(k.slice(2), v);
      else if (k in e && k !== 'list' && k !== 'form') e[k] = v;
      else e.setAttribute(k, v === true ? '' : v);
    }
    for (const c of children.flat()) if (c !== null && c !== undefined && c !== false) e.append(c.nodeType ? c : document.createTextNode(String(c)));
    return e;
  }
  const clear = (node) => { node.textContent = ''; return node; };
  const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const asList = (d) => Array.isArray(d) ? d : (d && d.results) || [];
  /** Fill a <select> with [{value, label, disabled?}], keeping the current value when it still exists. */
  function options(select, items, value) {
    const keep = value !== undefined ? value : select.value;
    clear(select);
    for (const it of items) select.append(el('option', { value: it.value ?? '', disabled: it.disabled }, it.label));
    if ([...select.options].some((o) => o.value === String(keep ?? ''))) select.value = String(keep ?? '');
    return select;
  }
  function notice(node, message, isError) { node.textContent = message || ''; node.classList.toggle('error', !!isError); }

  // ---- HTTP -----------------------------------------------------------------------------
  async function api(url, opts = {}) {
    const headers = { Accept: 'application/json', ...(opts.body ? { 'Content-Type': 'application/json' } : {}), ...(opts.headers || {}) };
    const res = await fetch(url, { credentials: 'same-origin', ...opts, headers });
    const text = await res.text();
    let data = null; try { data = text ? JSON.parse(text) : null; } catch { data = text; }
    if (!res.ok) { const e = new Error((data && (data.error || data.detail)) || ('HTTP ' + res.status)); e.status = res.status; e.data = data; throw e; }
    return data;
  }
  /** Call org-api: org('/structure'), org('/roles', {method: 'POST', body: {...}}), org('/people/' + id, {query: {dry_run: 1}}). */
  function org(path, opts = {}) {
    const q = new URLSearchParams({ workspace: state.workspace ? state.workspace.slug : (WANTED_WORKSPACE || ''), tz: TZ, ...(opts.query || {}) });
    const body = opts.body && typeof opts.body !== 'string' ? JSON.stringify(opts.body) : opts.body;
    return api('/org/api' + path + '?' + q, { method: opts.method || 'GET', body });
  }

  // ---- boot -----------------------------------------------------------------------------
  /** Sign-in check, workspace, and who the caller is in the org chart. Writes into the #gate card
      while loading and on failure. Resolves to {me, workspace, who} or null when the page cannot start. */
  async function boot({ gate = $('gate'), what = 'this page' } = {}) {
    try { state.me = await api('/api/users/me/'); }
    catch (e) {
      if (e.status === 401 || e.status === 403) { clear(gate).append(el('a', { href: '/' }, 'Sign in to Plane'), ` to see ${what}.`); }
      else gate.textContent = 'Could not reach Plane: ' + e.message;
      return null;
    }
    try {
      const list = asList(await api('/api/users/me/workspaces/'));
      if (!list[0]) { gate.textContent = 'Your account is not in any workspace yet.'; return null; }
      state.workspaces = list;
      // The workspace named in the address or used last; otherwise the first one that has an org chart.
      let pick = list.find((w) => w.slug === WANTED_WORKSPACE) || null, who = null;
      for (const w of pick ? [] : list) {
        state.workspace = w;
        const mine = await org('/me');
        if (!mine.structure_empty) { pick = w; who = mine; break; }
      }
      state.workspace = pick || list[0];
      try { localStorage.setItem('plane-apps.workspace', state.workspace.slug); } catch {}
      state.who = who || await org('/me');
    } catch (e) {
      gate.textContent = `Could not load ${what}: ${e.message}` + (e.status >= 500 ? ' (is the org-api service running?)' : '');
      return null;
    }
    const who = $('who');
    if (who) who.textContent = `Signed in as ${state.who.name} · ${state.workspace.name} workspace`;
    renderNav();
    return state;
  }

  const NAV = [['tasks', 'Tasks', '/tasks'], ['dashboard', 'Dashboard', '/dashboard'], ['org', 'Org chart', '/org'], ['blank', 'Attendance', '/blank']];
  /** The same header links on every page that uses this file; <nav id="nav" data-here="org"></nav>. */
  function renderNav() {
    const nav = $('nav'); if (!nav) return;
    const here = nav.dataset.here;
    clear(nav).append(el('a', { href: state.workspace ? `/${state.workspace.slug}/` : '/' }, 'Back to Plane'));
    for (const [id, label, href] of NAV) nav.append(el('a', { href, class: id === here ? 'here' : null }, label));
    // Admin: task types, intake templates and settings, for workspace admins and HR.
    if (state.who && (state.who.is_admin || state.who.can_edit_chart)) nav.append(el('a', { href: '/admin', class: here === 'admin' ? 'here' : null }, 'Admin'));
    if (state.workspaces.length > 1) {
      // Someone in several workspaces (companies) chooses which one the page shows.
      const pick = options(el('select', { title: 'Workspace', 'aria-label': 'Workspace' }),
                           state.workspaces.map((w) => ({ value: w.slug, label: w.name })), state.workspace.slug);
      pick.addEventListener('change', () => {
        try { localStorage.setItem('plane-apps.workspace', pick.value); } catch {}
        const q = new URLSearchParams(location.search); q.set('workspace', pick.value);
        location.search = q.toString();
      });
      nav.append(pick);
    }
  }

  // ---- dates ----------------------------------------------------------------------------
  const pad = (n) => String(n).padStart(2, '0');
  const isoDay = (d) => `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
  const parseDay = (s) => { const [y, m, d] = String(s).slice(0, 10).split('-').map(Number); return new Date(y, m - 1, d); };
  const today = () => { const d = new Date(); d.setHours(0, 0, 0, 0); return d; };
  const addDays = (d, n) => { const x = new Date(d); x.setDate(x.getDate() + n); return x; };
  const fmtDay = (s) => s ? parseDay(s).toLocaleDateString(undefined, { day: 'numeric', month: 'short', year: 'numeric' }) : '—';
  const fmtTime = (iso) => iso ? new Date(iso).toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit' }) : '—';
  const fmtDateTime = (iso) => iso ? new Date(iso).toLocaleString(undefined, { day: 'numeric', month: 'short', year: 'numeric', hour: '2-digit', minute: '2-digit' }) : '—';
  const fmtHours = (ms) => { const m = Math.max(0, Math.round(ms / 60000)); return `${Math.floor(m / 60)} h ${pad(m % 60)} min`; };

  // ---- dialogs --------------------------------------------------------------------------
  /** A modal with a title, a body node and buttons. Resolves when it closes.
      dialog({title, body, actions: [{label, primary, danger, run: async (close) => …}]}) */
  function dialog({ title, body, actions = [] }) {
    return new Promise((resolve) => {
      const msg = el('div', 'notice');
      const d = el('dialog', null, el('h2', null, title), body, msg);
      const row = el('div', 'row-actions');
      const close = (value) => { d.close(); d.remove(); resolve(value); };
      for (const a of actions) {
        const b = el('button', { class: a.primary ? 'primary' : a.danger ? 'danger' : null, type: 'button' }, a.label);
        b.addEventListener('click', async () => {
          notice(msg, ''); b.disabled = true;
          try { await a.run(close); } catch (e) { notice(msg, e.message, true); }
          b.disabled = false;
        });
        row.append(b);
      }
      row.append(el('button', { type: 'button', onclick: () => close(null) }, actions.length ? 'Cancel' : 'Close'));
      d.append(row);
      d.addEventListener('cancel', (e) => { e.preventDefault(); close(null); });
      document.body.append(d); d.showModal();
    });
  }
  /** label + control pair for forms: field('Name', input) */
  const field = (label, control, hint) => el('div', null, el('label', null, label), control, hint ? el('div', 'muted', hint) : null);

  return { $, el, clear, esc, asList, options, notice, api, org, boot, state, PARAMS, EMBED, TZ, dialog, field,
           isoDay, parseDay, today, addDays, fmtDay, fmtTime, fmtDateTime, fmtHours };
})();
