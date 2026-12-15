(() => {
  'use strict';
  const page = document.getElementById('device-page');
  const token = decodeURIComponent(location.pathname.split('/').filter(Boolean).pop() || '');
  const paying = new Set();
  const BRAND_BAR = `<header class="dp-brandbar">
    <img src="/static/ledgerbook-mark.svg" alt="LedgerBook open-ledger mark">
    <span class="dp-brand-word" aria-label="LedgerBook"><span class="dp-brand-ledger">Ledger</span><span class="dp-brand-book">Book</span></span>
    <span class="dp-brand-edition">Device inbox</span>
  </header>`;

  function esc(v) {
    return String(v ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  }
  function money(minor, currency = 'INR') {
    try {
      return new Intl.NumberFormat('en-IN', { style: 'currency', currency, minimumFractionDigits: 2 }).format(Number(minor || 0) / 100);
    } catch (_) { return `${currency} ${(Number(minor || 0) / 100).toFixed(2)}`; }
  }
  function titleCase(s) { return String(s || '').replace(/_/g, ' ').replace(/\b\w/g, c => c.toUpperCase()); }
  function initials(name) { return String(name || '?').split(/\s+/).filter(Boolean).slice(0, 2).map(p => p[0]).join('').toUpperCase(); }
  function clockTime(ts) {
    const d = new Date(String(ts || '').includes('T') ? ts : `${ts}Z`);
    if (Number.isNaN(d.getTime())) return '';
    return d.toLocaleTimeString('en-IN', { hour: '2-digit', minute: '2-digit', hour12: false });
  }
  async function api(path, options = {}) {
    const opts = { ...options, headers: { ...(options.headers || {}) } };
    if (opts.body) { opts.headers['Content-Type'] = 'application/json'; opts.body = JSON.stringify(opts.body); }
    const res = await fetch(path, opts);
    let data = null;
    try { data = await res.json(); } catch (_) { data = null; }
    if (!res.ok) {
      let msg = data && (data.error || data.detail);
      if (Array.isArray(msg)) msg = msg.map(m => m.msg || '').join('; ');
      throw new Error(msg || `Request failed (${res.status})`);
    }
    return data;
  }
  function render(data) {
    const customer = data.customer || {};
    const messages = [...(data.messages || [])].reverse();
    page.innerHTML = `
      ${BRAND_BAR}
      <header class="dp-head">
        <div class="dp-avatar">${esc(initials(customer.name))}</div>
        <div><div class="dp-name">${esc(customer.name || 'Device')}</div><div class="dp-sub">${esc(customer.phone || 'demo contact')} · simulated</div></div>
        <span class="dp-badge">Local inbox</span>
      </header>
      <div class="dp-feed">
        <div class="dp-date">As of ${esc(data.as_of || '—')}</div>
        ${messages.length ? messages.map(item => {
          const balance = item.balance_minor || 0;
          const overdue = item.kind === 'overdue' || item.state === 'overdue';
          const key = String(item.installment_id);
          return `<div class="dp-bubble ${overdue ? 'overdue' : ''}">
            <div class="dp-bubble-top"><span>${esc(titleCase(item.kind))}</span><span class="dp-time">${esc(clockTime(item.created_at))}</span></div>
            ${esc(item.body)}
            ${balance > 0
              ? `<button class="dp-pay" data-pay="${item.installment_id}" data-loan="${item.loan_id}" data-amount="${balance}" ${paying.has(key) ? 'disabled' : ''}>${paying.has(key) ? 'Processing payment…' : `Pay ${esc(money(balance, item.currency || 'INR'))}`}</button>`
              : `<div class="dp-paid">✓ Settled on this book</div>`}
          </div>`;
        }).join('') : `<div class="dp-empty"><b>◌</b>No messages yet.<br>A reminder queued on the ledger will appear here after the outbox worker delivers it.</div>`}
      </div>
      <footer class="dp-foot">Simulated end device · no carrier or real money is connected.<br>Payments apply oldest-first across the loan through the same local HTTP API as the control room.</footer>`;
  }
  async function load(silent = false) {
    try {
      const data = await api(`/api/device/${encodeURIComponent(token)}/inbox`);
      document.title = `LedgerBook · ${data.customer.name}`;
      render(data);
    } catch (err) {
      if (!silent) page.innerHTML = `${BRAND_BAR}<div class="dp-error"><b>This device page could not load.</b><br>${esc(err.message)}</div><footer class="dp-foot" style="margin-top:auto"><a href="/" style="color:var(--accent2)">Open ledgerbook</a></footer>`;
    }
  }
  page.addEventListener('click', async (event) => {
    const btn = event.target.closest('[data-pay]');
    if (!btn) return;
    const id = btn.dataset.pay;
    if (paying.has(id)) return;
    paying.add(id);
    btn.disabled = true; btn.textContent = 'Processing payment…';
    const key = (crypto.randomUUID && crypto.randomUUID()) || `pay-${Date.now()}-${Math.random().toString(16).slice(2)}`;
    try {
      await api(`/api/device/${encodeURIComponent(token)}/payments`, {
        method: 'POST', headers: { 'Idempotency-Key': key },
        body: { loan_id: Number(btn.dataset.loan), installment_id: Number(id), amount_minor: Number(btn.dataset.amount), method: 'demo-upi' },
      });
      paying.delete(id);
      await load();
    } catch (err) {
      paying.delete(id);
      await load();
      const note = document.createElement('div');
      note.className = 'dp-error'; note.textContent = err.message;
      page.prepend(note);
    }
  });
  load();
  setInterval(() => { if (!document.hidden) load(true); }, 3500);
})();
