// Plane "apps": a Google-style app launcher (the 9-dot button in Plane's top bar) plus the
// "Org chart" and "Dashboard" items in Plane's sidebar, work item templates ("Templates" in a project's settings, and a
// template picker with the template's fields in Plane's "Create new work item" form), Plane's create buttons hidden from a
// person whose role may not create work items or projects (the org chart's "Create tickets", "Create projects"), Plane's workspace settings kept to the instance admin (the
// links to them hidden for everybody else, and their addresses sent back to the workspace's home), and two things on Plane's Members settings page: the disabled
// role select and row menu (Remove, Leave) of an instance admin, and the "Resend invite" button and the expiry of a pending
// invitation (plus the reason on the page an expired invitation link opens, and on /create-workspace once the installation
// has its one workspace, and on the sign-in and sign-up pages why an address goes no further than the email step), and the lines
// from Notion at the top of a Notion work item's description kept read-only. Loaded by the one script tag added to Plane's index.html
// (web/update-index.sh). Each app is one of the custom pages the proxy serves (/org, /tasks, ...);
// it opens inside Plane's page area (an iframe in embed mode) with Plane's sidebar and top bar left
// in place. The open app lives in the URL hash (#app=<id>), so Back/Forward and reload keep it, and
// any navigation Plane makes (its router calls history.pushState) closes it.
//
// How it stays out of Plane's way: it clones Plane's own elements (an icon button in the header, the
// Drafts item in the sidebar) so the additions inherit Plane's styling, re-inserts them whenever
// React re-renders, and never touches Plane's own nodes.
(function () {
  const APPS = [
    { id: 'org', label: 'Org chart', hint: 'Who reports to whom, from you up and down', url: '/org', color: '#6250d6',
      icon: '<rect x="5.5" y="1.5" width="5" height="3.5" rx="1"/><rect x="1" y="11" width="5" height="3.5" rx="1"/><rect x="10" y="11" width="5" height="3.5" rx="1"/><path d="M8 5v3M3.5 11V8h9v3"/>' },
    { id: 'tasks', label: 'Tasks', hint: 'Your work, your team\'s queue, claims and tickets', url: '/tasks', color: '#3f76ff',
      icon: '<rect x="2" y="2" width="12" height="12" rx="2"/><path d="M5 6.25l1.25 1.25L8.5 5.25M5 10.5h6M10 6.5h1"/>' },
    { id: 'dashboard', label: 'Dashboard', hint: 'Work items across your projects: totals, trends and workload', url: '/dashboard', color: '#c2255c',
      icon: '<rect x="1.75" y="1.75" width="5.5" height="5.5" rx="1"/><rect x="8.75" y="1.75" width="5.5" height="3.5" rx="1"/><rect x="8.75" y="6.75" width="5.5" height="7.5" rx="1"/><rect x="1.75" y="8.75" width="5.5" height="5.5" rx="1"/>' },
    { id: 'attendance', label: 'Attendance', hint: 'Surveyors\' hours, from their survey jobs', url: '/blank', color: '#0f8b8d',
      icon: '<path d="M2 13.5h12"/><path d="M3.5 11V7M7 11V4M10.5 11V8.5M14 11V5.5"/>' },
    { id: 'admin', label: 'Admin', hint: 'Task types, intake templates and settings', url: '/admin', color: '#7a5c3e',
      icon: '<circle cx="8" cy="8" r="2.25"/><path d="M8 1.5v2M8 12.5v2M1.5 8h2M12.5 8h2M3.4 3.4l1.4 1.4M11.2 11.2l1.4 1.4M3.4 12.6l1.4-1.4M11.2 4.8l1.4-1.4"/>' },
    { id: 'docs', label: 'Technical docs', hint: 'How the apps are built, every feature and the data model', url: '/docs', color: '#52514e',
      icon: '<path d="M3 2.5h8.5a1.5 1.5 0 0 1 1.5 1.5v9.5H4.5A1.5 1.5 0 0 0 3 15z"/><path d="M3 13.5A1.5 1.5 0 0 1 4.5 12H13"/><path d="M6 6h4M6 8.5h4"/>' },
  ];
  const svg = (inner, size) => '<svg viewBox="0 0 16 16" width="' + size + '" height="' + size + '" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' + inner + '</svg>';
  const GRID_ICON = svg('<circle cx="3" cy="3" r="1.4" fill="currentColor" stroke="none"/><circle cx="8" cy="3" r="1.4" fill="currentColor" stroke="none"/><circle cx="13" cy="3" r="1.4" fill="currentColor" stroke="none"/>'
    + '<circle cx="3" cy="8" r="1.4" fill="currentColor" stroke="none"/><circle cx="8" cy="8" r="1.4" fill="currentColor" stroke="none"/><circle cx="13" cy="8" r="1.4" fill="currentColor" stroke="none"/>'
    + '<circle cx="3" cy="13" r="1.4" fill="currentColor" stroke="none"/><circle cx="8" cy="13" r="1.4" fill="currentColor" stroke="none"/><circle cx="13" cy="13" r="1.4" fill="currentColor" stroke="none"/>', 16);
  const MARK = 'data-custom-org-chart';      // our sidebar items (the value is the app's id: org, dashboard)
  const PANEL = 'data-custom-app-panel';     // the panel holding the app iframe
  const LAUNCH = 'data-custom-app-launcher'; // the 9-dot button
  const POP = 'data-custom-app-popover';     // the launcher popover

  // ---- which workspace, which theme ---------------------------------------------
  // Plane's URLs start with the workspace slug (/<slug>/...). Pass it to the app so a user with
  // several workspaces sees the one they are looking at; non-workspace routes pass nothing.
  // The role (20 = admin) is kept too, when Plane includes it: the Technical docs page uses it to pick its reading view.
  let slugs = null, roles = new Map();
  fetch('/api/users/me/workspaces/', { credentials: 'same-origin' })
    .then((r) => (r.ok ? r.json() : []))
    .then((list) => { const ws = Array.isArray(list) ? list : (list && list.results) || []; slugs = new Set(ws.map((w) => w.slug)); roles = new Map(ws.map((w) => [w.slug, w.role])); })
    .catch(() => { slugs = new Set(); });
  const NOT_WORKSPACES = /^(profile|invitations|create-workspace|onboarding|sign-in|sign-up|accounts|god-mode|spaces|workspace-invitations|m|api|auth)$/;
  function currentSlug() {
    const seg = location.pathname.split('/')[1] || '';
    if (!seg || NOT_WORKSPACES.test(seg)) return null;
    if (slugs && slugs.size && !slugs.has(seg)) return null;
    return seg;
  }
  function theme() {
    const t = document.documentElement.getAttribute('data-theme') || '';
    return /dark/.test(t) ? 'dark' : (/light/.test(t) ? 'light' : '');
  }
  const audienceParam = (app, p) => { const s = currentSlug(); if (app.id === 'docs' && s && roles.get(s) === 20) p.set('audience', 'admin'); };
  function pageUrl(app) {
    const p = new URLSearchParams({ embed: '1' });
    const s = currentSlug(); if (s) p.set('workspace', s);
    const t = theme(); if (t) p.set('theme', t);
    audienceParam(app, p);
    return app.url + '?' + p.toString();
  }
  function standaloneUrl(app) {
    const p = new URLSearchParams(); const s = currentSlug(); if (s) p.set('workspace', s);
    audienceParam(app, p);
    const q = p.toString(); return app.url + (q ? '?' + q : '');
  }

  // ---- the open app: in the URL hash --------------------------------------------
  function appFromHash() {
    if (location.hash === '#org-chart') return APPS[0];  // the hash the first version used
    const m = /^#app=([a-z-]+)$/.exec(location.hash);
    return m ? APPS.find((a) => a.id === m[1]) || null : null;
  }
  const hashFor = (app) => '#app=' + app.id;

  // Plane's layout: <main> holds a column with the top app bar ("desktop-header") and, below it,
  // a flex row that contains the sidebar (#main-sidebar) and, next to it, the page area. The
  // panel goes inside that page area, so the app bar and the sidebar stay visible and usable.
  function contentArea() {
    const sidebar = document.querySelector('#main-sidebar');
    if (sidebar && sidebar.parentElement) {
      const row = sidebar.parentElement;
      const page = [...row.children]
        .filter((c) => c !== sidebar && !c.hasAttribute(PANEL) && !c.contains(sidebar))
        .map((c) => ({ c, r: c.getBoundingClientRect() }))
        .filter((x) => x.r.width > 200 && x.r.height > 100)
        .sort((a, b) => b.r.width * b.r.height - a.r.width * a.r.height)[0];
      if (page) return page.c;
    }
    const main = document.querySelector('main');
    if (!main) return null;
    const col = [...main.children].find((c) => !c.hasAttribute(PANEL));
    if (!col) return null;
    return [...col.children].find((c) => !c.hasAttribute(PANEL) && !/desktop-header/.test(c.className || '') && c.getBoundingClientRect().height > 100) || null;
  }
  let savedTitle = null, shownTitle = null;
  function mount(app) {
    const host = contentArea();
    if (!host) return;
    let panel = host.querySelector(':scope > [' + PANEL + ']');
    if (!panel) {
      document.querySelectorAll('[' + PANEL + ']').forEach((p) => p.remove());  // moved containers
      panel = document.createElement('div');
      panel.setAttribute(PANEL, '1');
      const canvas = getComputedStyle(host).backgroundColor;
      panel.style.cssText = 'position:absolute;inset:0;z-index:30;background:' + (canvas && canvas !== 'rgba(0, 0, 0, 0)' ? canvas : 'var(--color-background-100, #fff)') + ';';
      const frame = document.createElement('iframe');
      frame.style.cssText = 'display:block;width:100%;height:100%;border:0;';
      panel.appendChild(frame);
      if (getComputedStyle(host).position === 'static') host.style.position = 'relative';
      host.appendChild(panel);
    }
    const frame = panel.firstElementChild;
    if (frame.dataset.app !== app.id) { frame.dataset.app = app.id; frame.title = app.label; frame.src = pageUrl(app); }
    if (document.title !== app.label) { if (document.title !== shownTitle) savedTitle = document.title; document.title = app.label; shownTitle = app.label; }
    markActive(app);
  }
  function unmount() {
    const had = document.querySelectorAll('[' + PANEL + ']');
    had.forEach((p) => p.remove());
    if (had.length && document.title === shownTitle && savedTitle) document.title = savedTitle;
    savedTitle = shownTitle = null;
    markActive(null);
  }
  function sync() { const app = appFromHash(); if (app) mount(app); else unmount(); syncTemplates(); }
  function markActive(app) {
    document.querySelectorAll('a[' + MARK + ']').forEach((a) => {
      if (app && a.getAttribute(MARK) === app.id) { a.setAttribute('aria-current', 'page'); a.style.fontWeight = '600'; }
      else { a.removeAttribute('aria-current'); a.style.fontWeight = ''; }
    });
  }
  function open(app) {
    if (appFromHash() !== app) history.pushState(null, '', location.pathname + location.search + hashFor(app));
    sync();
  }

  // Plane's router navigates with pushState/replaceState; wrap them so the panel follows the address.
  for (const fn of ['pushState', 'replaceState']) {
    const orig = history[fn];
    history[fn] = function () { const r = orig.apply(this, arguments); setTimeout(sync, 0); return r; };
  }
  window.addEventListener('popstate', () => setTimeout(sync, 0));
  window.addEventListener('hashchange', () => setTimeout(sync, 0));

  // ---- the 9-dot launcher in Plane's top bar ----------------------------------------
  function headerActions() {
    const header = document.querySelector('.desktop-header');
    if (!header) return null;
    const blocks = header.querySelectorAll(':scope > .desktop-header-actions');
    return blocks.length ? blocks[blocks.length - 1] : null;  // the right-hand group of icon buttons
  }
  function ensureLauncher() {
    const host = headerActions();
    if (!host) return;
    if (host.querySelector(':scope > [' + LAUNCH + ']')) return;
    document.querySelectorAll('[' + LAUNCH + ']').forEach((b) => b.remove());
    const sample = host.querySelector(':scope > button, :scope > a');
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.setAttribute(LAUNCH, '1');
    btn.className = sample ? sample.className : '';
    if (!sample) btn.style.cssText = 'display:inline-flex;align-items:center;justify-content:center;width:28px;height:28px;border-radius:6px;border:0;background:transparent;color:inherit;cursor:pointer;';
    btn.setAttribute('aria-label', 'Apps');
    btn.setAttribute('aria-haspopup', 'menu');
    btn.setAttribute('aria-expanded', 'false');
    btn.title = 'Apps';
    const span = document.createElement('span');
    span.setAttribute('aria-hidden', 'true');
    span.className = sample && sample.firstElementChild && sample.firstElementChild.tagName === 'SPAN' ? sample.firstElementChild.className : 'inline-flex shrink-0 items-center justify-center';
    span.innerHTML = GRID_ICON;
    btn.appendChild(span);
    btn.addEventListener('click', (e) => { e.preventDefault(); e.stopPropagation(); togglePopover(btn); });
    host.insertBefore(btn, host.firstChild);
  }

  let pop = null;
  function onDocClick(e) { if (pop && !pop.contains(e.target) && !e.target.closest('[' + LAUNCH + ']')) closePopover(); }
  function onKey(e) { if (e.key === 'Escape') closePopover(); }
  function closePopover() {
    if (pop) { pop.remove(); pop = null; }
    document.removeEventListener('click', onDocClick, true);
    document.removeEventListener('keydown', onKey, true);
    document.querySelectorAll('[' + LAUNCH + ']').forEach((b) => b.setAttribute('aria-expanded', 'false'));
  }
  function togglePopover(btn) { if (pop) closePopover(); else openPopover(btn); }
  function openPopover(btn) {
    const r = btn.getBoundingClientRect();
    pop = document.createElement('div');
    pop.setAttribute(POP, '1');
    pop.setAttribute('role', 'menu');
    pop.setAttribute('aria-label', 'Apps');
    pop.className = 'rounded-lg border border-subtle bg-surface-1 text-primary shadow-lg';
    pop.style.cssText = 'position:fixed;top:' + Math.round(r.bottom + 6) + 'px;right:' + Math.max(8, Math.round(window.innerWidth - r.right)) + 'px;z-index:60;width:318px;max-width:calc(100vw - 16px);padding:10px;box-sizing:border-box;font-family:inherit;';
    const head = document.createElement('div');
    head.style.cssText = 'display:flex;justify-content:space-between;align-items:baseline;padding:2px 6px 8px;font-size:12px;';
    const title = document.createElement('span'); title.textContent = 'Apps'; title.style.cssText = 'font-weight:600;';
    const sub = document.createElement('span'); sub.textContent = 'Opens inside Plane'; sub.style.cssText = 'opacity:.6;';
    head.append(title, sub);
    pop.appendChild(head);
    const grid = document.createElement('div');
    grid.style.cssText = 'display:grid;grid-template-columns:repeat(3,1fr);gap:4px;';
    const current = appFromHash();
    for (const app of APPS) {
      const a = document.createElement('a');
      a.href = standaloneUrl(app);
      a.setAttribute('role', 'menuitem');
      a.title = app.hint + ' (⌘-click or middle-click for a full page)';
      a.className = 'hover:bg-layer-transparent-hover';
      a.style.cssText = 'display:flex;flex-direction:column;align-items:center;gap:7px;padding:10px 4px 9px;border-radius:8px;text-decoration:none;color:inherit;text-align:center;font-size:12px;line-height:1.2;'
        + (current === app ? 'background:rgba(127,127,127,.14);' : '');
      const badge = document.createElement('span');
      badge.style.cssText = 'display:inline-flex;width:38px;height:38px;border-radius:11px;align-items:center;justify-content:center;background:' + app.color + '1f;color:' + app.color + ';';
      badge.innerHTML = svg(app.icon, 22);
      const label = document.createElement('span'); label.textContent = app.label;
      a.append(badge, label);
      a.addEventListener('click', (e) => {
        if (e.metaKey || e.ctrlKey || e.shiftKey || e.button === 1) return;  // let the browser open a full page
        e.preventDefault(); closePopover(); open(app);
      });
      grid.appendChild(a);
    }
    pop.appendChild(grid);
    document.body.appendChild(pop);
    btn.setAttribute('aria-expanded', 'true');
    setTimeout(() => { document.addEventListener('click', onDocClick, true); document.addEventListener('keydown', onKey, true); }, 0);
    const first = grid.querySelector('a'); if (first) first.focus();
  }

  // ---- the "Org chart" and "Dashboard" sidebar items --------------------------------
  // Each is a clone of Plane's Drafts item, marked with MARK = the app's id, in this order before Drafts.
  const SIDEBAR = ['org', 'dashboard'].map((id) => APPS.find((a) => a.id === id));
  function buildItem(drafts, app) {
    const item = drafts.cloneNode(true);
    item.setAttribute('href', location.pathname + hashFor(app));
    item.setAttribute(MARK, app.id);
    item.removeAttribute('aria-current');
    item.title = app.label;
    const walker = document.createTreeWalker(item, NodeFilter.SHOW_TEXT);
    let node, done = false;
    while ((node = walker.nextNode())) { if (!done && node.nodeValue.trim() === 'Drafts') { node.nodeValue = app.label; done = true; } }
    if (!done) { const span = item.querySelector('span:not(:has(svg))'); if (span) span.textContent = app.label; }
    const old = item.querySelector('svg');
    if (old) {
      const tpl = document.createElement('template'); tpl.innerHTML = svg(app.icon, 16);
      const icon = tpl.content.firstElementChild;
      if (old.getAttribute('class')) icon.setAttribute('class', old.getAttribute('class'));
      if (old.getAttribute('width')) icon.setAttribute('width', old.getAttribute('width'));
      if (old.getAttribute('height')) icon.setAttribute('height', old.getAttribute('height'));
      old.replaceWith(icon);
    }
    item.className = (item.className || '').split(/\s+/).filter((c) => !/active|selected|current/i.test(c)).join(' ');
    item.addEventListener('click', (e) => { e.preventDefault(); e.stopPropagation(); open(app); }, true);
    if (appFromHash() === app) { item.setAttribute('aria-current', 'page'); item.style.fontWeight = '600'; }
    return item;
  }
  // Plane renders more than one sidebar (narrow and wide); give each one the items, directly
  // before Drafts, and move them back there if React re-renders the list around them. Placed from
  // the last one back, each before the next, so a list already in order is left untouched.
  function ensureFor(drafts) {
    const wrapper = drafts.parentElement;
    if (!wrapper) return;
    const single = wrapper.children.length === 1 && !!wrapper.parentElement;
    const container = single ? wrapper.parentElement : wrapper;
    let next = single ? wrapper : drafts;
    for (const app of [...SIDEBAR].reverse()) {
      let ours = [...container.children].find((c) => c.getAttribute(MARK) === app.id);
      if (!ours) {
        const item = buildItem(drafts, app);
        if (single) { ours = wrapper.cloneNode(false); ours.setAttribute(MARK, app.id); ours.appendChild(item); }
        else ours = item;
      }
      if (ours.nextElementSibling !== next) container.insertBefore(ours, next);
      next = ours;
    }
  }

  // ---- Workspace settings: the instance admin's alone ----------------------------------
  // Only the instance admin opens Plane's workspace settings (/<slug>/settings/: General, Members, Billing &
  // Plans, Exports, Webhooks); org-api refuses the changes those pages make for anybody else (org/wssettings.py).
  // So that nobody else is offered the way in, every link to those pages (the "Settings" and "Invite members"
  // buttons of the workspace menu, the items of the settings menu) is hidden for them, and an address of one of
  // those pages opened anyway (typed, bookmarked, Plane's command palette) goes to the workspace's home, where
  // the reason is shown. Until org-api has answered the links stay hidden; if it cannot be reached they are
  // shown again (the changes still go through org-api). Project settings (/<slug>/settings/projects/...) and
  // the profile settings (/settings/profile/..., which /<slug>/settings/account/ forwards to) are not
  // workspace settings and stay as they are.
  const WS_SETTINGS = /^\/([^/]+)\/settings(?:\/(?:members|billing|exports|webhooks)(?:\/[^/]+)?)?\/?$/;
  const WS_SETTINGS_HIDDEN = 'data-instance-admin-only';
  const WS_SETTINGS_REFUSED = 'Only the instance admin can open the workspace settings.';
  const settingsAccess = new Map();   // slug -> true (the viewer is the instance admin), false, or null while org-api is asked
  let leavingSettings = false;
  function canOpenSettings(slug) {
    if (!settingsAccess.has(slug)) {
      settingsAccess.set(slug, null);
      fetch('/org/api/workspace-settings/access?workspace=' + encodeURIComponent(slug), { credentials: 'same-origin' })
        .then((r) => (r.ok ? r.json() : Promise.reject(r)))
        .then((d) => { settingsAccess.set(slug, !!d.instance_admin); guardSettings(); })
        .catch(() => { settingsAccess.set(slug, true); guardSettings(); });
    }
    return settingsAccess.get(slug);
  }
  function guardSettings() {
    const slug = currentSlug();
    const allowed = slug ? canOpenSettings(slug) : true;
    for (const a of document.querySelectorAll('a[href*="/settings"]')) {
      let path = '';
      try { const u = new URL(a.href, location.href); if (u.origin === location.origin) path = u.pathname; } catch (e) { /* not a link of this site */ }
      const hide = WS_SETTINGS.test(path) && allowed !== true;
      if (hide && !a.hasAttribute(WS_SETTINGS_HIDDEN)) {
        a.setAttribute(WS_SETTINGS_HIDDEN, '');
        a.style.setProperty('display', 'none', 'important');
      } else if (!hide && a.hasAttribute(WS_SETTINGS_HIDDEN)) {
        a.removeAttribute(WS_SETTINGS_HIDDEN);
        a.style.removeProperty('display');
      }
    }
    const here = WS_SETTINGS.exec(location.pathname);
    if (here && allowed === false && !leavingSettings) {
      leavingSettings = true;
      try { sessionStorage.setItem(RESEND_FLASH, JSON.stringify({ text: WS_SETTINGS_REFUSED, ok: false })); } catch (e) { /* no storage: the reason is not shown */ }
      location.replace('/' + here[1] + '/');
    }
  }

  // ---- the instance admin on Plane's Members settings page -----------------------------
  // Nobody else changes the workspace role of an instance admin, an instance admin cannot be removed
  // from a workspace and cannot leave it: org-api refuses the three requests (org/members.py). So
  // that nobody is offered a choice that is then refused, on /<slug>/settings/members/ the role
  // select of such a member is always disabled and the row menu (the three dots Plane shows on
  // hover; its one item is "Remove", or "Leave" on the viewer's own row) is not shown at all. org-api says who they are (GET /org/api/members/protected). A
  // member's row is the <tr> that holds the link to their profile (/<slug>/profile/<user id>); the
  // role select is the element in it with aria-haspopup="listbox", the row menu's button the one
  // with aria-haspopup="menu".
  const MEMBERS_PAGE = /^\/([^/]+)\/settings\/members\/?$/;
  const ROLE_LOCK = 'data-instance-admin-role';
  const ROLE_LOCK_TITLE = "The instance admin's role cannot be changed";
  const MENU_LOCK = 'data-instance-admin-actions';
  let lockedFor = null;             // the workspace slug the list below was read for
  let lockedUsers = [];             // user ids whose role select and row menu are disabled
  let lockedSelects = new Map();    // the controls disabled so far -> the element carrying their tooltip
  function loadLockedUsers(slug) {
    lockedFor = slug;
    fetch('/org/api/members/protected?workspace=' + encodeURIComponent(slug), { credentials: 'same-origin' })
      .then((r) => (r.ok ? r.json() : { members: [] }))
      .then((d) => {
        if (lockedFor !== slug) return;
        lockedUsers = (d.members || []).map((m) => String(m.user_id));
        lockRoles();
      })
      .catch(() => { /* org-api is not reachable: the server still refuses the change */ });
  }
  function lockRoles() {
    const page = MEMBERS_PAGE.exec(location.pathname);
    if (!page) { lockedFor = null; lockedUsers = []; }
    else if (lockedFor !== page[1]) { lockedUsers = []; loadLockedUsers(page[1]); }
    if (!lockedUsers.length && !lockedSelects.size) return;   // nothing to disable, nothing to undo: every other page
    const keep = new Map();                                    // disabled control -> the element that carries its tooltip
    for (const id of lockedUsers) {
      for (const link of document.querySelectorAll('a[href*="/profile/' + id + '"]')) {
        const row = link.closest('tr');
        if (!row) continue;
        // The role select (not on their own row, nor for a viewer who is not an admin: Plane shows plain
        // text there) and the row menu, whose one item is "Remove", or "Leave" on the viewer's own row.
        for (const [control, mark] of [
          [row.querySelector('[aria-haspopup="listbox"]'), ROLE_LOCK],
          [row.querySelector('[aria-haspopup="menu"]') || (link.closest('td') || row).querySelector('button'), MENU_LOCK]]) {
          if (!control) continue;
          const holder = mark === ROLE_LOCK ? control.closest('td') : null;
          keep.set(control, holder);
          if (control.hasAttribute(mark)) continue;
          control.setAttribute(mark, '');
          control.setAttribute('inert', '');
          control.setAttribute('aria-disabled', 'true');
          control.setAttribute('data-disabled', '');
          if ('disabled' in control) control.disabled = true;
          if (holder) holder.title = ROLE_LOCK_TITLE;
          if (mark === MENU_LOCK) control.style.setProperty('display', 'none', 'important');   // nothing appears on hover
        }
      }
    }
    for (const [control, holder] of lockedSelects) {   // no longer an instance admin's control here (the page was left, the row re-rendered)
      if (keep.has(control)) continue;
      if (control.hasAttribute(MENU_LOCK)) control.style.removeProperty('display');
      for (const name of [ROLE_LOCK, MENU_LOCK, 'inert', 'aria-disabled', 'data-disabled']) control.removeAttribute(name);
      if ('disabled' in control) control.disabled = false;
      if (holder && holder.title === ROLE_LOCK_TITLE) holder.removeAttribute('title');
    }
    lockedSelects = keep;
  }

  // ---- Plane's Members settings page: "Resend invite" on a pending invitation ---------------
  // Plane can invite somebody and withdraw an invitation, not send one again. A pending
  // invitation's row is the one holding an <h4> with the invited address (members are in <tr>s,
  // invitations are not) and a role select. The button is added at the end of the row's right-hand
  // group (badge, role, more actions) and shown first in it (order:-1), so React's own children
  // keep their places. A click asks org-api (POST /org/api/invitations/resend), which
  // withdraws the invitation and sends a new one through Plane. Plane's page would still hold the
  // old one (its "Copy link" and "Remove" would point at nothing), so the page is reloaded and the
  // outcome is shown after the reload.
  // Invitations are valid for 7 days (org/invitations.py). Next to the button the row says "Expired"
  // or "Expires in N days", from GET /org/api/invitations, read once per workspace and again when
  // a row shows an address the list does not have (somebody was just invited).
  const RESEND = 'data-resend-invite';
  const RESEND_LABEL = 'Resend invite';
  const RESEND_TITLE = 'Sends the invitation email again, with a new link valid for 7 days. The link in the earlier email stops working.';
  const EXPIRY = 'data-invite-expiry';
  const RESEND_FLASH = 'northwind.resend-invite';
  const EMAIL = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;
  let shown = null;                 // the notice on screen; inject() puts it back when React's first render drops it
  function notice(text, ok, stay) {
    if (shown) shown.remove();
    const box = shown = document.createElement('div');
    const close = () => { if (shown === box) shown = null; box.remove(); };
    box.setAttribute('role', ok ? 'status' : 'alert');
    box.setAttribute('data-custom-notice', ok ? 'ok' : 'error');
    box.textContent = text;
    box.title = 'Click to dismiss';
    box.style.cssText = 'position:fixed;right:16px;bottom:16px;z-index:1000;max-width:420px;padding:12px 14px;border-radius:8px;cursor:pointer;'
      + 'font:13px/1.45 inherit;color:#fff;background:#1b1f24;box-shadow:0 6px 24px rgba(0,0,0,.28);border-left:4px solid ' + (ok ? '#1baf7a' : '#d03b3b') + ';';
    box.addEventListener('click', close);
    document.body.appendChild(box);
    if (!stay) setTimeout(close, ok ? 8000 : 15000);
  }
  function showFlash() {
    let flash = null;
    try { flash = JSON.parse(sessionStorage.getItem(RESEND_FLASH)); sessionStorage.removeItem(RESEND_FLASH); } catch (e) { /* no storage: nothing to show */ }
    if (flash && flash.text) notice(flash.text, !!flash.ok);
  }
  function resendInvite(slug, email, btn) {
    const again = () => { btn.disabled = false; btn.textContent = RESEND_LABEL; btn.style.opacity = ''; };
    btn.disabled = true; btn.textContent = 'Sending…'; btn.style.opacity = '.6';
    fetch('/org/api/invitations/resend?workspace=' + encodeURIComponent(slug), {
      method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ email }),
    })
      .then((r) => r.json().catch(() => ({})).then((d) => ({ ok: r.ok, status: r.status, d: d || {} })))
      .then(({ ok, status, d }) => {
        const text = ok ? (d.message || 'A new invitation was sent to ' + email + '.') : (d.error || 'The invitation to ' + email + ' was not sent again (HTTP ' + status + ').');
        // Reload whenever the list on this page is no longer what the server has.
        if (ok || d.error_code === 'INVITATION_WITHDRAWN_NOT_SENT' || d.error_code === 'INVITATION_NOT_FOUND') {
          try { sessionStorage.setItem(RESEND_FLASH, JSON.stringify({ text, ok })); } catch (e) { /* shown now instead */ notice(text, ok); }
          location.reload();
        } else { notice(text, false); again(); }
      })
      .catch(() => { notice('The invitation to ' + email + ' was not sent again: the server did not answer.', false); again(); });
  }
  let invitesFor = null;            // the workspace slug the list below was read for
  let invites = new Map();          // invited address -> {sent_at, expires_at, expired}
  let invitesAsked = new Set();     // addresses on screen when the list was last asked for
  let invitesLoading = false;
  function loadInvites(slug, emails) {
    if (invitesFor !== slug) { invites = new Map(); invitesAsked = new Set(); }
    invitesFor = slug; invitesLoading = true;
    emails.forEach((e) => invitesAsked.add(e));
    fetch('/org/api/invitations?workspace=' + encodeURIComponent(slug), { credentials: 'same-origin' })
      .then((r) => (r.ok ? r.json() : null))
      .then((d) => { if (d && invitesFor === slug) invites = new Map((d.invitations || []).map((i) => [String(i.email).toLowerCase(), i])); })
      .catch(() => { /* no expiry shown; the server still refuses an expired invitation */ })
      .then(() => { invitesLoading = false; if (invitesFor === slug) resendButtons(); });
  }
  function expiryText(inv) {
    const left = new Date(inv.expires_at).getTime() - Date.now();
    if (inv.expired || !(left > 0)) return 'Expired';
    const hours = Math.ceil(left / 3600000);
    if (hours <= 24) return 'Expires in ' + hours + (hours === 1 ? ' hour' : ' hours');
    return 'Expires in ' + Math.ceil(left / 86400000) + ' days';
  }
  const when = (iso) => new Date(iso).toLocaleString(undefined, { day: 'numeric', month: 'short', year: 'numeric', hour: '2-digit', minute: '2-digit' });
  function resendButtons() {
    const page = MEMBERS_PAGE.exec(location.pathname);
    if (!page) return;
    const seen = [];
    for (const h of document.querySelectorAll('h4')) {
      if (h.closest('tr') || !EMAIL.test(h.textContent.trim())) continue;
      const left = h.parentElement && h.parentElement.parentElement;
      const row = left && left.parentElement;
      const group = row && row.lastElementChild;
      if (!group || group === left || !group.querySelector('[aria-haspopup="listbox"]')) continue;
      const email = h.textContent.trim().toLowerCase();
      seen.push(email);
      if (!group.querySelector('[' + RESEND + ']')) {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.setAttribute(RESEND, '');
        btn.textContent = RESEND_LABEL;
        btn.title = RESEND_TITLE;
        btn.style.cssText = 'order:-1;font:inherit;white-space:nowrap;padding:2px 8px;border-radius:4px;cursor:pointer;color:inherit;background:transparent;'
          + 'border:1px solid color-mix(in srgb, currentColor 30%, transparent);';
        btn.addEventListener('click', (e) => {
          e.preventDefault(); e.stopPropagation();
          resendInvite(page[1], h.textContent.trim(), btn);    // the address the row shows now
        });
        group.appendChild(btn);
      }
      const inv = invitesFor === page[1] ? invites.get(email) : null;
      let label = group.querySelector('[' + EXPIRY + ']');
      if (!inv) { if (label) label.remove(); continue; }
      const text = expiryText(inv);
      if (!label) {
        label = document.createElement('span');
        label.setAttribute(EXPIRY, '');
        label.style.cssText = 'order:-2;white-space:nowrap;';
        group.appendChild(label);
      }
      if (label.textContent !== text) {                       // only when it changes: writing it is a DOM change too
        const over = text === 'Expired';
        label.textContent = text;
        label.setAttribute(EXPIRY, over ? 'expired' : 'valid');
        label.style.color = over ? '#d03b3b' : '';
        label.style.fontWeight = over ? '600' : '';
        label.style.opacity = over ? '' : '.7';
        label.title = 'Sent ' + when(inv.sent_at) + '. ' + (over ? 'Expired ' : 'Valid until ') + when(inv.expires_at)
          + (over ? '; it can no longer be accepted. Resend invite sends a new one.' : '.');
      }
    }
    if (seen.length && !invitesLoading && (invitesFor !== page[1] || seen.some((e) => !invites.has(e) && !invitesAsked.has(e)))) loadInvites(page[1], seen);
  }

  // ---- the page an invitation link opens (/workspace-invitations/?invitation_id=&slug=&token=) ----
  // For an expired invitation Plane's page only says "This invitation link is not active anymore."
  // (org-api answers its request with 410). Ask the same question and show the reason it gives.
  const INVITE_LINK = /^\/workspace-invitations\/?$/;
  let linkChecked = null;
  function expiredLink() {
    if (!INVITE_LINK.test(location.pathname) || linkChecked === location.search) return;
    linkChecked = location.search;
    const q = new URLSearchParams(location.search);
    const id = q.get('invitation_id'), slug = q.get('slug');
    if (!id || !slug) return;
    fetch('/api/workspaces/' + encodeURIComponent(slug) + '/invitations/' + encodeURIComponent(id) + '/join/', { credentials: 'same-origin' })
      .then((r) => (r.status === 410 ? r.json() : null))
      .then((d) => { if (d && d.error_code === 'INVITATION_EXPIRED' && d.error) notice(d.error, false, true); })
      .catch(() => { /* Plane's own message stays */ });
  }

  // ---- Plane's /create-workspace page: why there is no form ----------------------------------
  // Workspaces are created in God mode only, and an installation holds one (org/workspaces.py).
  // Plane's own pages take their "Create workspace" entries away and this page shows Plane's
  // "disabled" card, whose text names the instance admin: the right reason. At the limit, when God
  // mode creates none either, the notice adds that reason, from GET /org/api/workspaces/limit.
  // It goes again when the person leaves the page.
  const CREATE_WORKSPACE = /^\/create-workspace\/?$/;
  let limitNotice = null;           // the notice this page put up, or true while the answer is awaited
  function workspaceLimit() {
    if (!CREATE_WORKSPACE.test(location.pathname)) {
      if (limitNotice && limitNotice !== true && shown === limitNotice) { shown.remove(); shown = null; }
      limitNotice = null;
      return;
    }
    if (limitNotice) return;
    limitNotice = true;
    fetch('/org/api/workspaces/limit', { credentials: 'same-origin' })
      .then((r) => (r.ok ? r.json() : null))
      .then((d) => {
        if (!d || !d.reached || !d.message || !CREATE_WORKSPACE.test(location.pathname)) return;
        notice(d.message, false, true);
        limitNotice = shown;
      })
      .catch(() => { /* Plane's own card stays */ });
  }

  // ---- Plane's sign-in and sign-up pages: why an address goes no further ---------------------
  // Once the installation has its workspace, an address gets past the email step only when it is
  // in a workspace or was invited to one (org/signup.py): otherwise POST /auth/email-check/ is
  // refused with Plane's "sign-up disabled" error code, so Plane's page stays on the email step
  // and shows its banner, "Sign up disabled. Please contact your administrator.". The reason (not
  // invited, the invitation expired, not a member, removed) is in the answer's `error`, which
  // Plane's page drops. This listens to that one request, changing nothing in it, and writes the
  // reason into Plane's banner in place of its sentence; until the banner is on the page, and if
  // it never is, the reason shows as a notice at the bottom right. The next answer to an email
  // step, or leaving the page, ends it.
  const EMAIL_CHECK = /\/auth\/email-check\/?(\?|$)/;
  const PLANE_BANNER = /^\s*Sign up disabled\. Please contact your administrator\.\s*$/;
  let signupReason = null;          // {text, path, notice}: the refusal on screen
  function endSignupReason() {
    if (signupReason && signupReason.notice && shown === signupReason.notice) { shown.remove(); shown = null; }
    signupReason = null;
  }
  function emailCheckAnswered(status, text) {
    let d = null;
    try { d = JSON.parse(text); } catch (e) { /* not JSON: Plane's page deals with it */ }
    endSignupReason();
    if (status !== 400 || !d || !d.reason_code || !d.error) return;
    notice(d.error, false, true);
    signupReason = { text: d.error, path: location.pathname, notice: shown };
    signupBanner();
  }
  function signupBanner() {
    if (!signupReason) return;
    if (location.pathname !== signupReason.path) { endSignupReason(); return; }
    const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    for (let node = walker.nextNode(); node; node = walker.nextNode()) {
      if (!PLANE_BANNER.test(node.nodeValue)) continue;
      node.nodeValue = signupReason.text;          // the same text node, so React still owns and removes it
      if (signupReason.notice && shown === signupReason.notice) { shown.remove(); shown = null; }
      signupReason.notice = null;
      return;
    }
  }
  function watchEmailCheck() {
    const open = XMLHttpRequest.prototype.open;
    XMLHttpRequest.prototype.open = function (method, url) {
      if (EMAIL_CHECK.test(String(url))) {
        this.addEventListener('load', () => {
          let text = '';
          try { text = this.responseType === '' || this.responseType === 'text' ? this.responseText : JSON.stringify(this.response); } catch (e) { /* unreadable: no notice */ }
          emailCheckAnswered(this.status, text);
        });
      }
      return open.apply(this, arguments);
    };
  }

  // ---- Work item templates: "Templates" in Plane's project settings ---------------------------
  // Plane Community Edition has no work item templates. org-api keeps them (org/templates.py) and
  // static/worktemplates.html manages them. This adds "Templates" to the "Work structure" group of a
  // project's settings menu (a clone of Plane's Estimates item, placed after the group's last item)
  // and, while the address ends in #templates, shows that page over the settings page area, the way an
  // app opens over a page. Plane has no route for it (a path Plane does not know is a full-page 404),
  // so the item keeps the settings page that is open and only adds the hash. While it is open the item
  // is the menu's current page (aria-current, which is what Plane's menu styles) and Plane's own
  // current item loses that mark; it gets it back when Templates closes on the same page.
  const PROJECT_SETTINGS = /^\/([^/]+)\/settings\/projects\/([0-9a-fA-F-]{36})(?:\/|$)/;
  const TPL_ITEM = 'data-custom-templates-item';
  const TPL_PANEL = 'data-custom-templates-panel';
  const TPL_HASH = '#templates';
  const TPL_ICON = '<rect x="2.25" y="1.75" width="11.5" height="12.5" rx="1.5"/><path d="M5 5.25h6M5 8h6M5 10.75h3.5"/>';
  let tplTaken = null;              // {a, path}: Plane's current menu link while Templates is open
  const settingsProject = () => { const m = PROJECT_SETTINGS.exec(location.pathname); return m ? { slug: m[1], project: m[2] } : null; };
  function templatesItem() {
    if (!settingsProject()) { document.querySelectorAll('[' + TPL_ITEM + ']').forEach((n) => n.remove()); return; }
    const anchor = ['estimates', 'labels', 'states'].map((k) => document.querySelector('[role="toolbar"] a[href$="/' + k + '/"]')).find(Boolean);
    const proto = anchor && anchor.parentElement;
    const toolbar = proto && proto.parentElement;
    if (!toolbar || toolbar.getAttribute('role') !== 'toolbar') return;
    let item = toolbar.querySelector(':scope > [' + TPL_ITEM + ']');
    if (!item) {
      document.querySelectorAll('[' + TPL_ITEM + ']').forEach((n) => n.remove());
      item = proto.cloneNode(true);
      item.setAttribute(TPL_ITEM, '1');
      const a = item.querySelector('a');
      a.removeAttribute('aria-current');
      a.setAttribute('tabindex', '0');
      const walker = document.createTreeWalker(a, NodeFilter.SHOW_TEXT);
      for (let node = walker.nextNode(); node; node = walker.nextNode()) if (node.nodeValue.trim()) { node.nodeValue = 'Templates'; break; }
      const old = a.querySelector('svg');
      if (old) {
        const tpl = document.createElement('template'); tpl.innerHTML = svg(TPL_ICON, 16);
        const icon = tpl.content.firstElementChild;
        for (const k of ['class', 'width', 'height']) if (old.getAttribute(k)) icon.setAttribute(k, old.getAttribute(k));
        old.replaceWith(icon);
      }
      a.addEventListener('click', (e) => {
        e.preventDefault(); e.stopPropagation();
        if (location.hash !== TPL_HASH) history.pushState(null, '', location.pathname + location.search + TPL_HASH);
        syncTemplates();
      }, true);
    }
    if (toolbar.lastElementChild !== item) toolbar.appendChild(item);
    const link = item.querySelector('a'), href = location.pathname + TPL_HASH;
    if (link.getAttribute('href') !== href) link.setAttribute('href', href);
  }
  // Plane's settings layout: the menu column and, to its right, the page area.
  function settingsArea(from) {
    for (let n = from; n && n.parentElement && n !== document.body; n = n.parentElement) {
      const r = n.getBoundingClientRect();
      const area = [...n.parentElement.children].find((c) => {
        if (c === n || c.hasAttribute(TPL_PANEL)) return false;
        const s = c.getBoundingClientRect();
        return s.left >= r.right - 4 && s.width > 300 && s.height > 200;
      });
      if (area) return area;
    }
    return null;
  }
  function syncTemplates() {
    const here = settingsProject();
    if (!here || location.hash !== TPL_HASH) {
      document.querySelectorAll('[' + TPL_PANEL + ']').forEach((p) => p.remove());
      const ours = document.querySelector('[' + TPL_ITEM + '] a');
      if (ours) ours.removeAttribute('aria-current');
      if (tplTaken) { if (tplTaken.a.isConnected && tplTaken.path === location.pathname) tplTaken.a.setAttribute('aria-current', 'page'); tplTaken = null; }
      return;
    }
    const item = document.querySelector('[' + TPL_ITEM + ']');
    const host = item && settingsArea(item.parentElement);
    if (!host) return;
    let panel = host.querySelector(':scope > [' + TPL_PANEL + ']');
    if (!panel) {
      document.querySelectorAll('[' + TPL_PANEL + ']').forEach((p) => p.remove());
      panel = document.createElement('div');
      panel.setAttribute(TPL_PANEL, '1');
      const canvas = getComputedStyle(host).backgroundColor;
      panel.style.cssText = 'position:absolute;inset:0;z-index:30;background:' + (canvas && canvas !== 'rgba(0, 0, 0, 0)' ? canvas : 'var(--color-background-100, #fff)') + ';';
      const frame = document.createElement('iframe');
      frame.title = 'Templates';
      frame.style.cssText = 'display:block;width:100%;height:100%;border:0;';
      panel.appendChild(frame);
      if (getComputedStyle(host).position === 'static') host.style.position = 'relative';
      host.appendChild(panel);
    }
    const p = new URLSearchParams({ embed: '1', workspace: here.slug, project: here.project });
    const t = theme(); if (t) p.set('theme', t);
    const src = '/templates?' + p.toString();
    if (panel.firstElementChild.getAttribute('src') !== src) panel.firstElementChild.setAttribute('src', src);
    const ours = item.querySelector('a');
    if (ours.getAttribute('aria-current') !== 'page') ours.setAttribute('aria-current', 'page');
    document.querySelectorAll('[role="toolbar"] a[aria-current="page"]').forEach((a) => {
      if (a === ours) return;
      a.removeAttribute('aria-current');
      tplTaken = { a, path: location.pathname };
    });
  }

  // ---- Work item templates in Plane's "Create new work item" form ------------------------------
  // When the project has templates, a "Template" row goes into Plane's create form, between the title
  // and the description: a picker (the project's default template already chosen) and the template's
  // fields, required ones marked *. Choosing a template fills the form as a person would: the title,
  // the description, the state, the priority, the labels and the assignees. It goes through Plane's own
  // form (react-hook-form): each property of the form is a Controller named after Plane's field (name,
  // description_html, state_id, priority, label_ids, assignee_ids), found in React's tree under the
  // <form>, and the value is handed to the control that Controller renders, as a pick in its dropdown
  // would. The description is Plane's editor (Tiptap, reachable from its DOM node). While the fields are
  // typed, their values are kept at the top of the description, "Template: <name>" and one
  // "Label: value" line per field, so whatever saves the form saves them. Save is held back, with the
  // reason under the field, while a required field is empty (a draft may be saved without them). On an
  // automatic pick (the default template, and again after "Create more"), a property the person
  // already set is left alone; a pick in the picker sets every property the template sets. A template
  // with an assignee rule ("only the holder of a role of the org chart", from org-api) assigns that
  // holder, and Save is held back while the work item has no assignee (when one is required) or
  // somebody else assigned. The same rules are checked by org-api for every new work item
  // (org/templates.py), so a quick add or an API call without the fields or with the wrong assignee is
  // refused too; the forms that create a work item elsewhere (Plane's update form, a draft's) are left
  // as they are.
  const TPL_BAR = 'data-custom-template-bar';
  const TPL_REFUSED = 'TEMPLATE_FIELDS_REQUIRED';
  const tplForms = new WeakMap();   // Plane's <form> -> what this script knows about it
  const tplCache = new Map();       // "<slug>/<project id>" -> {at, promise}: the project's templates, 30 s
  function templatesFor(slug, project) {
    const key = slug + '/' + project, hit = tplCache.get(key);
    if (hit && Date.now() - hit.at < 30000) return hit.promise;
    const promise = fetch('/org/api/templates?' + new URLSearchParams({ workspace: slug, project }), { credentials: 'same-origin' })
      .then((r) => r.json().catch(() => ({})).then((d) => (r.ok ? d : { templates: [], error: (d && d.error) || 'HTTP ' + r.status })))
      .catch((e) => ({ templates: [], error: String(e) }));
    tplCache.set(key, { at: Date.now(), promise });
    return promise;
  }
  // React keeps two copies of each component (the one on screen and the one being prepared); the one
  // on screen has the props React last gave the DOM node.
  function currentFiber(node) {
    const keys = Object.keys(node);
    const fk = keys.find((k) => k.startsWith('__reactFiber$')), pk = keys.find((k) => k.startsWith('__reactProps$'));
    const f = fk ? node[fk] : null;
    if (!f) return null;
    return f.alternate && pk && f.memoizedProps !== node[pk] && f.alternate.memoizedProps === node[pk] ? f.alternate : f;
  }
  const isController = (p) => p && typeof p === 'object' && typeof p.name === 'string' && p.control && typeof p.render === 'function';
  function controllers(form) {
    const out = {}, root = currentFiber(form);
    const stack = root ? [root.child] : [];
    for (let i = 0; stack.length && i < 50000; i++) {
      const n = stack.pop(); if (!n) continue;
      if (isController(n.memoizedProps) && !(n.memoizedProps.name in out)) out[n.memoizedProps.name] = n;
      stack.push(n.sibling, n.child);
    }
    return out;
  }
  // Plane's work item form is the component above the <form> that takes onSubmit and the "Create more"
  // switch; its `data` has an id when it updates a work item, and `isDraft` when it makes a draft.
  function formMeta(form) {
    for (let n = currentFiber(form), i = 0; n && i < 60; n = n.return, i++) {
      const p = n.memoizedProps;
      if (p && typeof p === 'object' && 'onCreateMoreToggleChange' in p && 'onSubmit' in p) return { update: !!(p.data && p.data.id), draft: !!p.isDraft };
    }
    return null;
  }
  function setField(form, name, value) {
    const c = controllers(form)[name];
    const queue = c ? [c.child] : [];
    for (let i = 0; queue.length && i < 3000; i++) {
      const n = queue.shift(); if (!n) continue;
      const p = n.memoizedProps;
      if (p && typeof p === 'object' && typeof p.onChange === 'function') { p.onChange(value); return true; }
      queue.push(n.child, n.sibling);
    }
    return false;
  }
  const editorOf = (form) => { const pm = form.querySelector('#issue-modal-editor .ProseMirror') || form.querySelector('.ProseMirror'); return pm && pm.editor ? pm.editor : null; };
  const escHtml = (s) => String(s).replace(/[&<>"]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
  const inert = () => document.implementation.createHTMLDocument('').body;   // parses HTML without loading anything
  const textOf = (html) => { const b = inert(); b.innerHTML = html || ''; return b.textContent.replace(/ /g, ' ').trim(); };
  const sameText = (a, b) => textOf(a).replace(/\s+/g, ' ') === textOf(b).replace(/\s+/g, ' ');
  function blockHtml(t, values) {
    return '<p><strong>Template:</strong> ' + escHtml(t.name) + '</p>'
      + t.fields.map((f) => '<p><strong>' + escHtml(f.label) + ':</strong> ' + escHtml((values[f.key] || '').trim()) + '</p>').join('');
  }
  // The description without the lines at its top that are "Template:" or one of these labels.
  function withoutBlock(html, labels) {
    const box = inert(); box.innerHTML = html || '';
    const known = new Set(['template', ...labels.map((l) => l.toLowerCase())]);
    while (box.firstElementChild && box.firstElementChild.tagName === 'P') {
      const text = box.firstElementChild.textContent.replace(/ /g, ' '), i = text.indexOf(':');
      if (i < 0 || !known.has(text.slice(0, i).trim().toLowerCase())) break;
      box.firstElementChild.remove();
    }
    return box.innerHTML;
  }
  function titleFor(t, values) {
    return (t.title || '').replace(/\{([^{}]+)\}/g, (m, label) => {
      const f = t.fields.find((x) => x.label.toLowerCase() === label.trim().toLowerCase());
      const v = f && (values[f.key] || '').trim();
      return v || m;
    });
  }
  function retitle(form, st) {
    const cur = (st.control._formValues || {}).name || '';
    if (cur && cur !== st.autoTitle) return;          // the person wrote a title of their own
    const next = st.template && st.template.title ? titleFor(st.template, st.values).slice(0, 255) : '';
    if (next !== cur) setField(form, 'name', { target: { value: next } });
    st.autoTitle = next || null;
  }
  // Writes the template's lines at the top of the description (the previous template's lines are taken away first).
  function rewriteDescription(form, st, oldLabels, body) {
    const ed = editorOf(form);
    if (!ed) return;
    const t = st.template;
    const rest = body !== undefined ? body : withoutBlock(ed.getHTML(), oldLabels || (t ? t.fields.map((f) => f.label) : []));
    const html = (t ? blockHtml(t, st.values) : '') + rest;
    ed.commands.setContent(textOf(html) ? html : '<p></p>', { emitUpdate: true });
  }
  function applyTemplate(form, st, t, picked) {
    const prev = st.template, v = st.control._formValues || {}, ed = editorOf(form);
    const carry = {};                                  // a value typed for a field of the same name is kept
    if (prev) for (const f of prev.fields) if ((st.values[f.key] || '').trim()) carry[f.label.toLowerCase()] = st.values[f.key];
    st.values = {};
    if (t) for (const f of t.fields) if (carry[f.label.toLowerCase()]) st.values[f.key] = carry[f.label.toLowerCase()];
    let body = ed ? withoutBlock(ed.getHTML(), prev ? prev.fields.map((f) => f.label) : []) : '';
    const untouched = !textOf(body) || (prev && prev.description_html && sameText(body, prev.description_html));
    if (untouched) body = t && t.description_html ? t.description_html : '';
    st.template = t;
    rewriteDescription(form, st, null, body);
    retitle(form, st);
    if (t) {
      // Only what the project still has: a state, label or member removed in Plane after the template was saved is skipped.
      const o = st.data.options || {}, has = (list, id) => (list || []).some((x) => x.id === id);
      const def = (o.states || []).find((s) => s.is_default);
      const state = has(o.states, t.state_id) ? t.state_id : null;
      const labels = t.label_ids.filter((id) => has(o.labels, id)), people = t.assignee_ids.filter((id) => has(o.people, id));
      if (state && (picked || !v.state_id || (def && v.state_id === def.id))) setField(form, 'state_id', state);
      if (t.priority && (picked || !v.priority || v.priority === 'none')) setField(form, 'priority', t.priority);
      if (labels.length && (picked || !(v.label_ids || []).length)) setField(form, 'label_ids', labels);
      if (people.length && (picked || !(v.assignee_ids || []).length)) setField(form, 'assignee_ids', people);
      if (t.assignee_allowed) {        // only the holder of a role: assign them, unless the assignees already fit
        const now = (st.control._formValues || {}).assignee_ids || [], ok = t.assignee_allowed;
        const fits = now.length && now.every((id) => ok.includes(id));
        if (picked || !fits) setField(form, 'assignee_ids', ok.length === 1 ? [ok[0]] : now.filter((id) => ok.includes(id)));
      }
    }
    renderBar(form, st);
  }
  // The template's assignee rule in words: "the Head of Claims (Leon)", from the roles org-api resolved.
  const ASSIGNEE = { key: '__assignee', label: 'Assignee' };
  function assigneeText(t) {
    const roles = t.assignee_roles || [];
    if (!roles.length) return 'the holder of a role that is no longer in the org chart';
    return roles.map((r) => {
      const ok = r.holders.filter((h) => h.in_project).map((h) => h.name);
      return 'the ' + r.name + ' (' + (ok.length ? ok.join(' or ') : 'nobody who can be assigned in this project holds it today') + ')';
    }).join(' or ');
  }
  function problems(st) {
    const out = [];
    const t = st.template;
    if (t && (t.assignee_required || t.assignee_allowed)) {
      const now = (st.control._formValues || {}).assignee_ids || [];
      if (!now.length) { if (t.assignee_required) out.push([ASSIGNEE, t.assignee_allowed ? 'Required: ' + assigneeText(t) : 'Required']); }
      else if (t.assignee_allowed && now.some((id) => !t.assignee_allowed.includes(id))) out.push([ASSIGNEE, 'Only ' + assigneeText(t) + ' may be assigned']);
    }
    for (const f of st.template ? st.template.fields : []) {
      const v = (st.values[f.key] || '').trim();
      if (!v) { if (f.required) out.push([f, 'Required']); continue; }
      if (f.type === 'number' && !/^-?\d+([.,]\d+)?$/.test(v)) out.push([f, 'A number is needed']);
      else if (f.type === 'date' && !/^\d{4}-\d{2}-\d{2}$/.test(v)) out.push([f, 'A date is needed']);
      else if (f.type === 'choice' && !f.options.includes(v)) out.push([f, 'Pick one of the options']);
    }
    return out;
  }
  function renderBar(form, st) {
    const templates = (st.data && st.data.templates) || [];
    if (!templates.length) { if (st.bar) st.bar.remove(); return; }
    const bar = st.bar || (st.bar = document.createElement('div'));
    bar.setAttribute(TPL_BAR, '1');
    bar.style.cssText = 'display:flex;flex-direction:column;gap:8px;padding:10px 12px;margin:2px 0 4px;border:1px solid rgba(127,127,127,.28);border-radius:8px;font-size:13px;';
    bar.textContent = '';
    const css = 'font:inherit;font-size:13px;padding:5px 8px;border-radius:6px;border:1px solid rgba(127,127,127,.35);background:transparent;color:inherit;';
    const row = document.createElement('div');
    row.style.cssText = 'display:flex;gap:8px;align-items:center;flex-wrap:wrap;';
    const id = 'tpl-pick-' + Math.random().toString(36).slice(2, 8);
    const lab = document.createElement('label'); lab.htmlFor = id; lab.textContent = 'Template'; lab.style.cssText = 'font-weight:600;';
    const sel = document.createElement('select'); sel.id = id; sel.style.cssText = css + 'min-width:12rem;';
    const def = templates.find((t) => t.is_default);
    if (!def) sel.append(new Option('No template', ''));
    for (const t of templates) sel.append(new Option(t.name + (t.is_default ? ' (default)' : ''), t.id));
    sel.value = st.template ? st.template.id : '';
    sel.addEventListener('change', () => applyTemplate(form, st, templates.find((t) => t.id === sel.value) || null, true));
    const about = document.createElement('span'); about.style.cssText = 'opacity:.7;';
    about.textContent = st.template && st.template.about ? st.template.about : (def ? 'This project\'s default template' : '');
    row.append(lab, sel, about);
    bar.appendChild(row);
    const t = st.template;
    if (t && t.fields.length) {
      const grid = document.createElement('div');
      grid.style.cssText = 'display:grid;gap:8px 12px;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));';
      for (const f of t.fields) {
        const box = document.createElement('div');
        const fid = id + '-' + f.key;
        const l = document.createElement('label'); l.htmlFor = fid; l.style.cssText = 'display:block;font-size:12px;opacity:.8;margin-bottom:3px;';
        l.textContent = f.label;
        if (f.required) { const star = document.createElement('span'); star.textContent = ' *'; star.title = 'Required'; star.style.cssText = 'color:#d03b3b;font-weight:600;'; l.appendChild(star); }
        let input;
        if (f.type === 'choice') {
          input = document.createElement('select');
          input.append(new Option('Choose…', ''));
          for (const o of f.options) input.append(new Option(o, o));
        } else {
          input = document.createElement('input');
          input.type = f.type === 'number' ? 'text' : f.type === 'date' ? 'date' : 'text';
          if (f.type === 'number') input.inputMode = 'decimal';
          input.maxLength = 500;
        }
        input.id = fid;
        input.value = st.values[f.key] || '';
        input.setAttribute('aria-required', f.required ? 'true' : 'false');
        input.style.cssText = css + 'width:100%;box-sizing:border-box;';
        const err = document.createElement('div');
        err.setAttribute('data-for', f.key);
        err.style.cssText = 'color:#d03b3b;font-size:12px;min-height:0;margin-top:2px;';
        input.setAttribute('aria-describedby', fid + '-err'); err.id = fid + '-err';
        const changed = () => {
          st.values[f.key] = input.value;
          err.textContent = ''; input.removeAttribute('aria-invalid');
          const summary = bar.querySelector('[data-template-msg]'); if (summary) summary.textContent = '';
          clearTimeout(st.timer);
          st.timer = setTimeout(() => { rewriteDescription(form, st); retitle(form, st); }, 150);
        };
        input.addEventListener('input', changed);
        input.addEventListener('change', changed);
        box.append(l, input, err);
        grid.appendChild(box);
      }
      bar.appendChild(grid);
    }
    if (t && (t.assignee_required || t.assignee_allowed)) {
      const line = document.createElement('div');
      line.style.cssText = 'font-size:12px;';
      const what = document.createElement('span'); what.textContent = 'Assignee'; what.style.cssText = 'opacity:.8;';
      line.appendChild(what);
      if (t.assignee_required) { const star = document.createElement('span'); star.textContent = ' *'; star.title = 'Required'; star.style.cssText = 'color:#d03b3b;font-weight:600;'; line.appendChild(star); }
      const rule = document.createElement('span');
      rule.textContent = ': ' + (t.assignee_allowed ? assigneeText(t) + ', from the org chart' : 'anyone in the project');
      const err = document.createElement('div');
      err.setAttribute('data-for', ASSIGNEE.key);
      err.style.cssText = 'color:#d03b3b;font-size:12px;margin-top:2px;';
      line.append(rule, err);
      bar.appendChild(line);
    }
    const msg = document.createElement('div');
    msg.setAttribute('role', 'alert');
    msg.setAttribute('data-template-msg', '1');
    msg.style.cssText = 'color:#d03b3b;font-size:12px;';
    bar.appendChild(msg);
    placeBar(form, st);
  }
  // Between the block that holds the title and the one that holds the description.
  function placeBar(form, st) {
    if (!st.bar) return;
    const title = form.querySelector('#name'), editor = form.querySelector('#issue-modal-editor') || form.querySelector('.ProseMirror');
    if (!title || !editor) return;
    let spot = title;
    while (spot.parentElement && !spot.parentElement.contains(editor)) spot = spot.parentElement;
    if (spot.parentElement && spot.nextElementSibling !== st.bar) spot.after(st.bar);
  }
  function showProblems(st, list) {
    st.bar.querySelectorAll('[data-for]').forEach((n) => { n.textContent = ''; });
    st.bar.querySelectorAll('[aria-invalid]').forEach((n) => n.removeAttribute('aria-invalid'));
    for (const [f, text] of list) {
      const err = st.bar.querySelector('[data-for="' + f.key + '"]');
      if (err) err.textContent = text;
      const input = err && err.previousElementSibling;
      if (input) input.setAttribute('aria-invalid', 'true');
    }
    const msg = st.bar.querySelector('[data-template-msg]');
    if (msg) msg.textContent = 'Not saved yet: ' + list.map(([f, text]) => f.label + ' (' + text.charAt(0).toLowerCase() + text.slice(1) + ')').join(', ') + '.';
    const first = st.bar.querySelector('[aria-invalid="true"]');
    if (first) first.focus();
  }
  function onTemplateSubmit(e) {
    const st = e.target && tplForms.get(e.target);
    if (!st || st.skip || !st.template) return;
    const form = e.target;
    clearTimeout(st.timer);
    const wrong = st.meta.draft ? [] : problems(st);
    if (wrong.length) { e.preventDefault(); e.stopImmediatePropagation(); showProblems(st, wrong); return; }
    rewriteDescription(form, st);
    retitle(form, st);
    const name = (st.control._formValues || {}).name || '';
    if (st.autoTitle && /\{[^{}]+\}/.test(name)) setField(form, 'name', { target: { value: name.replace(/\{[^{}]+\}/g, '').replace(/\s+/g, ' ').trim() } });
    st.submitted = true;
  }
  function firstControl(form) {
    const root = currentFiber(form);
    const stack = root ? [root.child] : [];
    for (let i = 0; stack.length && i < 50000; i++) {
      const n = stack.pop(); if (!n) continue;
      if (isController(n.memoizedProps)) return n.memoizedProps.control;
      stack.push(n.sibling, n.child);
    }
    return null;
  }
  function templateForms() {
    const slug = currentSlug();
    for (const form of document.querySelectorAll('[role="dialog"] form')) {
      let st = tplForms.get(form);
      if (!st) {
        const meta = formMeta(form), control = meta && !meta.update && slug ? firstControl(form) : null;
        if (!control) { tplForms.set(form, { skip: true }); continue; }
        st = { meta, control, slug, project: null, data: null, template: null, values: {}, bar: null, autoTitle: null, submitted: false, timer: null };
        tplForms.set(form, st);
      }
      if (st.skip) continue;
      const v = st.control._formValues || {};
      if ((v.project_id || null) !== st.project) {    // opened, or another project picked in the form
        if (st.template) { const old = st.template; st.template = null; rewriteDescription(form, st, old.fields.map((f) => f.label)); retitle(form, st); }
        if (st.bar) { st.bar.remove(); st.bar = null; }
        st.project = v.project_id || null; st.data = null; st.values = {};
        if (!st.project) continue;
        const project = st.project;
        templatesFor(slug, project).then((data) => {
          if (tplForms.get(form) !== st || st.project !== project || !form.isConnected) return;
          st.data = data;
          const def = (data.templates || []).find((t) => t.is_default);
          if (def) applyTemplate(form, st, def, false); else renderBar(form, st);
        });
        continue;
      }
      if (!st.data) continue;
      placeBar(form, st);
      if (st.submitted && !(v.name || '').trim() && editorOf(form) && editorOf(form).isEmpty) {   // "Create more" emptied the form
        st.submitted = false;
        const t = st.template; st.template = null; st.values = {}; st.autoTitle = null;
        applyTemplate(form, st, t, false);
      }
    }
  }
  // A work item refused for its template's fields outside the create form (quick add in a list or a board,
  // a draft made into a work item): Plane's own message there may not say why, so the reason is shown too.
  // A work item of the Surveyor project (SRV) given a priority, when it is created or changed (org/surveyor.py),
  // is refused with SURVEYOR_NO_PRIORITY: that reason is shown wherever it happened, the create form included.
  const CREATE_CALL = /\/api\/workspaces\/[^/]+\/(projects\/[0-9a-fA-F-]{36}\/issues|draft-to-issue\/[0-9a-fA-F-]{36})\/?(\?|$)/;
  const UPDATE_CALL = /\/api\/workspaces\/[^/]+\/projects\/[0-9a-fA-F-]{36}\/issues\/[0-9a-fA-F-]{36}\/?(\?|$)/;
  const PROJECT_CALL = /\/api\/workspaces\/[^/]+\/projects\/?(\?|$)/;
  const NO_PRIORITY = 'SURVEYOR_NO_PRIORITY';
  function watchTemplateRefusals() {
    const open = XMLHttpRequest.prototype.open;
    XMLHttpRequest.prototype.open = function (method, url) {
      const m = String(method).toUpperCase();
      const creating = m === 'POST' && CREATE_CALL.test(String(url));
      const changing = (m === 'PATCH' || m === 'PUT') && UPDATE_CALL.test(String(url));
      const project = m === 'POST' && PROJECT_CALL.test(String(url));
      if (creating || changing || project) {
        this.addEventListener('load', () => {
          if (this.status !== 400 && this.status !== 403) return;
          let d = null;
          try { d = this.responseType === 'json' ? this.response : JSON.parse(this.responseText); } catch (e) { return; }
          if (!d || !d.error) return;
          if ((creating && d.error_code === MAY_NOT_CREATE) || (project && d.error_code === MAY_NOT_CREATE_PROJECT)) { notice(d.error, false); return; }   // the role may not create (see guardCreate)
          if (this.status !== 400) return;
          if (d.error_code === NO_PRIORITY) { notice(d.error, false); return; }
          if (!creating || d.error_code !== TPL_REFUSED) return;
          const fromForm = [...document.querySelectorAll('[role="dialog"] form')].some((f) => { const st = tplForms.get(f); return st && !st.skip; });
          if (!fromForm) notice(d.error, false);
        });
      }
      return open.apply(this, arguments);
    };
  }

  // ---- Plane's ways into a new work item or project, for a role that may not create one --------
  // The org chart's "Create tickets" and "Create projects" (Structure -> Permissions, for a level or a role)
  // set to No mean no new work item, or no new project, from their holders: org-api refuses Plane's create
  // requests (ROLE_MAY_NOT_CREATE from org/templates.py, ROLE_MAY_NOT_CREATE_PROJECT from org/planelog.py; a
  // workspace admin always may). So that nobody is offered what is then refused, Plane's create controls are
  // hidden from them: a button, menu item, command or quick add whose own text or aria-label is one of the
  // kind's labels (CREATE_KINDS). Work items: "Add work item" in a project's header, "New work item" in the
  // sidebar, the command menu and under a list or a board column, "Make a copy" in a work item's menu,
  // "Create your first work item"; and the "+" (aria-label "Add") beside a board column's "Collapse group".
  // Projects: "Add Project" on the projects page, the sidebar's "+" ("Create project", "Create new project"),
  // "New project" in the command menu, "Create your first project". If Plane's create form opens all the same
  // (a shortcut, a sub-work item's "Create new"), the reason is shown at its top and its submit does nothing;
  // a work item draft can still be saved. GET /org/api/can-create says what, once per workspace and again
  // after a minute. The labels are Plane's English ones: in another language the controls stay, and
  // org-api's refusal, shown by watchTemplateRefusals, is what stops it.
  const CREATE_HIDDEN = 'data-role-may-not-create';
  const CREATE_BAR = 'data-role-may-not-create-reason';
  const CREATE_KINDS = {
    work_items: { labels: /^(add work item|new work item|create work item|create new work item|create a work item|create your first work item|make a copy)$/i,
      fallback: 'Your role may not create work items.' },
    projects: { labels: /^(add project|new project|create project|create new project|create a project|create your first project|start your first project|build your first project)$/i,
      fallback: 'Your role may not create projects.' },
  };
  const CREATE_CLICKABLE = 'button, [role="menuitem"], [role="option"], [cmdk-item], [role="button"], .cursor-pointer';
  const MAY_NOT_CREATE = 'ROLE_MAY_NOT_CREATE';
  const MAY_NOT_CREATE_PROJECT = 'ROLE_MAY_NOT_CREATE_PROJECT';
  const createAccess = new Map();   // slug -> {at, value}: value is org-api's answer ({work_items, projects}), or null while first asked
  function createAccessFor(slug) {
    const hit = createAccess.get(slug);
    if (!hit || (hit.value && Date.now() - hit.at > 60000)) {
      createAccess.set(slug, { at: Date.now(), value: hit ? hit.value : null });
      const keep = (value) => { createAccess.set(slug, { at: Date.now(), value }); guardCreate(); };
      fetch('/org/api/can-create?workspace=' + encodeURIComponent(slug), { credentials: 'same-origin' })
        .then((r) => (r.ok ? r.json() : Promise.reject(r)))
        .then((d) => keep(d && typeof d === 'object' ? d : {}))
        .catch(() => keep({}));   // not known: Plane's controls stay, org-api still decides
    }
    return createAccess.get(slug).value;
  }
  function setCreateHidden(node, hide) {
    if (hide && !node.hasAttribute(CREATE_HIDDEN)) {
      node.setAttribute(CREATE_HIDDEN, '');
      node.style.setProperty('display', 'none', 'important');
    } else if (!hide && node.hasAttribute(CREATE_HIDDEN)) {
      node.removeAttribute(CREATE_HIDDEN);
      node.style.removeProperty('display');
    }
  }
  function createControls(blocked) {
    const found = new Set();
    const matches = (text) => blocked.some((k) => CREATE_KINDS[k].labels.test(text.trim()));
    const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT, {
      acceptNode: (t) => (matches(t.nodeValue) ? NodeFilter.FILTER_ACCEPT : NodeFilter.FILTER_SKIP),
    });
    for (let t = walker.nextNode(); t; t = walker.nextNode()) {
      const start = t.parentElement;
      if (!start || start.closest('a[href], [contenteditable="true"], [' + CREATE_BAR + ']')) continue;   // a work item's or project's own name is a link
      let n = start;
      for (let i = 0; n && n !== document.body && i < 5; n = n.parentElement, i++) {
        if (n.matches(CREATE_CLICKABLE)) { found.add(n); break; }
      }
    }
    for (const b of document.querySelectorAll('button[aria-label], [role="button"][aria-label]')) {
      if (matches(b.getAttribute('aria-label'))) found.add(b);   // icon-only buttons, such as the sidebar's "Create new project"
    }
    if (blocked.includes('work_items')) {
      for (const b of document.querySelectorAll('button[aria-label="Add"]:not([aria-haspopup])')) {
        if (b.parentElement && b.parentElement.querySelector(':scope > button[aria-label="Collapse group"]')) found.add(b);
      }
    }
    return found;
  }
  // Which of Plane's create forms this is: 'work_items' (the work item form, not its update or draft form),
  // 'projects' (the create project form, the component above it that takes handleNextStep), or null.
  function createKindOf(form) {
    const meta = formMeta(form);
    if (meta) return !meta.update && !meta.draft ? 'work_items' : null;
    for (let n = currentFiber(form), i = 0; n && i < 30; n = n.return, i++) {
      const p = n.memoizedProps;
      if (p && typeof p === 'object' && 'handleNextStep' in p && 'workspaceSlug' in p) return 'projects';
    }
    return null;
  }
  function guardCreate() {
    const slug = currentSlug();
    const access = (slug && createAccessFor(slug)) || {};
    const blocked = Object.keys(CREATE_KINDS).filter((k) => access[k] && access[k].can_create === false);
    const hide = blocked.length ? createControls(blocked) : new Set();
    for (const n of document.querySelectorAll('[' + CREATE_HIDDEN + ']')) if (!hide.has(n)) setCreateHidden(n, false);
    for (const n of hide) setCreateHidden(n, true);
    for (const form of document.querySelectorAll('[role="dialog"] form')) {
      const kind = blocked.length ? createKindOf(form) : null;
      const stop = !!kind && blocked.includes(kind);
      let bar = form.querySelector('[' + CREATE_BAR + ']');
      if (stop && !bar) {
        bar = document.createElement('div');
        bar.setAttribute(CREATE_BAR, '');
        bar.setAttribute('role', 'alert');
        bar.textContent = access[kind].reason || CREATE_KINDS[kind].fallback;
        bar.style.cssText = 'margin:0;padding:10px 12px;border-radius:6px;font-size:13px;line-height:1.45;'
          + 'color:#8a1f1f;background:#fdecec;border:1px solid #f3b9b9;';
        (form.firstElementChild || form).prepend(bar);   // inside the form's body: above the project picker, below a new project's emoji
      } else if (!stop && bar) {
        bar.remove();
      }
    }
  }
  function onCreateSubmit(e) {
    const form = e.target;
    if (!form || !form.querySelector || !form.querySelector('[' + CREATE_BAR + ']')) return;
    e.preventDefault(); e.stopImmediatePropagation();
    notice(form.querySelector('[' + CREATE_BAR + ']').textContent, false);
  }

  // ---- The lines from Notion at the top of a Notion work item, read-only in Plane ------------------
  // A work item that came from the Notion tracker (org/notion.py, description()) starts its description
  // with lines written from Notion: "Template: Notion task", "Source Detail:", "Project:", "Meeting notes:",
  // "Notion page:" (a link to the page), "Created in Notion:", and when there are any "Notion status:" and
  // "Assigned in Notion (not in Plane):". They are Notion's, and the page's next change rewrites them. So
  // that nobody changes them in Plane, every description editor gets a ProseMirror plugin (TipTap keeps the
  // editor on its element as .editor; the Plugin class is taken from one of the editor's own plugins) that
  // refuses a change to those lines (filterTransaction) and says why on screen (NOTION_LOCKED). It acts only
  // when the description starts with such lines and one of them is "Notion page:" with a link to Notion, so a
  // work item made by hand from the template "Notion task" is edited as before. Text below the lines, and a
  // new line after them, can be typed as before; Plane reloading the description (one step replacing it all,
  // with the lines still there, not a paste) goes through. The lines are dimmed, with "From Notion: change
  // these lines in Notion." under them.
  const NOTION_LOCK = 'data-custom-notion-lock';
  const NOTION_LABELS = new Set(['template', 'source detail', 'project', 'meeting notes', 'notion page', 'created in notion',
    'notion status', 'assigned in notion (not in plane)']);
  const NOTION_LINK = /^https:\/\/([a-z0-9-]+\.)?notion\.(so|com|site)\//i;
  const NOTION_LOCKED = 'These lines come from Notion and cannot be changed in Plane: change them in the Notion page ("Notion page: open in Notion").';
  const notionLocked = new WeakSet();      // the editors that have the plugin
  function notionLineCount(doc) {
    let n = 0, page = false;
    for (let i = 0; i < doc.childCount && i < 12; i++) {
      const node = doc.child(i);
      const first = node.type.name === 'paragraph' && node.firstChild;
      if (!first || !first.isText || !first.marks.some((m) => m.type.name === 'bold')) break;
      const label = first.text.trim().replace(/[:;]$/, '').trim().toLowerCase();
      if (!NOTION_LABELS.has(label)) break;
      if (label === 'notion page') {
        node.forEach((child) => { if (child.marks.some((m) => m.type.name === 'link' && NOTION_LINK.test(m.attrs.href || ''))) page = true; });
      }
      n = i + 1;
    }
    return page ? n : 0;
  }
  function sameLines(a, b, n) {
    if (b.childCount < n) return false;
    for (let i = 0; i < n; i++) if (a.child(i).type !== b.child(i).type || !a.child(i).content.eq(b.child(i).content)) return false;
    return true;
  }
  function notionLockStyle() {
    if (document.getElementById('custom-notion-lock-style')) return;
    const style = document.createElement('style');
    style.id = 'custom-notion-lock-style';
    let css = '';
    for (let n = 1; n <= 12; n++) {
      css += '[' + NOTION_LOCK + '="' + n + '"] > .ProseMirror > :nth-child(-n+' + n + '){opacity:.72;cursor:default;}'
        + '[' + NOTION_LOCK + '="' + n + '"] > .ProseMirror > :nth-child(' + n + ')::after{content:"From Notion: change these lines in Notion.";'
        + 'display:block;margin-top:2px;font-size:11px;font-weight:400;opacity:.8;}';
    }
    style.textContent = css;
    document.head.appendChild(style);
  }
  function markNotionLines(view) {
    const holder = view.dom.parentElement;
    if (!holder) return;
    const n = notionLineCount(view.state.doc);
    if (n) { notionLockStyle(); if (holder.getAttribute(NOTION_LOCK) !== String(n)) holder.setAttribute(NOTION_LOCK, String(n)); }
    else if (holder.hasAttribute(NOTION_LOCK)) holder.removeAttribute(NOTION_LOCK);
  }
  function lockNotionLines() {
    document.querySelectorAll('.ProseMirror').forEach((el) => {
      const editor = el.editor;
      if (!editor || notionLocked.has(editor) || !editor.state || !editor.state.plugins.length || typeof editor.registerPlugin !== 'function') return;
      notionLocked.add(editor);
      const Plugin = editor.state.plugins[0].constructor;
      try {
        editor.registerPlugin(new Plugin({
          filterTransaction(tr, state) {
            if (!tr.docChanged) return true;
            const n = notionLineCount(state.doc);
            if (!n || sameLines(state.doc, tr.doc, n)) return true;
            const step = tr.steps.length === 1 ? tr.steps[0] : null;
            const reload = step && step.from === 0 && step.to === state.doc.content.size && !tr.getMeta('uiEvent') && notionLineCount(tr.doc) > 0;
            if (reload) return true;            // Plane putting the saved description back in the editor
            notice(NOTION_LOCKED, false);
            return false;
          },
          view(view) { markNotionLines(view); return { update: markNotionLines }; },
        }));
      } catch (e) { /* an editor this cannot change is left as Plane made it */ }
    });
  }

  function inject() {
    document.querySelectorAll('a[href$="/drafts/"]:not([' + MARK + '])').forEach(ensureFor);
    ensureLauncher();
    sync();
    guardSettings();
    lockRoles();
    resendButtons();
    expiredLink();
    workspaceLimit();
    signupBanner();
    templatesItem();
    syncTemplates();
    templateForms();
    guardCreate();
    lockNotionLines();
    if (shown && !shown.isConnected) document.body.appendChild(shown);
  }
  const observer = new MutationObserver(() => inject());
  const start = () => {
    showFlash(); watchEmailCheck(); watchTemplateRefusals();
    document.addEventListener('submit', onCreateSubmit, true);     // before the template check: a refused role is told that first
    document.addEventListener('submit', onTemplateSubmit, true);
    inject(); observer.observe(document.body, { childList: true, subtree: true });
  };
  if (document.body) start(); else document.addEventListener('DOMContentLoaded', start);
})();
