/* LedgerBook (Business) — plain JS, no build step, no external assets. */
(() => {
  'use strict';

  const $ = (sel, root = document) => root.querySelector(sel);
  const viewEl = $('#view');
  const modalRoot = $('#modal-root');
  const toastRoot = $('#toast-root');

  const PAGE_META = {
    today: ['Overview', 'Inbox', 'Amount recovered, to be recovered, and every automated message.'],
    collections: ['Collect', 'Collections', 'Preview, queue and watch every reminder cross the pipeline.'],
    book: ['SQLite', 'The Book', 'See the real rows, the schema and how each fact connects.'],
    agent: ['Control plane', 'Agent', 'Read the ledger, propose an action, wait for a human decision.'],
    devices: ['Last mile', 'Devices', 'Simulated phones receiving what the outbox worker delivered.'],
    users: ['Onboarding', 'Users', 'Everyone on LedgerBook (Khata): name, number, date joined and logins.'],
  };

  const state = {
    view: 'today', config: null, portfolio: null, events: [],
    today: null,
    collections: { scope: 'all', days: 7, rows: [], notifications: [], deliveries: [] },
    preview: null,
    schema: null, selectedTable: 'customers', tableOffset: 0, tableRows: null,
    runs: [], activeRunId: null, agentRun: null, agentDraft: 'Who is overdue, and prepare overdue reminders for them.',
    agentMode: 'scripted', pollingRun: null,
    proposalsAll: [],
    devices: [], users: [], paying: new Set(),
    schedule: null, clockFetchedAt: 0,
  };

  // ── helpers ──────────────────────────────────────────────────────────────
  function esc(value) {
    return String(value ?? '').replace(/[&<>"']/g, ch => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
    }[ch]));
  }
  function money(minor, currency = 'INR', decimals = 0) {
    const n = Number(minor || 0) / 100;
    try {
      return new Intl.NumberFormat('en-IN', {
        style: 'currency', currency, minimumFractionDigits: decimals, maximumFractionDigits: decimals,
      }).format(n);
    } catch (_) {
      return `${currency} ${n.toFixed(decimals)}`;
    }
  }
  function moneyCompact(minor) {
    const n = Number(minor || 0) / 100;
    const sign = n < 0 ? '-' : '';
    const abs = Math.abs(n);
    if (abs >= 1e7) return `${sign}₹${(abs / 1e7).toFixed(2)} Cr`;
    if (abs >= 1e5) return `${sign}₹${(abs / 1e5).toFixed(2)} L`;
    if (abs >= 1000) return `${sign}₹${(abs / 1000).toFixed(1)}k`;
    return `${sign}₹${abs.toFixed(0)}`;
  }
  function dateFmt(iso) {
    if (!iso) return '—';
    const d = new Date(`${String(iso).slice(0, 10)}T00:00:00`);
    if (Number.isNaN(d.getTime())) return String(iso);
    return d.toLocaleDateString('en-IN', { day: 'numeric', month: 'short', year: 'numeric' });
  }
  function timeFmt(ts) {
    if (!ts) return '';
    const d = new Date(String(ts).includes('T') ? ts : ts.replace(' ', 'T') + 'Z');
    if (Number.isNaN(d.getTime())) return String(ts);
    return d.toLocaleTimeString('en-IN', { hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false });
  }
  function dateTimeFmt(ts) {
    if (!ts) return '—';
    const d = new Date(String(ts));
    if (Number.isNaN(d.getTime())) return String(ts);
    const tz = state.schedule && state.schedule.timezone ? state.schedule.timezone : undefined;
    try {
      return new Intl.DateTimeFormat('en-IN', {
        timeZone: tz, day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit', hour12: false,
      }).format(d);
    } catch (_) {
      return d.toLocaleString('en-IN');
    }
  }
  function initials(name) {
    return String(name || '?').split(/\s+/).filter(Boolean).slice(0, 2).map(p => p[0]).join('').toUpperCase();
  }
  function titleCase(s) {
    return String(s || '').replace(/_/g, ' ').replace(/\b\w/g, c => c.toUpperCase());
  }
  function pill(value, label) {
    return `<span class="pill ${esc(value)}">${esc(label || titleCase(value))}</span>`;
  }
  function stageBadge(stage) {
    return `<span class="stage-badge ${esc(stage)}">${esc(stage)}</span>`;
  }
  function toast(message, type = '') {
    const el = document.createElement('div');
    el.className = `toast ${type}`;
    el.textContent = message;
    toastRoot.appendChild(el);
    setTimeout(() => el.remove(), 4200);
  }
  async function api(path, options = {}) {
    const opts = { ...options, headers: { ...(options.headers || {}) } };
    if (opts.body && !opts.headers['Content-Type']) opts.headers['Content-Type'] = 'application/json';
    if (opts.body && typeof opts.body !== 'string') opts.body = JSON.stringify(opts.body);
    const res = await fetch(path, opts);
    let data = null;
    try { data = await res.json(); } catch (_) { data = null; }
    if (!res.ok) {
      let message = data && (data.error || data.detail);
      if (Array.isArray(message)) message = message.map(m => m.msg || JSON.stringify(m)).join('; ');
      if (!message) message = `Request failed (${res.status})`;
      const err = new Error(message);
      err.status = res.status;
      err.data = data;
      throw err;
    }
    return data;
  }
  function setLoading() {
    viewEl.innerHTML = `<div class="skeleton"></div><div class="skeleton" style="height:220px"></div>`;
  }
  function errorState(err) {
    return `<div class="card"><div class="empty"><strong>Could not load this view</strong>${esc(err.message || err)}</div></div>`;
  }
  function emptyState(title, text) {
    return `<div class="empty"><strong>${esc(title)}</strong>${esc(text || '')}</div>`;
  }
  function refreshIcons() {
    // inline SVG snippets used by dynamic views
    return {
      eye: '<svg viewBox="0 0 24 24" fill="none"><path d="M2.5 12s3.5-6 9.5-6 9.5 6 9.5 6-3.5 6-9.5 6-9.5-6-9.5-6Z" stroke="currentColor" stroke-width="1.7"/><circle cx="12" cy="12" r="2.6" stroke="currentColor" stroke-width="1.7"/></svg>',
    };
  }

  // ── modal ────────────────────────────────────────────────────────────────
  function showModal(html) {
    modalRoot.innerHTML = `<div class="modal-overlay"><div class="modal" role="dialog" aria-modal="true">${html}</div></div>`;
  }
  function closeModal() { modalRoot.innerHTML = ''; state.preview = null; }

  // ── shell / loading ──────────────────────────────────────────────────────
  function setActiveNav() {
    document.querySelectorAll('.nav-btn').forEach(btn => {
      btn.classList.toggle('active', btn.dataset.view === state.view);
    });
    const meta = PAGE_META[state.view] || PAGE_META.today;
    $('#page-eyebrow').textContent = meta[0];
    $('#page-title').textContent = meta[1];
    $('#page-subtitle').textContent = meta[2];
  }
  function renderSideClock() {
    const s = state.schedule;
    const clockEl = $('#side-clock');
    if (!s || !clockEl) return;
    const base = Date.parse(s.now_utc || '');
    if (Number.isNaN(base)) { clockEl.textContent = s.now_local_display || '—'; return; }
    const elapsed = Date.now() - state.clockFetchedAt;
    const moment = new Date(base + elapsed);
    try {
      clockEl.textContent = new Intl.DateTimeFormat('en-GB', {
        timeZone: s.timezone, hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false,
      }).format(moment);
    } catch (_) {
      clockEl.textContent = moment.toLocaleTimeString('en-IN', { hour12: false });
    }
    clockEl.title = `${s.timezone} · live server clock (UTC ${s.now_utc})`;
  }
  function updateSidebar() {
    const p = state.portfolio;
    if (!p) return;
    $('#side-date').textContent = dateFmt(p.as_of);
    const s = state.schedule;
    if (s) {
      renderSideClock();
      const lead = Number(s.reminder_lead_days) === 1 ? '1 day before' : `${s.reminder_lead_days} days before`;
      $('#side-schedule').textContent = `${s.auto_schedule ? 'Auto' : 'Manual'} · ${lead} · ${s.reminder_send_time} ${s.timezone}`;
    }
    const running = Boolean(state.config && state.config.worker_running);
    const dot = $('#worker-dot');
    dot.className = `status-dot ${running ? 'on' : 'off'}`;
    $('#worker-text').textContent = running ? 'Outbox worker alive' : 'Worker not running';
  }
  function updateBadges() {
    const pending = state.proposalsAll.filter(p => p.state === 'pending').length;
    const el = $('#nav-proposals');
    el.hidden = pending === 0; el.textContent = pending;
    const inboxCount = state.devices.reduce((n, d) => n + (d.inbox ? d.inbox.length : 0), 0);
    const inboxEl = $('#nav-inbox');
    inboxEl.hidden = inboxCount === 0; inboxEl.textContent = inboxCount;
    const usersEl = $('#nav-users');
    if (usersEl) { usersEl.hidden = state.users.length === 0; usersEl.textContent = state.users.length; }
  }
  async function loadCore() {
    const [portfolio, config, feed, schedule] = await Promise.all([
      api('/api/portfolio?days_ahead=7'),
      api('/api/config'),
      api('/api/events?limit=60'),
      api('/api/schedule').catch(() => null),
    ]);
    state.portfolio = portfolio;
    state.config = config;
    state.events = feed.events || [];
    if (schedule) { state.schedule = schedule; state.clockFetchedAt = Date.now(); }
    updateSidebar();
  }
  async function loadBadges() {
    const [pr, dv, us] = await Promise.all([
      api('/api/proposals?limit=50').catch(() => ({ rows: [] })),
      api('/api/devices').catch(() => ({ rows: [] })),
      api('/api/mobile/users').catch(() => ({ rows: [] })),
    ]);
    state.proposalsAll = pr.rows || [];
    state.devices = dv.rows || [];
    state.users = us.rows || [];
    updateBadges();
  }

  let refreshPromise = null;
  let refreshAgain = false;
  async function refreshAllData() {
    if (refreshPromise) { refreshAgain = true; return refreshPromise; }
    refreshPromise = (async () => {
      do {
        refreshAgain = false;
        await Promise.allSettled([loadCore(), loadBadges(), loadCurrentView()]);
        if (state.view === 'today') renderToday();
      } while (refreshAgain);
      refreshPromise = null;
    })();
    return refreshPromise;
  }
  function scheduleRefresh() {
    clearTimeout(scheduleRefresh._t);
    scheduleRefresh._t = setTimeout(() => { if (!document.hidden) refreshAllData(); }, 260);
  }
  async function loadCurrentView() {
    try {
      if (state.view === 'today') await loadToday();
      else if (state.view === 'collections') await loadCollections();
      else if (state.view === 'book') await loadBook();
      else if (state.view === 'agent') await loadAgent();
      else if (state.view === 'devices') await loadDevices();
      else if (state.view === 'users') await loadUsers();
    } catch (err) {
      viewEl.innerHTML = errorState(err);
    }
  }
  function setView(view) {
    if (!PAGE_META[view]) view = 'today';
    state.view = view;
    if (location.hash !== `#${view}`) history.replaceState(null, '', `#${view}`);
    setActiveNav();
    setLoading();
    refreshAllData();
  }

  // ── Today ────────────────────────────────────────────────────────────────
  async function loadToday() {
    const [portfolio, due, deliveries, notifications, preview] = await Promise.all([
      api('/api/portfolio?days_ahead=7'),
      api('/api/collections?days_ahead=7&scope=all'),
      api('/api/deliveries?limit=100'),
      api('/api/notifications?limit=80'),
      api('/api/collections/preview?days_ahead=7&scope=upcoming').catch(() => ({ items: [] })),
    ]);
    state.portfolio = portfolio;
    state.today = {
      due, deliveries,
      notifications: notifications.rows || [],
      preview,
    };
    updateSidebar();
    if (state.view === 'today') renderToday();
  }
  function copyMessage(text) {
    const value = String(text || '');
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(value).then(
        () => toast('Message copied.'),
        () => toast('Could not copy the message.', 'bad'),
      );
      return;
    }
    const ta = document.createElement('textarea');
    ta.value = value;
    document.body.appendChild(ta);
    ta.select();
    try { document.execCommand('copy'); toast('Message copied.'); }
    catch (_) { toast('Could not copy the message.', 'bad'); }
    ta.remove();
  }
  function inboxRow({ name, state, stateLabel, time, body, meta, whatsappUrl, canWhatsApp, copyText }) {
    const stateClass = state === 'delivered' ? 'delivered'
      : state === 'ready' ? 'ready'
      : (state === 'queued' || state === 'sending') ? 'queued'
      : state === 'cancelled' ? 'archived' : 'failed';
    return `<article class="inbox-row">
      <div class="inbox-avatar">${esc(initials(name))}</div>
      <div class="inbox-content">
        <div class="inbox-top">
          <span class="inbox-name">${esc(name)}</span>
          <span class="pill ${stateClass}">${esc(stateLabel)}</span>
          <span class="inbox-time">${esc(time)}</span>
        </div>
        <div class="inbox-body">${esc(body)}</div>
        <div class="inbox-meta">${esc(meta)}</div>
      </div>
      <div class="inbox-actions">
        ${whatsappUrl && canWhatsApp ? `<a class="inbox-action wa" href="${esc(whatsappUrl)}" target="_blank" rel="noopener">WhatsApp</a>` : ''}
        <button class="inbox-action" type="button" data-action="copy-message" data-text="${esc(copyText || '')}">Copy</button>
      </div>
    </article>`;
  }
  function renderToday() {
    if (state.view !== 'today' || !state.portfolio) return;
    const p = state.portfolio;
    const recoveredMinor = p.recovered_minor ?? p.collected_minor ?? 0;
    const toRecoverMinor = p.to_recover_minor ?? p.outstanding_minor ?? 0;
    const billedMinor = p.billed_minor || (recoveredMinor + toRecoverMinor);
    const pct = p.recovery_rate_pct ?? (billedMinor > 0 ? Math.round(recoveredMinor * 1000 / billedMinor) / 10 : 0);
    const openCount = p.open_instalments ?? '—';
    const notifications = (state.today && state.today.notifications) || [];
    const previewItems = ((state.today && state.today.preview && state.today.preview.items) || [])
      .filter(item => !item.already_reminded);
    const readyRows = previewItems.slice(0, 12);
    const sentRows = notifications.slice(0, 30);
    const deliveredCount = notifications.filter(n => (n.delivery_state || n.state) === 'delivered').length;
    const waitingCount = notifications.filter(n => ['queued', 'failed', 'sending'].includes(n.delivery_state || n.state)).length;
    const totalShown = notifications.length + previewItems.length;
    const stateLabels = { delivered: 'Sent', queued: 'Queued', sending: 'Sending', failed: 'Retry', dead: 'Failed', cancelled: 'Cancelled', ready: 'Ready' };
    const phoneImport = p.last_phone_import || (state.config && state.config.last_phone_import) || {};
    const phoneFreshness = phoneImport.imported_at
      ? `Last updated from phone · data as of phone export ${dateTimeFmt(phoneImport.exported_at || phoneImport.data_updated_at)} · imported at server time ${dateTimeFmt(phoneImport.imported_at)}`
      : 'Last updated from phone: no phone backup imported yet';
    const nowMs = Date.now();
    const rowForNotification = n => {
      const st = n.delivery_state || n.state || 'queued';
      const scheduledAt = n.scheduled_for ? Date.parse(n.scheduled_for) : NaN;
      const isFuture = st === 'queued' && !Number.isNaN(scheduledAt) && scheduledAt > nowMs + 1500;
      const due = n.due_date ? dateFmt(n.due_date) : '';
      const when = isFuture ? ` · scheduled ${dateTimeFmt(n.scheduled_for)}` : '';
      const meta = `Loan #${n.loan_id}${n.seq ? ` · instalment ${n.seq}` : ''}${due ? ` · due ${due}` : ''}${n.recipient ? ` · ${n.recipient}` : ''}${when}`;
      return inboxRow({
        name: n.customer,
        state: st,
        stateLabel: isFuture ? 'Scheduled' : (stateLabels[st] || titleCase(st)),
        time: isFuture ? dateTimeFmt(n.scheduled_for) : dateTimeFmt(n.updated_at || n.created_at),
        body: n.message || n.body || '',
        meta,
        whatsappUrl: n.whatsapp_url,
        canWhatsApp: st !== 'cancelled',
        copyText: n.message || n.body || '',
      });
    };
    const rowForReady = item => inboxRow({
      name: item.customer,
      state: 'ready',
      stateLabel: stateLabels.ready,
      time: item.due_date ? dateFmt(item.due_date) : 'Due soon',
      body: item.body || '',
      meta: `Loan #${item.loan_id} · instalment #${item.seq || ''} · ${money(item.amount_minor, item.currency || 'INR', 2)} due${item.planned_trigger_at ? ` · trigger ${dateTimeFmt(item.planned_trigger_at)}` : ''}`,
      whatsappUrl: item.whatsapp_url,
      canWhatsApp: true,
      copyText: item.body || '',
    });
    viewEl.innerHTML = `
      <section class="recovery-strip">
        <div class="recovery-main">
          <div class="eyebrow">Amount recovered</div>
          <div class="recovery-value">${esc(money(recoveredMinor))}</div>
          <div class="recovery-sub">${pct}% of ${esc(money(billedMinor))} billed · ${p.settled_instalments ?? '—'} instalments settled · ${p.customers} customers</div>
          <div class="progress-line"><i style="width:${Math.max(0, Math.min(100, pct))}%"></i></div>
        </div>
        <div class="recovery-side">
          <div class="recovery-mini">
            <span>To be recovered</span>
            <strong>${esc(money(toRecoverMinor))}</strong>
            <small>${openCount} open instalments · ${p.loans} loans</small>
          </div>
          <div class="recovery-mini">
            <span>Automated messages</span>
            <strong>${totalShown}</strong>
            <small>${deliveredCount} sent · ${waitingCount} queued${previewItems.length ? ` · ${previewItems.length} ready` : ''}</small>
          </div>
        </div>
      </section>

      <section class="card inbox-card">
        <div class="inbox-head">
          <div>
            <h2>Automated messages</h2>
            <p>Reminders the ledger has sent, queued, or is ready to send. Open WhatsApp for a pre-filled handoff, or watch them land in the simulated local inbox.</p>
          </div>
          <div class="inbox-head-actions">
            ${previewItems.length ? `<button class="btn primary" data-action="preview-reminders" data-scope="upcoming" data-days="7">Preview & queue ${previewItems.length} ready</button>` : `<button class="btn ghost" data-action="preview-reminders" data-scope="upcoming" data-days="7">Preview due messages</button>`}
            <button class="btn ghost" data-action="goto-collections">Collections →</button>
          </div>
        </div>
        <div class="inbox-feed">
          ${readyRows.length ? `<div class="inbox-group-label">Ready to send · ${previewItems.length}</div>${readyRows.map(rowForReady).join('')}${previewItems.length > readyRows.length ? `<div class="inbox-more">+${previewItems.length - readyRows.length} more ready — preview to queue all</div>` : ''}` : ''}
          ${sentRows.length ? `<div class="inbox-group-label">${readyRows.length ? 'Sent / in the outbox' : 'Message inbox'} · ${notifications.length}</div>${sentRows.map(rowForNotification).join('')}` : ''}
          ${!readyRows.length && !sentRows.length ? `<div class="inbox-empty"><strong>No automated messages yet</strong><span>Queue a due scan and the ledger will prepare the first reminders for you.</span><button class="btn primary" data-action="preview-reminders" data-scope="upcoming" data-days="7">Preview due messages</button></div>` : ''}
        </div>
        <div class="inbox-foot">
          <span><span class="status-dot ${state.config && state.config.worker_running ? 'on' : 'off'}"></span> ${state.config && state.config.worker_running ? 'Outbox worker running' : 'Worker not running in this process'} · ${state.schedule && state.schedule.auto_schedule ? `Auto-schedule ${state.schedule.reminder_lead_days}d before at ${state.schedule.reminder_send_time}` : 'Manual send mode'}</span>
          <span>${p.last_updated_at ? `Book updated ${dateTimeFmt(p.last_updated_at)} · ` : ''}${phoneFreshness}</span>
        </div>
      </section>`;
  }

  // ── Collections ──────────────────────────────────────────────────────────
  async function loadCollections() {
    const { scope, days } = state.collections;
    const [due, notes, deliveries] = await Promise.all([
      api(`/api/collections?days_ahead=${days}&scope=${scope}`),
      api('/api/notifications?limit=20'),
      api('/api/deliveries?limit=30'),
    ]);
    state.collections = { scope, days, rows: due.rows || [], as_of: due.as_of, notifications: notes.rows || [], deliveries: deliveries.rows || [] };
    if (state.view === 'collections') renderCollections();
  }
  function scheduleCardHTML() {
    const s = state.schedule;
    if (!s) return '';
    const tzs = ['Asia/Kolkata', 'UTC', 'Asia/Dubai', 'Europe/London', 'America/New_York'];
    const options = tzs.includes(s.timezone) ? tzs : [s.timezone, ...tzs];
    return `<section class="card schedule-card">
      <div class="card-head"><div><h2>Real-time delivery schedule</h2><div class="sub">The database stores UTC timestamps, the business date uses this timezone, and reminders trigger at the local send time ${s.reminder_lead_days} day(s) before each due date. ${s.business_date_override ? 'Demo business-date override is active.' : 'Following the real local date.'}</div></div><span class="pill ${s.auto_schedule ? 'due' : 'archived'}">${s.auto_schedule ? 'Auto-send on' : 'Manual send'}</span></div>
      <div class="card-body schedule-grid">
        <label><span>Timezone</span><select id="sched-tz">${options.map(tz => `<option value="${esc(tz)}" ${tz === s.timezone ? 'selected' : ''}>${esc(tz)}</option>`).join('')}</select></label>
        <label><span>Trigger lead</span><select id="sched-lead">${[0, 1, 2, 3, 7].map(d => `<option value="${d}" ${Number(s.reminder_lead_days) === d ? 'selected' : ''}>${d} day${d === 1 ? '' : 's'} before due</option>`).join('')}</select></label>
        <label><span>Local send time</span><input type="time" id="sched-time" value="${esc(s.reminder_send_time)}"></label>
        <label class="schedule-check"><input type="checkbox" id="sched-auto" ${s.auto_schedule ? 'checked' : ''}><span>Auto-schedule &amp; deliver at trigger time (uncheck for manual send)</span></label>
        <div class="schedule-actions"><button class="btn tiny primary" data-action="save-schedule">Save schedule</button><span class="fine">Live clock ${esc(s.now_local_display)} ${esc(s.timezone)} · updated ${esc(s.updated_at ? dateTimeFmt(s.updated_at) : '—')}</span></div>
      </div>
    </section>`;
  }
  async function saveSchedule(btn) {
    const tz = $('#sched-tz');
    const lead = $('#sched-lead');
    const time = $('#sched-time');
    const auto = $('#sched-auto');
    if (!tz || !lead || !time || !auto) return;
    btn.disabled = true; btn.textContent = 'Saving…';
    try {
      const res = await api('/api/schedule', {
        method: 'POST',
        body: {
          timezone: tz.value,
          reminder_lead_days: Number(lead.value),
          reminder_send_time: time.value,
          auto_schedule: auto.checked,
        },
      });
      state.schedule = res;
      state.clockFetchedAt = Date.now();
      toast(`Schedule saved: ${res.auto_schedule ? 'auto' : 'manual'} · ${res.reminder_lead_days}d before at ${res.reminder_send_time} ${res.timezone}.`, 'good');
      await refreshAllData();
    } catch (err) {
      btn.disabled = false; btn.textContent = 'Save schedule';
      toast(err.message, 'bad');
    }
  }
  function renderCollections() {
    if (state.view !== 'collections') return;
    const c = state.collections;
    const rows = c.rows;
    const scopes = [['all', 'All'], ['overdue', 'Overdue'], ['upcoming', 'Upcoming / grace']];
    viewEl.innerHTML = `
      <section class="card toolbar">
        <div class="toolbar-group">
          <div class="seg">${scopes.map(([val, label]) => `<button class="${c.scope === val ? 'active' : ''}" data-action="collection-scope" data-scope="${val}">${label}</button>`).join('')}</div>
          <select id="collection-days" data-action="collection-days" aria-label="Horizon">
            ${[7, 14, 30].map(d => `<option value="${d}" ${Number(c.days) === d ? 'selected' : ''}>Next ${d} days</option>`).join('')}
          </select>
          <span class="fine">as of ${esc(dateFmt(c.as_of))} · ${rows.length} instalment${rows.length === 1 ? '' : 's'} · grace is 3 days</span>
        </div>
        <div class="toolbar-group">
          <button class="btn primary" data-action="preview-reminders" data-scope="${c.scope}" data-days="${c.days}">Preview & queue reminders</button>
        </div>
      </section>

      ${scheduleCardHTML()}

      <section class="card">
        <div class="card-head"><div><h2>Collection queue</h2><div class="sub">Outstanding balances, not original EMI amounts. Partial payments reduce these rows.</div></div></div>
        <div class="card-body">
          ${rows.length ? `<div class="table-wrap"><table>
            <thead><tr><th>Customer</th><th>Phone</th><th>Loan / EMI</th><th>Due date</th><th>State</th><th class="num">Outstanding</th></tr></thead>
            <tbody>${rows.map(r => `<tr>
              <td><div class="cell-main">${esc(r.customer)}</div><div class="cell-sub">Customer #${r.customer_id}</div></td>
              <td class="mono">${esc(r.phone || '—')}<div class="cell-sub" style="font-family:inherit">${esc(r.email || '')}</div></td>
              <td><div class="cell-main">Loan #${r.loan_id} · instalment ${r.seq}</div><div class="cell-sub">${esc(r.product)} · ${esc(money(r.installment_amount_minor))} EMI</div></td>
              <td>${esc(dateFmt(r.due_date))}<div class="cell-sub">${r.state === 'overdue' ? `${r.days_overdue} days overdue` : r.state === 'grace' ? `${r.days_overdue} days late · in grace` : r.days_until_due === 0 ? 'due today' : `due in ${r.days_until_due} days`}</div></td>
              <td>${pill(r.state)}</td>
              <td class="num"><span class="amount ${r.state === 'overdue' ? 'coral' : r.state === 'due' ? 'warn' : ''}">${esc(money(r.amount_minor, r.currency || 'INR', 2))}</span>${r.paid_minor ? `<div class="cell-sub">${esc(money(r.paid_minor))} paid</div>` : ''}</td>
            </tr>`).join('')}</tbody></table></div>` : emptyState('No matching instalments', 'Try another scope, a wider horizon, or advance the business date.')}
        </div>
      </section>

      <section class="collections-grid">
        <div class="card">
          <div class="card-head"><div><h2>Recent reminder intents</h2><div class="sub">Notification state follows its delivery. Cancelled means revalidation stopped a stale message.</div></div></div>
          <div class="card-body">
            <div class="card-scroll">
              ${c.notifications.length ? c.notifications.map(n => `<div class="msg-card">
                <div class="msg-head"><div style="display:flex;gap:7px;align-items:center;flex-wrap:wrap"><span class="cell-main">${esc(n.customer)}</span>${pill(n.kind === 'overdue' ? 'overdue' : 'due', titleCase(n.kind))}${pill(n.state)}</div><span class="fine">#${n.id} · ${esc(timeFmt(n.created_at))}</span></div>
                <div class="msg-body">${esc(n.message)}</div>
                <div class="cell-sub" style="margin-top:5px">Delivery #${n.delivery_id || '—'} · ${esc(titleCase(n.delivery_state || '—'))}${n.attempt_count ? ` · ${n.attempt_count} attempt(s)` : ''} · origin ${esc(n.origin)}</div>
              </div>`).join('') : emptyState('No reminders yet', 'Queue a scan above to create notifications and outbox rows atomically.')}
            </div>
          </div>
        </div>

        <div class="card">
          <div class="card-head"><div><h2>Outbox delivery states</h2><div class="sub">The durable queue the worker claims from</div></div></div>
          <div class="card-body">
            <div class="card-scroll">
              ${c.deliveries.length ? `<div class="table-wrap"><table>
                <thead><tr><th>Delivery</th><th>Recipient</th><th>State</th><th>Try</th></tr></thead>
                <tbody>${c.deliveries.slice(0, 14).map(d => `<tr>
                  <td><div class="cell-main">#${d.id} · ${esc(titleCase(d.kind))}</div><div class="cell-sub">${esc(d.customer)} · loan #${d.loan_id}${d.scheduled_for ? ` · scheduled ${esc(dateTimeFmt(d.scheduled_for))}` : ''}</div></td>
                  <td class="mono">${esc(d.recipient || '—')}</td>
                  <td>${pill(d.state)}${d.last_error ? `<div class="cell-sub" title="${esc(d.last_error)}">${esc(String(d.last_error).slice(0, 46))}</div>` : ''}</td>
                  <td class="num">${d.attempt_count}/${d.max_attempts}</td>
                </tr>`).join('')}</tbody></table></div>` : emptyState('Outbox is empty', 'Nothing has been queued for delivery.')}
            </div>
          </div>
        </div>
      </section>`;
  }

  async function openReminderPreview(scope, days) {
    try {
      const preview = await api('/api/reminders/preview', {
        method: 'POST', body: { days_ahead: Number(days), scope, channel: 'inbox' },
      });
      state.preview = { ...preview, scope, days_ahead: Number(days) };
      const items = preview.items || [];
      showModal(`
        <div class="modal-head">
          <div><h2>Preview reminder campaign</h2><p>Scope: <b>${esc(scope)}</b> · horizon: next <b>${days}</b> days · as of ${esc(dateFmt(preview.as_of))}. Nothing is written until you confirm.</p></div>
          <button class="modal-close" data-action="modal-close" aria-label="Close">×</button>
        </div>
        <div class="modal-body">
          <div class="preview-summary">
            <span class="pill">${preview.candidates} candidates</span>
            <span class="pill delivered">${preview.new_count} new</span>
            ${preview.already_reminded ? `<span class="pill archived">${preview.already_reminded} already reminded today</span>` : ''}
          </div>
          ${items.length ? items.map(it => `<div class="preview-item">
            <div class="preview-avatar">${esc(initials(it.customer))}</div>
            <div class="preview-content">
              <div class="preview-top"><span class="preview-name">${esc(it.customer)} <span class="muted">· ${esc(it.phone || it.email || 'no contact')}</span></span><span style="display:flex;gap:6px">${it.already_reminded ? '<span class="pill archived">already sent</span>' : ''}${pill(it.kind === 'overdue' ? 'overdue' : 'due', titleCase(it.kind))}</span></div>
              <div class="preview-msg">${esc(it.body)}</div>
              <div class="preview-meta">Loan #${it.loan_id} · instalment ${it.seq || ''} · ${esc(money(it.amount_minor, 'INR', 2))} outstanding · due ${esc(it.due_date)}${it.planned_trigger_at ? ` · trigger ${esc(dateTimeFmt(it.planned_trigger_at))}` : ''}${it.trigger_reached ? ' (trigger reached)' : ''}</div>
              <div class="preview-actions">
                ${it.whatsapp_url ? `<a class="inbox-action wa" href="${esc(it.whatsapp_url)}" target="_blank" rel="noopener">WhatsApp</a>` : ''}
                <button class="inbox-action" type="button" data-action="copy-message" data-text="${esc(it.body || '')}">Copy</button>
              </div>
            </div>
          </div>`).join('') : emptyState('No candidates', 'There is nobody in this scope and horizon to remind.')}
        </div>
        <div class="modal-foot">
          <div class="hint">Confirming writes each new notification and its queued delivery in <b>one transaction</b>. The worker re-checks the balance before delivering and skips anything already settled. Scheduled rows wait in the outbox until ${esc((state.schedule && state.schedule.reminder_send_time) || '09:00')} ${esc((state.schedule && state.schedule.timezone) || '')} on the trigger day.</div>
          <div class="modal-actions">
            <button class="btn ghost" data-action="modal-close">Cancel</button>
            <button class="btn tiny" data-action="confirm-reminders" data-scheduled="false" ${preview.new_count === 0 ? 'disabled' : ''}>Queue now</button>
            <button class="btn primary" data-action="confirm-reminders" data-scheduled="true" ${preview.new_count === 0 ? 'disabled' : ''}>Schedule ${preview.new_count === 1 ? '1' : preview.new_count}</button>
          </div>
        </div>`);
    } catch (err) {
      toast(err.message, 'bad');
    }
  }
  async function confirmReminders(btn) {
    if (!state.preview) return;
    const { scope, days_ahead } = state.preview;
    const scheduled = btn.dataset.scheduled === 'true';
    btn.disabled = true; btn.textContent = scheduled ? 'Scheduling…' : 'Queueing…';
    try {
      const res = await api('/api/reminders/run', {
        method: 'POST', body: { days_ahead, scope, channel: 'inbox', dry_run: false, scheduled },
      });
      closeModal();
      toast(res.created
        ? (scheduled
          ? `Scheduled ${res.created} reminder${res.created === 1 ? '' : 's'}; worker will send at each trigger time.`
          : `Queued ${res.created} reminder${res.created === 1 ? '' : 's'}; worker will deliver them.`)
        : 'No new reminders — every candidate was already scheduled or reminded.', res.created ? 'good' : '');
      await refreshAllData();
    } catch (err) {
      btn.disabled = false; btn.textContent = 'Try again';
      toast(err.message, 'bad');
    }
  }

  // ── Book ────────────────────────────────────────────────────────────────
  async function loadBook(forceSchema = false) {
    if (!state.schema || forceSchema) state.schema = await api('/api/inspector/schema');
    const table = state.selectedTable || 'customers';
    state.tableRows = await api(`/api/inspector/tables/${table}?limit=100&offset=${state.tableOffset}`);
    if (state.view === 'book') renderBook();
  }
  function schemaTable(name) {
    return (state.schema && state.schema.tables || []).find(t => t.name === name);
  }
  function erdNode(name) {
    const t = schemaTable(name);
    if (!t) return '';
    const pk = new Set(t.columns.filter(c => c.pk).map(c => c.name));
    const fk = new Set(t.columns.filter(c => c.references).map(c => c.name));
    return `<button class="erd-node ${state.selectedTable === name ? 'active' : ''}" data-action="table-select" data-table="${name}" title="${esc(t.description)}">
      <div class="erd-node-top"><span class="erd-node-name">${esc(t.name)}</span><span class="erd-node-count">${t.row_count}</span></div>
      <div class="erd-node-desc">${esc(t.title)}</div>
      <div class="erd-cols">${t.columns.slice(0, 6).map(c => `<span class="col-chip ${pk.has(c.name) ? 'pk' : fk.has(c.name) ? 'fk' : ''}">${pk.has(c.name) ? 'PK ' : fk.has(c.name) ? 'FK ' : ''}${esc(c.name)}</span>`).join('')}${t.columns.length > 6 ? `<span class="col-chip">+${t.columns.length - 6}</span>` : ''}</div>
    </button>`;
  }
  function erdRow(nodes, arrows) {
    return `<div class="erd-row">${nodes.map((name, i) => `${i > 0 ? `<div class="erd-arrow"><b>${arrows[i - 1] && arrows[i - 1].startsWith('←') ? '←' : '→'}</b>${esc((arrows[i - 1] || '').replace('←', ''))}</div>` : ''}${erdNode(name)}`).join('')}</div>`;
  }
  function renderBook() {
    if (state.view !== 'book' || !state.schema || !state.tableRows) return;
    const tables = state.schema.tables;
    const shown = new Set(['customers', 'loans', 'installments', 'payment_allocations', 'payments', 'notifications', 'deliveries', 'device_inbox']);
    const supporting = tables.filter(t => !shown.has(t.name));
    const explorer = state.tableRows;
    const selected = schemaTable(explorer.table);
    const rowsHtml = explorer.rows.length
      ? `<div class="table-wrap"><table class="db-table"><thead><tr>${explorer.columns.map(c => `<th>${esc(c)}</th>`).join('')}</tr></thead><tbody>
          ${explorer.rows.map(row => `<tr>${explorer.columns.map(c => {
            const v = row[c];
            if (v === null || v === undefined) return '<td class="null">NULL</td>';
            const text = String(v);
            return `<td class="${typeof v === 'number' ? 'num' : ''}" title="${esc(text)}">${esc(text)}</td>`;
          }).join('')}</tr>`).join('')}
        </tbody></table></div>`
      : emptyState('This table is empty', 'It will fill as the pipeline runs.');
    const start = explorer.total ? explorer.offset + 1 : 0;
    const end = Math.min(explorer.total, explorer.offset + explorer.rows.length);

    viewEl.innerHTML = `
      <section class="card">
        <div class="card-head"><div><h2>Database map</h2><div class="sub">${tables.length} browsable tables · schema v${state.config ? state.config.schema_version : 2} · SQLite · click any table to inspect real rows</div></div></div>
        <div class="card-body book-top">
          <div class="erd">
            <div><div class="erd-label">Core book · money facts</div>${erdRow(['customers', 'loans', 'installments', 'payment_allocations', 'payments'], ['1:N', '1:N', '1:N', '← 1:N'])}</div>
            <div><div class="erd-label">Reminder pipeline · intent to visible message</div>${erdRow(['notifications', 'deliveries', 'device_inbox'], ['1:1', '1:1'])}</div>
            <div><div class="erd-label">Supporting tables</div><div class="chips" style="margin-top:2px">${supporting.map(t => `<button class="chip" data-action="table-select" data-table="${t.name}">${esc(t.name)} <span style="color:var(--accent2)">${t.row_count}</span></button>`).join('')}</div></div>
          </div>
          <aside class="legend-card">
            <h3>Why this shape?</h3>
            An instalment has no <code>status</code> flag. Its balance is <code>amount − Σ allocations</code>, and state is computed from the business date. A partial payment changes one number; it cannot leave two records disagreeing.
            <ul>
              <li><span class="col-chip pk">PK</span> identity · <span class="col-chip fk">FK</span> relationship</li>
              <li><code>payments</code> is money received; <code>payment_allocations</code> is where it went.</li>
              <li><code>deliveries</code> is the transactional outbox; <code>device_inbox</code> is what a simulated phone sees.</li>
            </ul>
          </aside>
        </div>
      </section>

      <section class="card">
        <div class="card-head"><div><h2>Table explorer</h2><div class="sub">Read-only API, allowlisted tables, newest rows first. No SQL is accepted from the browser.</div></div></div>
        <div class="card-body book-layout">
          <div class="table-list card" style="box-shadow:none;background:rgba(0,0,0,.14)">
            ${tables.map(t => `<button class="table-list-btn ${state.selectedTable === t.name ? 'active' : ''}" data-action="table-select" data-table="${t.name}">
              <span><span style="display:block;font-weight:650">${esc(t.title)}</span><small>${esc(t.name)}</small></span><span class="count">${t.row_count}</span>
            </button>`).join('')}
          </div>
          <div>
            <div class="table-explorer-head">
              <div><h3>${esc(explorer.table)}</h3><p>${esc(selected ? selected.description : '')}</p></div>
              <button class="btn tiny ghost" data-action="refresh-book">Refresh rows</button>
            </div>
            ${rowsHtml}
            <div class="pager">
              <span>Showing ${start}–${end} of ${explorer.total} rows · limit ${explorer.limit}</span>
              <div style="display:flex;gap:7px">
                <button class="btn tiny" data-action="table-page" data-offset="${Math.max(0, explorer.offset - explorer.limit)}" ${explorer.offset <= 0 ? 'disabled' : ''}>← Newer</button>
                <button class="btn tiny" data-action="table-page" data-offset="${explorer.offset + explorer.limit}" ${end >= explorer.total ? 'disabled' : ''}>Older →</button>
              </div>
            </div>
          </div>
        </div>
      </section>`;
  }

  // ── Agent ────────────────────────────────────────────────────────────────
  async function loadAgent() {
    const runsRes = await api('/api/agent/runs?limit=12');
    state.runs = runsRes.rows || [];
    if (!state.activeRunId && state.runs.length) state.activeRunId = state.runs[0].id;
    if (state.activeRunId) {
      try {
        state.agentRun = await api(`/api/agent/runs/${state.activeRunId}`);
        if (['queued', 'running'].includes(state.agentRun.state)) pollAgentRun(state.activeRunId);
      } catch (_) { state.activeRunId = null; state.agentRun = null; }
    }
    const props = await api('/api/proposals?limit=50');
    state.proposalsAll = props.rows || [];
    updateBadges();
    if (state.view === 'agent') renderAgent();
  }
  function proposalDetail(p) {
    const payload = p.payload || {};
    if (p.kind === 'reminder_campaign') {
      return `Scope <code>${esc(payload.scope || '—')}</code> · horizon <code>${payload.days_ahead ?? '—'} days</code> · channel <code>${esc(payload.channel || 'inbox')}</code>${payload.reason ? `<br>Reason: ${esc(payload.reason)}` : ''}`;
    }
    if (p.kind === 'record_payment') {
      return `Loan <code>#${payload.loan_id}</code> · amount <code>${esc(money(payload.amount_minor, 'INR', 2))}</code> · method <code>${esc(payload.method || 'upi')}</code>${payload.reason ? `<br>Reason: ${esc(payload.reason)}` : ''}`;
    }
    return `<code>${esc(JSON.stringify(payload))}</code>`;
  }
  function proposalResult(p) {
    if (!p.result) return '';
    if (p.kind === 'reminder_campaign') {
      return `<div class="proposal-result">Executed: queued <b>${p.result.created ?? 0}</b> new reminder(s), skipped <b>${p.result.skipped_duplicate ?? 0}</b> already reminded today. The worker will deliver queued rows.</div>`;
    }
    if (p.kind === 'record_payment') {
      return `<div class="proposal-result">Executed: payment <b>#${p.result.payment_id ?? '—'}</b> recorded for <b>${esc(money(p.result.received_minor || 0, 'INR', 2))}</b>; ${p.result.applied ? p.result.applied.length : 0} instalment(s) allocated.</div>`;
    }
    return `<div class="proposal-result">${esc(JSON.stringify(p.result))}</div>`;
  }
  function proposalsHTML(proposals) {
    if (!proposals.length) return emptyState('No proposals yet', 'Ask the agent to prepare an overdue reminder campaign and a proposal card will appear here for approval.');
    return `<div class="proposals">${proposals.map(p => `<div class="proposal ${esc(p.state)}">
      <div class="proposal-top"><div><div class="proposal-kind">Proposal #${p.id} · ${esc(titleCase(p.kind))}</div><div class="proposal-summary" style="margin-top:3px">${esc(p.summary)}</div></div>${pill(p.state)}</div>
      <div class="proposal-detail">${proposalDetail(p)}</div>
      ${p.error ? `<div class="proposal-result" style="color:#ff9caf">${esc(p.error)}</div>` : ''}
      ${proposalResult(p)}
      ${p.state === 'pending' ? `<div class="proposal-actions">
        <button class="btn primary tiny" data-action="approve-proposal" data-id="${p.id}">Approve & execute</button>
        <button class="btn danger tiny" data-action="reject-proposal" data-id="${p.id}">Reject</button>
      </div>` : `<div class="fine">${p.executed_at ? `Executed ${esc(timeFmt(p.executed_at))}` : p.decided_at ? `Decided ${esc(timeFmt(p.decided_at))}` : ''}</div>`}
    </div>`).join('')}</div>`;
  }
  function traceHTML(run) {
    if (!run) return emptyState('No run selected', 'Run the agent to see its loop trace.');
    const steps = run.steps_log || [];
    return `
      <div class="run-head">
        <div><div class="run-task">${esc(run.task)}</div><div class="run-meta">Run #${run.id} · ${run.steps} step(s) · ${run.tool_calls} tool call(s) · ${run.stop_reason || run.state}</div></div>
        <div style="display:flex;gap:6px;align-items:center;flex:none">${pill(run.model_mode, run.model_mode === 'scripted' ? 'Scripted' : 'Live LLM')}${pill(run.state)}</div>
      </div>
      ${['queued', 'running'].includes(run.state) ? `<div class="running-line"><span class="spinner"></span>The GenericAgentLoop is working through its tools…</div>` : ''}
      ${run.error ? `<div class="trace-step error">${esc(run.error)}</div>` : ''}
      ${steps.length ? `<div class="trace">${steps.map(s => {
        if (s.type === 'tool_call') {
          return `<div class="trace-step tool_call"><div class="trace-top"><span class="trace-kind">Tool call</span><span class="trace-name">${esc(s.name)}</span></div><pre>${esc(JSON.stringify(s.args || {}, null, 2))}</pre></div>`;
        }
        if (s.type === 'tool_result') {
          return `<div class="trace-step tool_result ${s.ok ? '' : 'bad'}"><div class="trace-top"><span class="trace-kind">${s.ok ? 'Tool result' : 'Tool error'}</span><span class="trace-name">${esc(s.name)}</span></div><details><summary>View returned data</summary><pre>${esc(s.result_text || '')}</pre></details></div>`;
        }
        return `<div class="trace-step error"><div class="trace-top"><span class="trace-kind">${esc(s.type)}</span></div><pre>${esc(s.result_text || '')}</pre></div>`;
      }).join('')}</div>` : (['queued', 'running'].includes(run.state) ? '' : emptyState('No steps recorded', 'This run stopped before calling a tool.'))}
      ${run.final_message ? `<div class="final-answer">${esc(run.final_message)}</div>` : ''}`;
  }
  function renderAgent() {
    if (state.view !== 'agent') return;
    const proposals = [...state.proposalsAll].sort((a, b) => {
      if ((a.state === 'pending') !== (b.state === 'pending')) return a.state === 'pending' ? -1 : 1;
      return b.id - a.id;
    });
    const suggestions = [
      'Who is overdue, and prepare overdue reminders for them.',
      'Summarize collection risk in the next 7 days.',
      'Prepare upcoming reminders for the next 3 days.',
    ];
    const run = state.agentRun;
    viewEl.innerHTML = `
      <section class="agent-layout">
        <div class="card card-pad composer">
          <div class="eyebrow" style="margin-bottom:7px">Ask → decide → act</div>
          <h2 style="font-size:19px;letter-spacing:-.02em;margin-bottom:5px">Let the loop investigate.</h2>
          <p class="muted" style="font-size:12.5px;line-height:1.55;margin-bottom:13px">The agent reads the ledger with tools and prepares proposals. It has no tool that sends a reminder or records a payment.</p>
          <textarea id="agent-task" placeholder="Ask about customers, instalments, overdue balances…">${esc(state.agentDraft)}</textarea>
          <div class="chips">${suggestions.map(s => `<button class="chip" data-action="agent-suggestion" data-task="${esc(s)}">${esc(s)}</button>`).join('')}</div>
          <div class="composer-foot">
            <div class="mode-switch">
              <div class="seg">
                <button class="${state.agentMode === 'scripted' ? 'active' : ''}" data-action="agent-mode" data-mode="scripted">Scripted model</button>
                <button class="${state.agentMode === 'live' ? 'active' : ''}" data-action="agent-mode" data-mode="live">Live local LLM</button>
              </div>
              <span class="fine">${state.agentMode === 'scripted' ? 'Deterministic model, real GenericAgentLoop, grounded answers.' : 'Uses the configured local provider; may be slow or unavailable.'}</span>
            </div>
            <button class="btn primary" data-action="run-agent">Run agent
              <svg viewBox="0 0 24 24" fill="none"><path d="m5 12 13-7-4 14-3-6-6-1Z" stroke="currentColor" stroke-width="1.7" stroke-linejoin="round"/></svg>
            </button>
          </div>
          <div class="agent-note"><b>Architectural rule:</b> prompt + tool schemas + handlers go into <span class="mono">GenericAgentLoop</span>. The renderer records existing loop events; it adds no planner, no memory and no new ReAct machinery.</div>
          ${state.runs.length ? `<div class="run-history"><div class="proposal-kind">Recent runs</div>${state.runs.slice(0, 6).map(r => `<button class="run-history-item ${r.id === state.activeRunId ? 'active' : ''}" data-action="select-run" data-id="${r.id}"><span class="task">#${r.id} · ${esc(r.task)}</span>${pill(r.state)}</button>`).join('')}</div>` : ''}
        </div>

        <div class="card card-pad">
          ${traceHTML(run)}
        </div>
      </section>

      <section class="card">
        <div class="card-head"><div><h2>Action proposals</h2><div class="sub">Proposals do nothing until approved. Approval revalidates the book and uses the same service commands as the UI.</div></div><span class="pill ${proposals.some(p => p.state === 'pending') ? 'pending' : 'archived'}">${proposals.filter(p => p.state === 'pending').length} pending</span></div>
        <div class="card-body">${proposalsHTML(proposals)}</div>
      </section>`;
  }
  function stopAgentPolling() {
    if (state.pollingRun) { clearTimeout(state.pollingRun); state.pollingRun = null; }
  }
  function pollAgentRun(runId) {
    stopAgentPolling();
    const tick = async () => {
      if (state.activeRunId !== runId) return;
      try {
        const run = await api(`/api/agent/runs/${runId}`);
        if (state.activeRunId === runId) {
          state.agentRun = run;
          const list = await api('/api/agent/runs?limit=12');
          state.runs = list.rows || [];
          const props = await api('/api/proposals?limit=50');
          state.proposalsAll = props.rows || [];
          updateBadges();
          if (state.view === 'agent') renderAgent();
        }
        if (['queued', 'running'].includes(run.state)) {
          state.pollingRun = setTimeout(tick, 350);
        } else {
          state.pollingRun = null;
          await loadBadges();
        }
      } catch (err) {
        state.pollingRun = setTimeout(tick, 900);
      }
    };
    state.pollingRun = setTimeout(tick, 200);
  }
  async function runAgent(btn) {
    const textarea = $('#agent-task');
    const task = (textarea ? textarea.value : state.agentDraft || '').trim();
    if (!task) { toast('Write a task for the agent first.', 'bad'); return; }
    state.agentDraft = task;
    btn.disabled = true; btn.textContent = 'Starting…';
    try {
      const run = await api('/api/agent/runs', { method: 'POST', body: { task, mode: state.agentMode } });
      state.activeRunId = run.id;
      state.agentRun = run;
      state.agentDraft = '';
      renderAgent();
      pollAgentRun(run.id);
    } catch (err) {
      toast(err.message, 'bad');
      if (btn) { btn.disabled = false; btn.textContent = 'Run agent'; }
    }
  }
  async function decideProposal(id, decision, btn) {
    btn.disabled = true;
    const oldText = btn.textContent;
    btn.textContent = decision === 'approve' ? 'Executing…' : 'Rejecting…';
    try {
      const res = await api(`/api/proposals/${id}/${decision}`, { method: 'POST' });
      if (decision === 'approve') {
        const made = res.result && res.result.created !== undefined ? ` · ${res.result.created} reminder(s) queued` : '';
        toast(`Proposal #${id} executed${made}.`, 'good');
      } else {
        toast(`Proposal #${id} rejected. Nothing changed.`);
      }
      await refreshAllData();
    } catch (err) {
      toast(err.message, 'bad');
      btn.disabled = false; btn.textContent = oldText;
      await refreshAllData();
    }
  }


  // ── Users (Khata onboarding) ─────────────────────────────────────────────
  async function loadUsers() {
    const res = await api('/api/mobile/users');
    state.users = res.rows || [];
    updateBadges();
    if (state.view === 'users') renderUsers();
  }
  function userSourcePill(source) {
    const s = String(source || 'local');
    if (s === 'signup') return pill('delivered', 'Mobile signup');
    if (s === 'ghostbook') return pill('running', 'GhostBook import');
    if (s === 'demo') return pill('scripted', 'Demo');
    return pill('upcoming', titleCase(s));
  }
  function renderUsers() {
    if (state.view !== 'users') return;
    const users = state.users || [];
    const signups = users.filter(u => u.source === 'signup').length;
    const pinSet = users.filter(u => u.credential_set).length;
    const imported = users.filter(u => u.source === 'ghostbook').length;
    viewEl.innerHTML = `
      <div class="metric-grid">
        <section class="card metric"><div class="metric-top"><span class="metric-label">Khata users</span></div><div class="metric-value">${users.length}</div><div class="metric-foot">Accounts on this server database</div></section>
        <section class="card metric teal"><div class="metric-top"><span class="metric-label">Mobile signups</span></div><div class="metric-value">${signups}</div><div class="metric-foot">Self-registered in the Khata app</div></section>
        <section class="card metric"><div class="metric-top"><span class="metric-label">PIN protected</span></div><div class="metric-value">${pinSet}</div><div class="metric-foot">Chose their own PIN (rest use last-4)</div></section>
        <section class="card metric warn"><div class="metric-top"><span class="metric-label">GhostBook accounts</span></div><div class="metric-value">${imported}</div><div class="metric-foot">Created by backup import</div></section>
      </div>
      <section class="card">
        <div class="card-head"><div><h2>Joined LedgerBook (Khata)</h2><div class="sub">A new signup appears here the moment it is saved on the server. Open <a href="/mobile" target="_blank" rel="noopener">the Khata app ↗</a>, create an account, then refresh this page to watch the row arrive.</div></div></div>
        <div class="card-body">
          ${users.length ? `<div class="table-wrap"><table>
            <thead><tr><th>Name</th><th>Phone number</th><th>Date joined</th><th>Joined via</th><th>PIN</th><th class="num">Logins</th><th class="num">Loans</th><th class="num">Amount transferred</th></tr></thead>
            <tbody>${users.map(u => `<tr>
              <td><span class="cell-main">${esc(u.display_name || u.customer || '—')}</span><div class="cell-sub">Customer #${esc(u.customer_id)} · ${esc(titleCase(u.party_type || 'customer'))}</div></td>
              <td class="mono">${esc(u.phone || u.phone_normalized || '—')}</td>
              <td>${esc(dateTimeFmt(u.joined_at || u.created_at))}</td>
              <td>${userSourcePill(u.source)}</td>
              <td>${u.credential_set ? pill('delivered', 'PIN set') : pill('due', 'Last-4 default')}</td>
              <td class="num">${esc(u.login_count ?? 0)}<div class="cell-sub">${u.last_login_at ? 'last ' + esc(dateTimeFmt(u.last_login_at)) : 'never'}</div></td>
              <td class="num">${esc(u.loan_count ?? 0)}</td>
              <td class="num amount">${esc(money(u.amount_transferred_minor || 0, 'INR', 2))}</td>
            </tr>`).join('')}</tbody></table></div>`
          : `<div class="empty"><strong>No Khata users yet</strong>Share the mobile app link and ask someone to create an account — they will appear here instantly.</div>`}
        </div>
      </section>`;
  }

  // ── Devices ──────────────────────────────────────────────────────────────
  async function loadDevices() {
    const res = await api('/api/devices');
    state.devices = res.rows || [];
    updateBadges();
    if (state.view === 'devices') renderDevices(res);
  }
  function phoneHTML(device, asOf) {
    const inbox = [...(device.inbox || [])].reverse();
    const messages = inbox.map(item => {
      const balance = item.balance_minor || 0;
      const paid = balance <= 0;
      const overdue = item.kind === 'overdue' || item.state === 'overdue';
      const paying = state.paying.has(`${device.token}:${item.installment_id}`);
      return `<div class="bubble ${overdue ? 'overdue' : ''}">
        <div class="bubble-top"><span>${esc(titleCase(item.kind))}</span><span class="bubble-time">${esc(timeFmt(item.created_at))}</span></div>
        ${esc(item.body)}
        ${paid ? `<div class="bubble-paid">✓ Settled on this book</div>` : `<button class="bubble-pay" data-action="pay-installment" data-token="${esc(device.token)}" data-loan="${item.loan_id}" data-installment="${item.installment_id}" data-amount="${balance}" ${paying ? 'disabled' : ''}>${paying ? 'Processing payment…' : `Pay ${esc(money(balance, item.currency || 'INR', 2))}`}</button>`}
      </div>`;
    }).join('');
    return `<div class="phone-wrap">
      <div class="phone"><div class="phone-screen">
        <div class="phone-notch"></div>
        <div class="phone-status"><span>${esc(asOf ? dateFmt(asOf).replace(/,?\s*\d{4}$/, '') : 'Today')}</span><span>5G · ${esc(device.label || 'Demo phone')}</span></div>
        <div class="phone-head">
          <div class="phone-avatar">${esc(initials(device.customer))}</div>
          <div><div class="phone-name">${esc(device.customer)}</div><div class="phone-sub">${esc(device.phone || 'fictional contact')}</div></div>
          <span class="phone-app">Local inbox</span>
        </div>
        <div class="phone-feed">${messages || `<div class="phone-empty"><b>◌</b>No messages yet.<br>Queue a reminder and the worker will deliver it here.</div>`}</div>
        <div class="phone-foot"><img class="phone-foot-mark" src="/static/ledgerbook-mark.svg" alt=""> LedgerBook · Simulated end device · payments apply oldest-first (FIFO) on the loan</div>
      </div></div>
      <div class="phone-caption">Customer #${device.customer_id} · <a href="/device/${encodeURIComponent(device.token)}" target="_blank" rel="noopener">open standalone phone page ↗</a></div>
    </div>`;
  }
  function renderDevices(res) {
    if (state.view !== 'devices') return;
    const devices = state.devices;
    const totalMessages = devices.reduce((n, d) => n + (d.inbox || []).length, 0);
    const asOf = state.portfolio ? state.portfolio.as_of : '';
    viewEl.innerHTML = `
      <section class="card"><div class="device-notice">
        <svg viewBox="0 0 24 24" fill="none"><rect x="5" y="10" width="14" height="10" rx="2.5" stroke="currentColor" stroke-width="1.7"/><path d="M8 10V7.5a4 4 0 0 1 8 0V10" stroke="currentColor" stroke-width="1.7"/></svg>
        <div><strong>Simulated end devices · no SMS or external carrier connected.</strong> Each bubble arrived through <b>notification → transactional outbox → worker → revalidation → local inbox adapter</b>. Paying here records a simulated payment through the device API; it moves no real money. ${totalMessages} message${totalMessages === 1 ? '' : 's'} across ${devices.length} device${devices.length === 1 ? '' : 's'}.</div>
      </div></section>
      ${devices.length ? `<section class="device-grid">${devices.map(d => phoneHTML(d, asOf)).join('')}</section>` : `<section class="card">${emptyState('No devices', 'Seed the demo book to create simulated phones.')}</section>`}`;
  }
  async function payInstallment(btn) {
    const { token, loan, installment, amount } = btn.dataset;
    const key = `${token}:${installment}`;
    if (state.paying.has(key)) return;
    state.paying.add(key);
    btn.disabled = true; btn.textContent = 'Processing payment…';
    const idem = (crypto.randomUUID && crypto.randomUUID()) || `pay-${Date.now()}-${Math.random().toString(16).slice(2)}`;
    try {
      const res = await api(`/api/device/${encodeURIComponent(token)}/payments`, {
        method: 'POST',
        headers: { 'Idempotency-Key': idem },
        body: { loan_id: Number(loan), installment_id: Number(installment), amount_minor: Number(amount), method: 'demo-upi' },
      });
      toast(`Payment #${res.payment_id} recorded · ${money(res.received_minor, 'INR', 2)} applied.`, 'good');
      state.paying.delete(key);
      await refreshAllData();
    } catch (err) {
      state.paying.delete(key);
      toast(err.message, 'bad');
      renderDevices({});
    }
  }

  // ── global actions ───────────────────────────────────────────────────────
  async function advanceDay() {
    try {
      const res = await api('/api/demo/advance', { method: 'POST', body: { days: 1 } });
      toast(`Business date is now ${dateFmt(res.business_date)}. The worker will schedule upcoming reminders at their day-before trigger.`, 'good');
      await refreshAllData();
    } catch (err) {
      toast(err.status === 403 ? 'Advance is available on the demo server (python -m business demo).' : err.message, 'bad');
    }
  }

  document.addEventListener('click', async (event) => {
    const nav = event.target.closest('.nav-btn[data-view]');
    if (nav) { setView(nav.dataset.view); return; }
    if (event.target.classList.contains('modal-overlay')) { closeModal(); return; }
    const el = event.target.closest('[data-action]');
    if (!el) return;
    const action = el.dataset.action;
    if (action === 'refresh') { setLoading(); await refreshAllData(); return; }
    if (action === 'advance') { await advanceDay(); return; }
    if (action === 'scan-top') { await openReminderPreview('upcoming', state.collections.days || 7); return; }
    if (action === 'goto-collections') { setView('collections'); return; }
    if (action === 'goto-devices') { setView('devices'); return; }
    if (action === 'modal-close') { closeModal(); return; }
    if (action === 'preview-reminders') { await openReminderPreview(el.dataset.scope, el.dataset.days); return; }
    if (action === 'confirm-reminders') { await confirmReminders(el); return; }
    if (action === 'save-schedule') { await saveSchedule(el); return; }
    if (action === 'collection-scope') {
      state.collections.scope = el.dataset.scope; await loadCollections(); return;
    }
    if (action === 'collection-days') {
      state.collections.days = Number(el.value); await loadCollections(); return;
    }
    if (action === 'table-select') {
      state.selectedTable = el.dataset.table; state.tableOffset = 0; setLoading();
      try { await loadBook(); document.querySelector('main')?.scrollTo({ top: 0, behavior: 'smooth' }); } catch (err) { toast(err.message, 'bad'); }
      return;
    }
    if (action === 'refresh-book') { setLoading(); await loadBook(true); return; }
    if (action === 'table-page') { state.tableOffset = Number(el.dataset.offset); setLoading(); await loadBook(); return; }
    if (action === 'agent-mode') { state.agentMode = el.dataset.mode; renderAgent(); return; }
    if (action === 'agent-suggestion') {
      state.agentDraft = el.dataset.task;
      const ta = $('#agent-task'); if (ta) ta.value = state.agentDraft;
      return;
    }
    if (action === 'run-agent') { await runAgent(el.closest('button')); return; }
    if (action === 'select-run') {
      state.activeRunId = Number(el.dataset.id); stopAgentPolling();
      try {
        state.agentRun = await api(`/api/agent/runs/${state.activeRunId}`);
        renderAgent();
        if (['queued', 'running'].includes(state.agentRun.state)) pollAgentRun(state.activeRunId);
      } catch (err) { toast(err.message, 'bad'); }
      return;
    }
    if (action === 'approve-proposal') { await decideProposal(el.dataset.id, 'approve', el); return; }
    if (action === 'reject-proposal') { await decideProposal(el.dataset.id, 'reject', el); return; }
    if (action === 'pay-installment') { await payInstallment(el); return; }
    if (action === 'copy-message') { copyMessage(el.dataset.text || ''); return; }
  });

  document.addEventListener('input', (event) => {
    if (event.target && event.target.id === 'agent-task') state.agentDraft = event.target.value;
  });
  document.addEventListener('change', (event) => {
    if (event.target && event.target.id === 'collection-days') {
      state.collections.days = Number(event.target.value); loadCollections();
    }
  });

  // ── live event stream ────────────────────────────────────────────────────
  function connectEvents() {
    if (!window.EventSource) return;
    const source = new EventSource('/api/events/stream');
    source.addEventListener('domain', (event) => {
      try {
        const item = JSON.parse(event.data);
        if (!state.events.some(e => e.id === item.id)) state.events.unshift(item);
        state.events = state.events.slice(0, 80);
        scheduleRefresh();
      } catch (_) { /* ignore malformed event */ }
    });
    source.onerror = () => { /* EventSource reconnects with Last-Event-ID */ };
  }

  // ── static shell events ──────────────────────────────────────────────────
  $('#refresh-btn').addEventListener('click', async () => { setLoading(); await refreshAllData(); toast('Refreshed from SQLite.'); });
  $('#advance-top').addEventListener('click', advanceDay);
  $('#advance-side').addEventListener('click', advanceDay);
  $('#scan-top').addEventListener('click', () => openReminderPreview('upcoming', state.collections.days || 7));
  $('#nav-proposals').addEventListener('click', (e) => { e.stopPropagation(); setView('agent'); });

  async function init() {
    const hash = location.hash.replace('#', '');
    if (PAGE_META[hash]) state.view = hash;
    setActiveNav();
    setLoading();
    connectEvents();
    await refreshAllData();
    setInterval(renderSideClock, 1000);
    setInterval(() => { if (!document.hidden) refreshAllData(); }, 12000); // safety net if SSE is unavailable
  }
  init().catch(err => { viewEl.innerHTML = errorState(err); });
})();
