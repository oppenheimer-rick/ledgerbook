"use strict";
/* GhostBook 2.5 owner app — server-backed UI on LedgerBook.
   All balances, schedules, settlement maths and report totals come from the
   Python backend (/api/ghostbook). This file is presentation + API wiring. */

const S='<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">';
const I = {
  ghost:'<svg viewBox="0 0 24 24"><path fill="#fff" d="M12 2.5a7.5 7.5 0 0 0-7.5 7.5v10.2c0 .8.9 1.2 1.5.7l1.3-1.1 1.4 1.2a1 1 0 0 0 1.3 0L12 19.8l2 1.2a1 1 0 0 0 1.3 0l1.4-1.2 1.3 1.1c.6.5 1.5.1 1.5-.7V10A7.5 7.5 0 0 0 12 2.5z"/><ellipse cx="9.3" cy="10" rx="1.3" ry="1.7" fill="#2a1a7a"/><ellipse cx="14.7" cy="10" rx="1.3" ry="1.7" fill="#2a1a7a"/></svg>',
  home:S+'<path d="M3 11l9-7 9 7v9a1 1 0 0 1-1 1h-5v-6H9v6H4a1 1 0 0 1-1-1z"/></svg>',
  book:S+'<path d="M4 4h11a3 3 0 0 1 3 3v13H7a3 3 0 0 1-3-3z"/><path d="M4 17a3 3 0 0 1 3-3h11M8 8h6"/></svg>',
  loan:S+'<rect x="2.5" y="6" width="19" height="13" rx="2.5"/><circle cx="12" cy="12.5" r="2.6"/><path d="M6 9.5v6M18 9.5v6"/></svg>',
  more:S+'<circle cx="5" cy="12" r="1.5"/><circle cx="12" cy="12" r="1.5"/><circle cx="19" cy="12" r="1.5"/></svg>',
  gear:S+'<circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.7 1.7 0 0 0 .3 1.8l.1.1a2 2 0 1 1-2.8 2.8l-.1-.1a1.7 1.7 0 0 0-1.8-.3 1.7 1.7 0 0 0-1 1.5V21a2 2 0 1 1-4 0v-.1a1.7 1.7 0 0 0-1.1-1.5 1.7 1.7 0 0 0-1.8.3l-.1.1a2 2 0 1 1-2.8-2.8l.1-.1a1.7 1.7 0 0 0 .3-1.8 1.7 1.7 0 0 0-1.5-1H3a2 2 0 1 1 0-4h.1a1.7 1.7 0 0 0 1.5-1.1 1.7 1.7 0 0 0-.3-1.8l-.1-.1a2 2 0 1 1 2.8-2.8l.1.1a1.7 1.7 0 0 0 1.8.3H9a1.7 1.7 0 0 0 1-1.5V3a2 2 0 1 1 4 0v.1a1.7 1.7 0 0 0 1 1.5 1.7 1.7 0 0 0 1.8-.3l.1-.1a2 2 0 1 1 2.8 2.8l-.1.1a1.7 1.7 0 0 0-.3 1.8V9a1.7 1.7 0 0 0 1.5 1H21a2 2 0 1 1 0 4h-.1a1.7 1.7 0 0 0-1.5 1z"/></svg>',
  back:'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M15 18l-6-6 6-6"/></svg>',
  plus:'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.6" stroke-linecap="round"><path d="M12 5v14M5 12h14"/></svg>',
  search:S+'<circle cx="11" cy="11" r="7"/><path d="M20 20l-3.5-3.5"/></svg>',
  dots:'<svg viewBox="0 0 24 24" fill="currentColor"><circle cx="12" cy="5" r="2"/><circle cx="12" cy="12" r="2"/><circle cx="12" cy="19" r="2"/></svg>',
  wa:S+'<path d="M21 11.5a8.4 8.4 0 0 1-12.4 7.4L3 20.5l1.6-5.4A8.4 8.4 0 1 1 21 11.5z"/></svg>',
  sms:S+'<rect x="3" y="4" width="18" height="14" rx="3"/><path d="M8 21l3-3"/><path d="M7 9h10M7 13h6"/></svg>',
  call:S+'<path d="M22 16.9v3a2 2 0 0 1-2.2 2 19.8 19.8 0 0 1-8.6-3.1 19.5 19.5 0 0 1-6-6A19.8 19.8 0 0 1 2.1 4.2 2 2 0 0 1 4.1 2h3a2 2 0 0 1 2 1.7c.1.9.4 1.8.7 2.7a2 2 0 0 1-.5 2.1L8 9.8a16 16 0 0 0 6 6l1.3-1.3a2 2 0 0 1 2.1-.4c.9.3 1.8.6 2.7.7a2 2 0 0 1 1.7 2z"/></svg>',
  share:S+'<circle cx="18" cy="5" r="3"/><circle cx="6" cy="12" r="3"/><circle cx="18" cy="19" r="3"/><path d="M8.6 13.5l6.8 4M15.4 6.5l-6.8 4"/></svg>',
  chart:S+'<path d="M4 20V10M10 20V4M16 20v-7M22 20H2"/></svg>',
  lock:S+'<rect x="4" y="11" width="16" height="10" rx="2"/><path d="M8 11V7a4 4 0 0 1 8 0v4"/></svg>',
  store:S+'<path d="M3 9l1.5-5h15L21 9M3 9v11h18V9M3 9h18M9 20v-6h6v6"/></svg>',
  up:S+'<path d="M12 16V4M7 9l5-5 5 5M4 20h16"/></svg>',
  down:S+'<path d="M12 4v12M7 11l5 5 5-5M4 20h16"/></svg>',
  trash:S+'<path d="M3 6h18M8 6V4h8v2M6 6l1 14h10l1-14"/></svg>',
  info:S+'<circle cx="12" cy="12" r="9"/><path d="M12 11v6M12 7.5v.5"/></svg>',
  csv:S+'<path d="M14 3H6a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V9z"/><path d="M14 3v6h6M8 13h8M8 17h8"/></svg>',
  bell:S+'<path d="M18 8a6 6 0 0 0-12 0c0 7-3 9-3 9h18s-3-2-3-9M13.7 21a2 2 0 0 1-3.4 0"/></svg>',
  calc:S+'<rect x="4" y="2.5" width="16" height="19" rx="2.5"/><path d="M8 7h8M8 12h.01M12 12h.01M16 12h.01M8 16h.01M12 16h.01M16 16h.01"/></svg>',
  cal:S+'<rect x="3" y="5" width="18" height="16" rx="2.5"/><path d="M3 10h18M8 3v4M16 3v4"/></svg>',
  msg:S+'<path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/></svg>',
  upi:S+'<path d="M4 12l5-8 3 5-3 5zM12 9l5-5v16l-5-5z"/></svg>',
  imp:S+'<path d="M12 3v12M7 10l5 5 5-5"/><path d="M4 17v2a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-2"/></svg>',
  check:'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round"><path d="M5 12l5 5L20 7"/></svg>'
};
const emptyGhost = '<svg viewBox="0 0 24 24"><path fill="#2a2450" d="M12 2.5a7.5 7.5 0 0 0-7.5 7.5v10.2c0 .8.9 1.2 1.5.7l1.3-1.1 1.4 1.2a1 1 0 0 0 1.3 0L12 19.8l2 1.2a1 1 0 0 0 1.3 0l1.4-1.2 1.3 1.1c.6.5 1.5.1 1.5-.7V10A7.5 7.5 0 0 0 12 2.5z"/><ellipse cx="9.3" cy="10" rx="1.2" ry="1.6" fill="#7c5cff"/><ellipse cx="14.7" cy="10" rx="1.2" ry="1.6" fill="#7c5cff"/></svg>';

/* ================= API + state ================= */
const API = '/api/ghostbook';
const state = {
  settings: null,
  dashboard: null,
  tab: 'customer',
  searchQ: '',
  loanFilter: 'active',
  loanQ: '',
  collDays: 7,
  loanTab: 'schedule',
  calc: {principal: '100000', rateType: 'reducing', rate: '12', rateUnit: 'year', freq: 'monthly', count: '12'},
  report: {range: 'month', type: 'all', from: '', to: ''}
};
const loanCache = new Map();
let lf = null;
let lfPreviewSeq = 0, calcSeq = 0, renderSeq = 0;
let khataCache = null, loansCache = null;

async function api(path, opts = {}) {
  const init = {method: opts.method || 'GET', headers: Object.assign({}, opts.headers || {})};
  if (opts.body !== undefined) {
    init.headers['Content-Type'] = 'application/json';
    init.body = JSON.stringify(opts.body);
  }
  let res;
  try {
    res = await fetch(API + path, init);
  } catch (e) {
    throw new Error('Network error. Check your connection and try again.');
  }
  const ct = res.headers.get('content-type') || '';
  let data;
  if (ct.includes('application/json')) {
    data = await res.json();
  } else {
    data = await res.text();
  }
  if (!res.ok) {
    let detail = data && typeof data === 'object' ? data.detail : data;
    if (Array.isArray(detail)) detail = detail.map(d => d.msg || JSON.stringify(d)).join('; ');
    if (detail && typeof detail === 'object') detail = detail.message || JSON.stringify(detail);
    throw new Error(detail || `Request failed (${res.status})`);
  }
  return data;
}

async function loadShell() {
  const [settings, dashboard] = await Promise.all([api('/settings'), api('/dashboard')]);
  state.settings = settings;
  state.dashboard = dashboard;
  cacheLoans(dashboard.overdue || []);
  cacheLoans(dashboard.due_today || []);
}
function cacheLoans(items) {
  for (const item of items || []) {
    if (item && item.id != null && item.borrower) loanCache.set(Number(item.id), item);
  }
}

/* ================= formatting / helpers ================= */
const $ = s => document.querySelector(s);
const $$ = s => Array.from(document.querySelectorAll(s));
const esc = s => String(s == null ? '' : s).replace(/[&<>"']/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
const METHODS = ['Cash', 'UPI', 'Bank', 'Cheque'];
function isoOf(d) { const x = new Date(d.getTime()); x.setMinutes(x.getMinutes() - x.getTimezoneOffset()); return x.toISOString().slice(0, 10); }
function today() { return (state.dashboard && state.dashboard.as_of) || isoOf(new Date()); }
function isoAdd(iso, days) { const [y, m, d] = iso.split('-').map(Number); return new Date(Date.UTC(y, m - 1, d + days)).toISOString().slice(0, 10); }
function isoAddMonths(iso, k) {
  const [y, m, d] = iso.split('-').map(Number);
  const last = new Date(Date.UTC(y, m - 1 + k + 1, 0)).getUTCDate();
  return new Date(Date.UTC(y, m - 1 + k, Math.min(d, last))).toISOString().slice(0, 10);
}
function daysBetween(a, b) {
  const p = s => { const [y, m, d] = s.split('-').map(Number); return Date.UTC(y, m - 1, d); };
  return Math.round((p(b) - p(a)) / 86400000);
}
function rupees(paise) {
  const v = Math.abs(Number(paise) || 0) / 100;
  return '₹' + v.toLocaleString('en-IN', {minimumFractionDigits: v % 1 ? 2 : 0, maximumFractionDigits: 2});
}
function toPaise(str) {
  const raw = String(str == null ? '' : str).replace(/[,₹\s]/g, '');
  if (raw === '') return 0;
  const n = parseFloat(raw);
  return isFinite(n) && n >= 0 ? Math.round(n * 100) : NaN;
}
function fmtDate(iso) {
  if (!iso) return '';
  const [y, m, d] = String(iso).slice(0, 10).split('-').map(Number);
  if (!y || !m || !d) return String(iso);
  return new Date(y, m - 1, d).toLocaleDateString('en-IN', {day: 'numeric', month: 'short', year: 'numeric'});
}
function fmtShort(iso) {
  if (!iso) return '';
  const [y, m, d] = String(iso).slice(0, 10).split('-').map(Number);
  if (!y || !m || !d) return String(iso);
  return new Date(y, m - 1, d).toLocaleDateString('en-IN', {day: 'numeric', month: 'short'});
}
function relDay(iso) {
  if (!iso) return '';
  const n = daysBetween(today(), String(iso).slice(0, 10));
  if (n === 0) return 'today';
  if (n === 1) return 'tomorrow';
  if (n === -1) return 'yesterday';
  return n > 0 ? `in ${n} days` : `${-n} days ago`;
}
function agoDate(iso) {
  if (!iso) return 'No activity yet';
  const n = daysBetween(String(iso).slice(0, 10), today());
  if (n <= 0) return 'Today';
  if (n === 1) return 'Yesterday';
  if (n < 30) return `${n} days ago`;
  return fmtDate(iso);
}
function shortAmt(minor) {
  const v = Number(minor || 0) / 100;
  if (v >= 1e7) return '₹' + (v / 1e7).toFixed(1) + 'Cr';
  if (v >= 1e5) return '₹' + (v / 1e5).toFixed(1) + 'L';
  if (v >= 1e3) return '₹' + (v / 1e3).toFixed(1) + 'k';
  return '₹' + Math.round(v);
}
function plural(n, w, ws) { return n + ' ' + (n === 1 ? w : (ws || w + 's')); }
function typeName(t, pluralForm) { return t === 'supplier' ? (pluralForm ? 'Suppliers' : 'Supplier') : (pluralForm ? 'Customers' : 'Customer'); }
function cleanPhone(p) {
  let d = String(p || '').replace(/\D/g, '');
  if (d.length === 10) d = '91' + d;
  if (d.length === 11 && d[0] === '0') d = '91' + d.slice(1);
  return d;
}
function balText(b) {
  if (!b) return {cls: '', label: 'Settled'};
  return b > 0 ? {cls: 'get', label: "You'll get"} : {cls: 'give', label: "You'll give"};
}
const COLORS = ['#7c5cff', '#e0569b', '#1fa59a', '#e08a2c', '#4b7bec', '#9b59b6', '#16a085', '#d35454'];
function avatar(name, size) {
  const n = String(name || '?').trim() || '?';
  const parts = n.split(/\s+/);
  const ini = ((parts[0] || '?')[0] + (parts.length > 1 ? parts[parts.length - 1][0] : '')).toUpperCase();
  let h = 0; for (const c of n) h = (h * 31 + c.charCodeAt(0)) >>> 0;
  const st = size ? `width:${size}px;height:${size}px;font-size:${Math.round(size * .38)}px;` : '';
  return `<div class="av" style="${st}background:${COLORS[h % COLORS.length]}">${esc(ini)}</div>`;
}
const FREQ = {monthly: 'Monthly', weekly: 'Weekly', daily: 'Daily'};
const FREQ1 = {monthly: 'month', weekly: 'week', daily: 'day'};

/* Backend loan row -> view helper (no schedule maths in JS). */
function lv(L) {
  return {
    closed: L.status === 'closed',
    outstanding: L.outstanding_minor,
    paid: L.paid_minor,
    overdue: L.overdue_minor,
    dueToday: L.due_today_minor,
    overCount: L.over_count || 0,
    daysOver: L.days_over || 0,
    next: L.next || null,
    pct: L.pct || 0,
    emi: L.emi_minor,
    totalInt: L.total_interest_minor,
    intColl: L.interest_collected_minor,
    charges: L.charges_minor,
    chargesDue: L.charges_due_minor,
    waived: L.waived_minor || 0,
    total: L.total_minor,
    payable: L.payable_minor,
    last: L.last_due_date,
    closedOn: L.closed_on
  };
}
function loanBadge(L) {
  if (L.status === 'closed') return '<span class="pill p-closed">Closed</span>';
  if (L.overdue_minor > 0) return `<span class="pill p-over">Overdue ${L.days_over || 0}d</span>`;
  if (L.due_today_minor > 0) return '<span class="pill p-today">Due today</span>';
  return '<span class="pill p-up">Active</span>';
}
function loanTermsText(L) {
  const rate = L.rate_type === 'none' ? 'No interest'
    : `${+L.rate}% ${L.rate_type === 'flat' ? 'flat' : 'reducing'} / ${L.rate_unit === 'year' ? 'year' : 'month'}`;
  return `${rupees(L.principal_minor)} · ${rate} · ${plural(L.count, FREQ1[L.freq] === 'day' ? 'day' : FREQ1[L.freq])}`;
}
function borrowerOf(L) { return (L && L.borrower) || {id: L && L.customer_id, name: 'Unknown', phone: ''}; }

/* ================= native bridges ================= */
const N = window.GhostNative;
function openExternal(url) { if (N && N.open) N.open(url); else window.open(url, '_blank'); }
function shareText(text) {
  if (N && N.share) return N.share(text);
  if (navigator.share) return navigator.share({text}).catch(() => {});
  copyText(text);
}
function copyText(text) {
  const ta = document.createElement('textarea'); ta.value = text; document.body.appendChild(ta); ta.select();
  try { document.execCommand('copy'); toast('Copied to clipboard'); } catch (e) { toast('Copy failed'); }
  ta.remove();
}
function saveFile(name, mime, content) {
  if (N && N.saveFile) { N.saveFile(name, mime, content); return; }
  const a = document.createElement('a'); const u = URL.createObjectURL(new Blob([content], {type: mime}));
  a.href = u; a.download = name; document.body.appendChild(a); a.click(); a.remove(); setTimeout(() => URL.revokeObjectURL(u), 2000);
  toast('Downloaded ' + name);
}
window.onNativeSaved = ok => toast(ok ? 'Saved to your phone' : 'Not saved');
function whatsapp(phone, msg) { openExternal('https://wa.me/' + cleanPhone(phone) + '?text=' + encodeURIComponent(msg)); }
function sms(phone, msg) { openExternal('sms:' + String(phone).replace(/[^\d+]/g, '') + '?body=' + encodeURIComponent(msg)); }
function call(phone) { openExternal('tel:' + String(phone).replace(/[^\d+]/g, '')); }
function sendWhatsAppOrShare(phone, msg) { if (phone) whatsapp(phone, msg); else shareText(msg); }

/* ================= ui primitives ================= */
let toastTimer;
function toast(msg) {
  $$('.toast').forEach(t => t.remove());
  const t = document.createElement('div'); t.className = 'toast'; t.textContent = msg; document.body.appendChild(t);
  clearTimeout(toastTimer); toastTimer = setTimeout(() => t.remove(), 2600);
}
function dialog(title, msg, buttons) {
  return new Promise(res => {
    const d = document.createElement('div'); d.className = 'dialog';
    d.innerHTML = `<div class="box"><h3>${esc(title)}</h3><p>${esc(msg)}</p><div class="btns">${
      buttons.map((b, i) => `<button data-a="${i}" class="${b.cls || ''}">${esc(b.text)}</button>`).join('')}</div></div>`;
    d.addEventListener('click', e => {
      const a = e.target.closest('[data-a]');
      if (a || e.target === d) { d.remove(); res(a ? buttons[+a.dataset.a].value : null); }
    });
    document.body.appendChild(d);
  });
}
function confirmBox(title, msg, okText, danger) {
  return dialog(title, msg, [{text: 'Cancel', value: false}, {text: okText || 'OK', value: true, cls: 'ok' + (danger ? ' red' : '')}]);
}
let sheetOpen = null;
function openSheet(html, onMount) {
  closeSheet();
  const s = document.createElement('div'); s.className = 'scrim';
  s.innerHTML = `<div class="sheet"><div class="grip"></div>${html}</div>`;
  s.addEventListener('click', e => { if (e.target === s) history.back(); });
  $('#layer').appendChild(s); sheetOpen = s;
  history.pushState({sheet: 1}, '');
  if (onMount) onMount(s.querySelector('.sheet'));
  return s;
}
function closeSheet() { if (sheetOpen) { sheetOpen.remove(); sheetOpen = null; } }
function finishSheet(after) {
  const hadState = history.state && history.state.sheet;
  closeSheet();
  if (hadState) {
    history.back();
    if (after) after();
  } else if (after) {
    after();
  } else {
    render();
  }
}
function chipGroup(name, opts, val) {
  return `<div class="seg" data-group="${name}">${opts.map(([v, l]) => `<button type="button" class="chip ${v === val ? 'on' : ''}" data-v="${esc(v)}">${esc(l)}</button>`).join('')}</div>`;
}
function bindChips(root, name, cb) {
  const g = root.querySelector(`[data-group="${name}"]`);
  if (!g) return;
  g.addEventListener('click', e => {
    const b = e.target.closest('[data-v]');
    if (!b) return;
    g.querySelectorAll('.chip').forEach(x => x.classList.toggle('on', x === b));
    cb(b.dataset.v);
  });
}
function setBusy(btn, busy, label) {
  if (!btn) return;
  if (busy) { btn.dataset.label = btn.textContent; btn.disabled = true; btn.innerHTML = '<span class="spin"></span>' + esc(label || 'Saving…'); }
  else { btn.disabled = false; if (btn.dataset.label) btn.textContent = btn.dataset.label; }
}

/* ================= routing ================= */
function go(hash) { location.hash = hash; }
function goBack(fallback) { if (history.length > 1) history.back(); else go(fallback || '/'); }
let hashNav = true;
window.addEventListener('popstate', () => { closeSheet(); render(); });
window.addEventListener('hashchange', () => { closeSheet(); hashNav = true; render(); });
function route() {
  const h = location.hash.replace(/^#/, '') || '/';
  const [path, qs] = h.split('?'); const q = {};
  (qs || '').split('&').filter(Boolean).forEach(kv => {
    const [k, v] = kv.split('='); q[decodeURIComponent(k)] = decodeURIComponent(v || '');
  });
  return {path, q};
}
let lastPath = '';
async function render() {
  if (!state.settings) return;
  const seq = ++renderSeq;
  const fresh = hashNav; hashNav = false;
  const {path, q} = route();
  if (path !== lastPath) { lastPath = path; setTimeout(() => window.scrollTo(0, 0), 0); }
  try {
    await loadShell();
    if (seq !== renderSeq) return;
    if (path.startsWith('/p/')) {
      const id = Number(path.slice(3));
      if (!id) return renderHome();
      const p = await api('/parties/' + id);
      if (seq !== renderSeq) return;
      renderParty(p); return;
    }
    if (path.startsWith('/loan/')) {
      const id = Number(path.slice(6));
      if (!id) return renderLoans(seq);
      const L = await api('/loans/' + id);
      if (seq !== renderSeq) return;
      loanCache.set(Number(L.id), L);
      renderLoan(L); return;
    }
    switch (path) {
      case '/khata': return renderKhata(seq);
      case '/loans': return renderLoans(seq);
      case '/loan-new': return renderLoanNew(q, fresh || !lf, seq);
      case '/collect': return renderCollect(seq);
      case '/calc': return renderCalc(q);
      case '/report': return renderReport(seq);
      case '/more': return renderMore();
      default: return renderHome();
    }
  } catch (err) {
    if (seq !== renderSeq) return;
    if (err && /no (customer|loan) /i.test(err.message || '')) {
      $('#app').innerHTML = `<div class="top"><button class="iconbtn" onclick="goBack('/')">${I.back}</button><h1>Not found</h1></div>
        <div class="empty">${emptyGhost}<div>${esc(err.message)}</div><br><button class="primary" style="max-width:220px;margin:12px auto 0" onclick="go('/')">Go home</button></div>`;
      return;
    }
    toast(err.message || 'Something went wrong');
    if (!$('#app').innerHTML.trim()) {
      $('#app').innerHTML = `<div class="top"><div class="logo">${I.ghost}</div><h1>GhostBook</h1></div>
        <div class="empty">${emptyGhost}<div>${esc(err.message || 'Could not load the app.')}</div><br><button class="primary" style="max-width:220px;margin:12px auto 0" onclick="render()">Try again</button></div>`;
    }
  }
}
function nav(active) {
  const od = state.dashboard && state.dashboard.overdue ? state.dashboard.overdue.length : 0;
  const b = (k, h, icon, label, badge) => `<button class="${active === k ? 'on' : ''}" onclick="${active === k ? "window.scrollTo(0,0)" : `go('${h}')`}">${icon}${label}${badge ? `<span class="badge">${badge}</span>` : ''}</button>`;
  return `<div class="nav"><div class="in">${b('home', '/', I.home, 'Home')}${b('khata', '/khata', I.book, 'Khata')}${b('loans', '/loans', I.loan, 'Loans', od || '')}${b('more', '/more', I.more, 'More')}</div></div>`;
}

/* ================= HOME ================= */
function renderHome() {
  const d = state.dashboard;
  const first = d.first_run;
  const overList = d.overdue || [], dueList = d.due_today || [];
  const months = d.months || [];
  const maxV = Math.max(1, ...months.map(m => m.value_minor || 0));
  const crow = (L, kind) => {
    const p = borrowerOf(L);
    const amt = kind === 'over' ? L.overdue_minor : L.due_today_minor;
    return `<div class="crow">${avatar(p.name, 38)}
      <div class="mid" onclick="go('/loan/${L.id}')"><div class="nm">${esc(p.name)}</div>
      <div class="meta">${kind === 'over' ? `<span class="give">${rupees(amt)} · ${plural(L.days_over || 0, 'day')} late</span>` : `${rupees(amt)} due today`}</div></div>
      <button class="sbtn" onclick="remindLoan(${L.id})" aria-label="Remind">${I.wa}</button><button class="sbtn acc" onclick="paySheet(${L.id})">Collect</button></div>`;
  };
  $('#app').innerHTML = `
  <div class="top">
    <div class="logo">${I.ghost}</div>
    <div style="flex:1;min-width:0"><h1>${esc(d.business)}</h1><div class="sub">${fmtDate(d.as_of)}</div></div>
    <button class="iconbtn" onclick="go('/collect')" aria-label="Collections">${I.cal}</button>
    <button class="iconbtn" onclick="go('/report')" aria-label="Report">${I.chart}</button>
  </div>
  ${first ? `<div class="hero"><div style="font-size:18px;font-weight:700">Welcome to GhostBook 👻</div>
    <div class="meta" style="font-size:13px;line-height:1.5;margin-top:6px">Track udhaar in your khata, and manage loans with EMI schedules, collections and reminders.</div>
    <div class="row2" style="margin-top:14px"><button class="primary" style="margin:0" onclick="go('/loan-new')">New loan</button><button class="secondary" style="margin:0" onclick="go('/khata')">Open khata</button></div></div>` : `
  <div class="hero">
    <div class="lbl" style="color:#c9bfff">Loans outstanding · ${plural(d.active_loans, 'active loan')}</div>
    <div class="amt">${rupees(d.loans_outstanding_minor)}</div>
    <div class="flex" style="margin-top:8px;font-size:13px"><span>Overdue <b class="give">${rupees(d.loans_overdue_minor)}</b></span><span>Due today <b class="warn">${rupees(d.due_today_minor)}</b></span></div>
  </div>
  <div class="stats" style="margin-top:10px">
    <div class="stat"><div class="lbl">Collected this month</div><div class="amt get">${rupees(d.collected_month_minor)}</div></div>
    <div class="stat"><div class="lbl">Interest earned</div><div class="amt">${rupees(d.interest_earned_minor)}</div></div>
    <div class="stat" onclick="go('/khata')"><div class="lbl">Khata · You'll get</div><div class="amt get">${rupees(d.khata_get_minor)}</div></div>
    <div class="stat" onclick="go('/khata');setTimeout(()=>setTab('supplier'),0)"><div class="lbl">Khata · You'll give</div><div class="amt give">${rupees(d.khata_give_minor)}</div></div>
  </div>`}
  ${overList.length ? `<div class="sectitle">Overdue (${overList.length}) <button onclick="remindAllSheet()">Remind all</button></div>
    <div class="section">${overList.slice(0, 5).map(x => crow(x, 'over')).join('')}${overList.length > 5 ? `<button class="item" onclick="go('/collect')"><div class="t link">See all ${overList.length}</div></button>` : ''}</div>` : ''}
  ${dueList.length ? `<div class="sectitle">Due today (${dueList.length}) <button onclick="go('/collect')">All collections</button></div>
    <div class="section">${dueList.map(x => crow(x, 'today')).join('')}</div>` : ''}
  ${!first && !overList.length && !dueList.length && d.active_loans ? `<div class="section"><div class="item">${I.check}<div class="t">All caught up<div class="s">Nothing due or overdue today. <span class="link" onclick="go('/collect')">See upcoming</span></div></div></div></div>` : ''}
  ${!first ? `<div class="sectitle">Money received · last 6 months</div>
  <div class="section" style="padding:12px 12px 10px"><div class="chart">${months.map(m => `<div class="b"><div class="v">${m.value_minor ? shortAmt(m.value_minor) : ''}</div><div class="bar" style="height:${Math.round((m.value_minor || 0) / maxV * 80)}%"></div><div class="x">${esc(m.label)}</div></div>`).join('')}</div></div>` : ''}
  <div class="sectitle">Quick actions</div>
  <div class="btnrow" style="margin-top:8px"><button onclick="go('/loan-new')">＋ New loan</button><button onclick="go('/calc')">EMI calculator</button><button onclick="go('/collect')">Collections</button></div>
  <div class="navpad"></div>${nav('home')}`;
}

/* ================= KHATA ================= */
async function renderKhata(seq) {
  const res = await api('/parties?type=' + encodeURIComponent(state.tab));
  if (seq !== renderSeq) return;
  khataCache = res;
  drawKhata();
}
function drawKhata() {
  const t = state.tab;
  const res = khataCache || {rows: [], summary: {get_minor: 0, give_minor: 0}};
  const q = state.searchQ.trim().toLowerCase();
  const shown = (res.rows || []).filter(p => !q || (p.name || '').toLowerCase().includes(q) || (p.phone || '').includes(q));
  const get = res.summary ? res.summary.get_minor : 0;
  const give = res.summary ? res.summary.give_minor : 0;
  $('#app').innerHTML = `
  <div class="top"><div class="logo">${I.book.replace('stroke="currentColor"', 'stroke="#fff"')}</div><div style="flex:1"><h1>Khata</h1><div class="sub">Udhaar ledger</div></div>
    <button class="iconbtn" onclick="go('/report')" aria-label="Report">${I.chart}</button></div>
  <div class="tabs"><button class="${t === 'customer' ? 'on' : ''}" onclick="setTab('customer')">Customers</button><button class="${t === 'supplier' ? 'on' : ''}" onclick="setTab('supplier')">Suppliers</button></div>
  <div class="summary"><div><div class="lbl">You'll get</div><div class="amt get">${rupees(get)}</div></div><div><div class="lbl">You'll give</div><div class="amt give">${rupees(give)}</div></div></div>
  <div class="search">${I.search}<input id="q" placeholder="Search ${typeName(t, true).toLowerCase()} by name or phone" value="${esc(state.searchQ)}"></div>
  <div class="list">${shown.length ? shown.map(p => {
      const b = p.balance_minor || 0; const bt = balText(b);
      return `<div class="row" onclick="go('/p/${p.id}')">${avatar(p.name)}
        <div class="mid"><div class="nm">${esc(p.name)}</div><div class="meta">${esc(agoDate(p.last_activity))}${p.active_loans_count ? ` · <span style="color:var(--accent2)">${plural(p.active_loans_count, 'loan')}</span>` : ''}</div></div>
        <div class="right"><div class="bal ${bt.cls}">${b ? rupees(b) : '₹0'}</div><div class="tag">${bt.label}</div></div></div>`;
    }).join('') : `<div class="empty">${emptyGhost}<div>${q ? 'No match for “' + esc(state.searchQ) + '”' : 'No ' + typeName(t, true).toLowerCase() + ' yet.<br>Add one to start tracking udhaar.'}</div></div>`}</div>
  <button class="fab" onclick="partySheet()">${I.plus}Add ${typeName(t)}</button>
  <div class="navpad"></div>${nav('khata')}`;
  const qi = $('#q');
  if (qi) qi.addEventListener('input', () => {
    state.searchQ = qi.value; const pos = qi.selectionStart; drawKhata();
    const n = $('#q'); if (n) { n.focus(); n.setSelectionRange(pos, pos); }
  });
}
function setTab(t) {
  state.tab = t; state.searchQ = ''; khataCache = null;
  if (route().path === '/khata') render(); else go('/khata');
}

function partySheet(existing, opts) {
  opts = opts || {};
  const raw = existing || {name: '', phone: '', address: '', type: opts.type || state.tab};
  const p = {id: raw.id, name: raw.name || '', phone: raw.phone || '', address: raw.address || '', type: raw.type || (raw.party && raw.party.type) || state.tab};
  openSheet(`<h2>${existing ? 'Edit' : 'Add'} ${typeName(p.type)}</h2>
    <label class="f">Name</label><input id="pn" maxlength="120" placeholder="e.g. Ramesh Kumar" value="${esc(p.name)}">
    <label class="f">Mobile number (optional)</label><input id="pp" type="tel" maxlength="16" placeholder="10-digit mobile" value="${esc(p.phone)}">
    <label class="f">Address / note (optional)</label><input id="pa" maxlength="240" value="${esc(p.address)}">
    ${existing || opts.noOpening ? '' : `<label class="f">Opening balance (optional)</label>
    <div class="row2"><input id="po" inputmode="decimal" placeholder="₹ amount"><select id="pk"><option value="gave">${p.type === 'supplier' ? 'You paid in advance' : 'They owe you'}</option><option value="got">You owe them</option></select></div>`}
    <button class="primary" id="psave">${existing ? 'Save changes' : 'Add ' + typeName(p.type)}</button>
    ${existing ? '<button class="danger" id="pdel">Delete ' + typeName(p.type).toLowerCase() + '</button>' : ''}`,
  sh => {
    const n = sh.querySelector('#pn'); setTimeout(() => n.focus(), 150);
    const saveBtn = sh.querySelector('#psave');
    saveBtn.onclick = async () => {
      const name = n.value.trim(); const phone = sh.querySelector('#pp').value.trim(); const address = sh.querySelector('#pa').value.trim();
      if (!name) return toast('Please enter a name');
      setBusy(saveBtn, true, existing ? 'Saving…' : 'Adding…');
      try {
        if (existing) {
          await api('/parties/' + p.id, {method: 'PATCH', body: {name, phone, address}});
          finishSheet();
          toast('Saved');
          return;
        }
        const body = {name, phone, address, type: p.type};
        const po = sh.querySelector('#po');
        if (po) {
          const ob = toPaise(po.value);
          if (!isFinite(ob)) { setBusy(saveBtn, false); return toast('Enter a valid opening amount'); }
          if (ob > 0) { body.opening_minor = ob; body.opening_kind = sh.querySelector('#pk').value; body.date = today(); }
        }
        const created = await api('/parties', {method: 'POST', body});
        closeSheet();
        if (opts.onCreate) {
          history.replaceState(null, '', location.hash || '#/loan-new');
          opts.onCreate(created);
        } else {
          history.replaceState(null, '', '#/p/' + created.id);
          render();
        }
        toast('Added ' + created.name);
      } catch (err) {
        setBusy(saveBtn, false);
        toast(err.message);
      }
    };
    const del = sh.querySelector('#pdel');
    if (del) del.onclick = async () => {
      const cnt = raw.party ? raw.party.entries_count : (raw.entries_count || 0);
      const lc = raw.party ? raw.party.loans_count : (raw.loans_count || 0);
      if (!await confirmBox('Delete ' + p.name + '?', `This removes ${plural(cnt, 'khata entry', 'khata entries')}${lc ? ` and ${plural(lc, 'loan')}` : ''}. This can't be undone.`, 'Delete', true)) return;
      del.disabled = true;
      try {
        await api('/parties/' + p.id, {method: 'DELETE'});
        closeSheet();
        history.replaceState(null, '', '#/khata');
        render();
        toast('Deleted');
      } catch (err) { del.disabled = false; toast(err.message); }
    };
  });
}
async function editPartyById(id) {
  try { const p = await api('/parties/' + id); partySheet(p); }
  catch (err) { toast(err.message); }
}

/* ================= PARTY ================= */
function renderParty(p) {
  currentPartyType = p.type || 'customer';
  const b = p.balance_minor || 0; const bt = balText(b);
  const es = p.entries || [];
  const gaveLbl = p.type === 'supplier' ? 'You paid' : 'You gave';
  const gotLbl = p.type === 'supplier' ? 'You bought' : 'You got';
  const loans = p.loans || [];
  $('#app').innerHTML = `
  <div class="phead">
    <button class="iconbtn" onclick="goBack('/khata')" aria-label="Back">${I.back}</button>${avatar(p.name)}
    <div class="mid"><div class="nm">${esc(p.name)}</div><div class="meta">${esc(p.phone || typeName(p.type))}</div></div>
    <button class="iconbtn" id="pedit" aria-label="Edit">${I.dots}</button>
  </div>
  <div class="balcard flex"><div><div class="lbl">Khata · ${bt.label === 'Settled' ? 'Balance' : bt.label}</div><div class="amt ${bt.cls}">${rupees(b)}</div></div>
    <div class="right meta">${plural(es.length, 'entry', 'entries')}</div></div>
  <div class="actions">
    <button id="aw">${I.wa}WhatsApp</button><button id="as">${I.sms}SMS</button><button id="ac">${I.call}Call</button>
    <button id="ash">${I.share}Statement</button>${p.type === 'customer' ? `<button onclick="go('/loan-new?pid=${p.id}')">${I.loan}New loan</button>` : ''}
  </div>
  ${loans.length ? `<div class="sectitle">Loans (${loans.length})</div>${loans.map(L => loanCard(L, true)).join('')}` : ''}
  <div class="thead"><div class="c1">Khata entries</div><div class="c2">${gaveLbl}</div><div class="c3">${gotLbl}</div></div>
  ${es.length ? es.map(e => `<div class="erow" data-entry="${e.id}">
      <div class="c1"><div class="d">${fmtDate(e.date)}</div>${e.note ? `<div class="n">${esc(e.note)}</div>` : ''}
      <span class="rb">Bal. ${((e.running_balance_minor || 0) === 0) ? '₹0' : rupees(e.running_balance_minor) + ((e.running_balance_minor || 0) > 0 ? ' due' : ' adv')}</span></div>
      <div class="c2 give">${e.kind === 'gave' ? rupees(e.amount_minor) : ''}</div><div class="c3 get">${e.kind === 'got' ? rupees(e.amount_minor) : ''}</div></div>`).join('')
    : `<div class="empty" style="padding:24px">No khata entries yet.</div>`}
  <div class="pad-bottom"></div>
  <div class="bottombar"><div class="in">
    <button class="btn-give" onclick="entrySheet(${p.id},'gave')">${gaveLbl.toUpperCase()} ₹</button>
    <button class="btn-get" onclick="entrySheet(${p.id},'got')">${gotLbl.toUpperCase()} ₹</button></div></div>`;
  $('#pedit').onclick = () => partySheet(p);
  $$('.erow[data-entry]').forEach(r => r.onclick = () => {
    const e = es.find(x => Number(x.id) === Number(r.dataset.entry));
    if (e) entrySheet(p.id, e.kind, e);
  });
  const needPhone = () => { toast('Add a mobile number first'); partySheet(p); return true; };
  $('#aw').onclick = () => { if (needPhone()) return; whatsapp(p.phone, p.message); };
  $('#as').onclick = () => { if (needPhone()) return; sms(p.phone, p.message); };
  $('#ac').onclick = () => { if (needPhone()) return; call(p.phone); };
  $('#ash').onclick = () => shareText(p.statement);
}

function entrySheet(pid, kind, existing) {
  const sup = state.tab === 'supplier' || (existing && existing.party_type === 'supplier');
  // Prefer party type from the current page's context when available.
  const partyType = existing && existing.party_type ? existing.party_type
    : (route().path.startsWith('/p/') ? ($('.phead .meta') && $('.phead .meta').textContent === 'Supplier' ? 'supplier' : null) : null);
  const isSup = partyType === 'supplier' || (partyType == null && currentPartyType === 'supplier');
  const title = kind === 'gave' ? (isSup ? 'You paid' : 'You gave') : (isSup ? 'You bought' : 'You got');
  const color = kind === 'gave' ? 'var(--give)' : 'var(--get)';
  openSheet(`<h2 style="color:${color}">${existing ? 'Edit entry' : 'Add khata entry'}</h2>
    <div class="meta">${esc(title)}</div>
    ${existing ? chipGroup('k', [['gave', isSup ? 'Paid' : 'Gave'], ['got', isSup ? 'Bought' : 'Got']], kind) : ''}
    <label class="f">Amount</label><div class="bigamt"><span>₹</span><input id="ea" inputmode="decimal" placeholder="0" value="${existing ? (existing.amount_minor / 100) : ''}"></div>
    <label class="f">Note (optional)</label><input id="en" maxlength="240" placeholder="Items, bill no., remarks" value="${esc(existing ? existing.note : '')}">
    <label class="f">Date</label><input id="ed" type="date" value="${existing ? existing.date : today()}">
    <button class="primary" id="esave" style="background:${color}">Save</button>
    ${existing ? '<button class="danger" id="edel">Delete entry</button>' : ''}`,
  sh => {
    let k = kind; bindChips(sh, 'k', v => k = v);
    const a = sh.querySelector('#ea'); setTimeout(() => a.focus(), 150);
    const saveBtn = sh.querySelector('#esave');
    saveBtn.onclick = async () => {
      const amt = toPaise(a.value);
      if (!(amt > 0)) return toast('Enter an amount greater than zero');
      const note = sh.querySelector('#en').value.trim(); const date = sh.querySelector('#ed').value || today();
      setBusy(saveBtn, true, 'Saving…');
      try {
        if (existing) await api('/entries/' + existing.id, {method: 'PATCH', body: {kind: k, amount_minor: amt, note, date}});
        else await api('/parties/' + pid + '/entries', {method: 'POST', body: {kind: k, amount_minor: amt, note, date}});
        finishSheet();
        toast(existing ? 'Entry updated' : 'Entry saved');
      } catch (err) { setBusy(saveBtn, false); toast(err.message); }
    };
    const del = sh.querySelector('#edel');
    if (del) del.onclick = async () => {
      if (!await confirmBox('Delete entry?', `${rupees(existing.amount_minor)} on ${fmtDate(existing.date)} will be removed.`, 'Delete', true)) return;
      del.disabled = true;
      try { await api('/entries/' + existing.id, {method: 'DELETE'}); finishSheet(); toast('Entry deleted'); }
      catch (err) { del.disabled = false; toast(err.message); }
    };
  });
}
let currentPartyType = 'customer';

/* ================= LOANS list ================= */
function loanCard(L, compact) {
  const s = lv(L); const p = borrowerOf(L);
  let sub;
  if (s.closed) sub = `Closed ${s.closedOn ? fmtDate(s.closedOn) : ''}${s.waived ? ` · ${rupees(s.waived)} waived` : ''}`;
  else if (s.overdue > 0) sub = `<span class="give">${rupees(s.overdue)} overdue · ${plural(s.daysOver, 'day')}</span>`;
  else if (s.next) sub = `Next ${rupees(s.next.left_minor)} ${relDay(s.next.due_date)}`;
  else sub = '';
  return `<div class="loancard" onclick="go('/loan/${L.id}')">
    <div class="flex">${compact ? '' : avatar(p.name, 40)}<div style="flex:1;min-width:0"><div class="nm">${compact ? rupees(L.principal_minor) + ' loan' : esc(p.name)}</div>
      <div class="meta">${compact ? fmtDate(L.loan_date) + ' · ' : ''}${rupees(s.emi)}/${FREQ1[L.freq]} · ${L.count} ${FREQ1[L.freq] === 'day' ? 'days' : FREQ1[L.freq] + 's'}</div></div>
      <div class="right"><div class="bal">${rupees(s.outstanding)}</div><div class="tag">outstanding</div></div></div>
    <div class="flex" style="margin-top:10px;font-size:12px"><span class="muted">${sub}</span>${loanBadge(L)}</div>
    <div class="progress mini"><i style="width:${s.pct}%"></i></div></div>`;
}
async function renderLoans(seq) {
  const res = await api('/loans?filter=' + encodeURIComponent(state.loanFilter));
  if (seq !== renderSeq) return;
  loansCache = res; cacheLoans(res.rows || []);
  drawLoans();
}
function drawLoans() {
  const res = loansCache || {rows: [], counts: {active: 0, overdue: 0, closed: 0, all: 0}, outstanding_minor: 0, overdue_minor: 0};
  const q = state.loanQ.trim().toLowerCase();
  let list = res.rows || [];
  if (q) list = list.filter(L => (borrowerOf(L).name || '').toLowerCase().includes(q) || (borrowerOf(L).phone || '').includes(q));
  const counts = res.counts;
  const chip = (k, l) => `<button class="chip ${state.loanFilter === k ? 'on' : ''}" onclick="state.loanFilter='${k}';render()">${l} ${counts[k]}</button>`;
  $('#app').innerHTML = `
  <div class="top"><div class="logo">${I.loan.replace('stroke="currentColor"', 'stroke="#fff"')}</div><div style="flex:1"><h1>Loans</h1><div class="sub">${rupees(res.outstanding_minor)} outstanding · <span class="give">${rupees(res.overdue_minor)} overdue</span></div></div>
    <button class="iconbtn" onclick="go('/collect')" aria-label="Collections">${I.cal}</button></div>
  <div class="chips">${chip('active', 'Active')}${chip('overdue', 'Overdue')}${chip('closed', 'Closed')}${chip('all', 'All')}</div>
  <div class="search" style="margin-top:2px">${I.search}<input id="lq" placeholder="Search borrower" value="${esc(state.loanQ)}"></div>
  ${list.length ? list.map(L => loanCard(L)).join('') : `<div class="empty">${emptyGhost}<div>${counts.all ? 'No loans here.' : 'No loans yet.<br>Create one to get an EMI schedule, reminders and collection tracking.'}</div></div>`}
  <button class="fab" onclick="go('/loan-new')">${I.plus}New loan</button>
  <div class="navpad"></div>${nav('loans')}`;
  const qi = $('#lq');
  if (qi) qi.addEventListener('input', () => {
    state.loanQ = qi.value; const pos = qi.selectionStart; drawLoans();
    const n = $('#lq'); if (n) { n.focus(); n.setSelectionRange(pos, pos); }
  });
}

/* ================= NEW LOAN ================= */
function freshForm(q) {
  const t = today();
  return {
    pid: q.pid || '', principal: q.amt || '', rateType: q.type || 'flat',
    rate: q.rate != null && q.rate !== '' ? String(q.rate) : '2', rateUnit: q.unit || 'month',
    freq: q.freq || 'monthly', count: String(q.n || '12'), date: t, start: isoAddMonths(t, 1),
    startTouched: false, skipSun: true, fee: '', lateFee: '', gName: '', gPhone: '', collateral: '', notes: ''
  };
}
function formLoan() {
  return {
    principal: toPaise(lf.principal), rateType: lf.rateType, rate: parseFloat(lf.rate) || 0,
    rateUnit: lf.rateUnit, freq: lf.freq, count: parseInt(lf.count, 10) || 0,
    start: lf.start, skipSun: lf.freq === 'daily' && lf.skipSun
  };
}
async function renderLoanNew(q, fresh, seq) {
  const partyRes = await api('/parties?type=customer');
  if (seq !== renderSeq) return;
  if (!lf || fresh) lf = freshForm(q);
  const customers = (partyRes.rows || []).slice().sort((a, b) => a.name.localeCompare(b.name));
  $('#app').innerHTML = `
  <div class="top"><button class="iconbtn" onclick="goBack('/loans')" aria-label="Back">${I.back}</button><h1>New loan</h1></div>
  <div class="formpage" id="lform">
    <label class="f">Borrower</label>
    <div class="row2"><select id="lpid"><option value="">Select customer…</option>${customers.map(c => `<option value="${c.id}" ${String(c.id) === String(lf.pid) ? 'selected' : ''}>${esc(c.name)}${c.phone ? ' · ' + esc(c.phone) : ''}</option>`).join('')}</select>
      <button type="button" class="secondary" style="margin:0;flex:0 0 auto;width:auto;padding:0 16px" id="lnewp">＋ New</button></div>
    <label class="f">Loan amount (principal)</label>
    <div class="bigamt"><span>₹</span><input id="lp" inputmode="decimal" placeholder="0" value="${esc(lf.principal)}"></div>
    <label class="f">Interest</label>${chipGroup('rt', [['flat', 'Flat'], ['reducing', 'Reducing balance'], ['none', 'No interest']], lf.rateType)}
    <div id="rateRow" class="${lf.rateType === 'none' ? 'hidden' : ''}"><div class="row2 rate" style="margin-top:10px;align-items:center"><input id="lr" inputmode="decimal" placeholder="Rate %" value="${esc(lf.rate)}">
      ${chipGroup('ru', [['month', '% / month'], ['year', '% / year']], lf.rateUnit)}</div></div>
    <label class="f">Repayment</label>${chipGroup('fq', [['monthly', 'Monthly'], ['weekly', 'Weekly'], ['daily', 'Daily']], lf.freq)}
    <div id="sunRow" class="switch ${lf.freq === 'daily' ? '' : 'hidden'}"><span>Skip Sundays</span><input type="checkbox" id="lsun" ${lf.skipSun ? 'checked' : ''}></div>
    <div class="row2"><div><label class="f">Number of instalments</label><input id="ln" inputmode="numeric" value="${esc(lf.count)}"></div>
      <div><label class="f">Loan date</label><input id="ld" type="date" value="${lf.date}"></div></div>
    <label class="f">First instalment due</label><input id="ls" type="date" value="${lf.start}">
    <details style="margin-top:14px"><summary class="link" style="cursor:pointer">More options: fee, late fee, guarantor, collateral</summary>
      <div class="row2"><div><label class="f">Processing fee (₹)</label><input id="lfee" inputmode="decimal" placeholder="0" value="${esc(lf.fee)}"></div>
        <div><label class="f">Late fee per missed instalment (₹)</label><input id="llate" inputmode="decimal" placeholder="0" value="${esc(lf.lateFee)}"></div></div>
      <div class="row2"><div><label class="f">Guarantor name</label><input id="lgn" maxlength="120" value="${esc(lf.gName)}"></div><div><label class="f">Guarantor mobile</label><input id="lgp" type="tel" maxlength="16" value="${esc(lf.gPhone)}"></div></div>
      <label class="f">Collateral / security</label><input id="lcol" maxlength="240" placeholder="e.g. Gold chain 10g, cheque no. 123456" value="${esc(lf.collateral)}">
    </details>
    <label class="f">Notes</label><textarea id="lnotes" maxlength="1000" rows="2" placeholder="Purpose, agreement details…">${esc(lf.notes)}</textarea>
    <div class="preview" id="lprev"></div>
    <button class="primary" id="lsave">Save loan</button>
  </div>`;
  const root = $('#lform');
  const val = id => root.querySelector(id).value;
  const sync = () => {
    if (!lf || !root.isConnected) return false;
    lf.pid = val('#lpid'); lf.principal = val('#lp'); lf.rate = val('#lr'); lf.count = val('#ln');
    lf.date = val('#ld'); lf.start = val('#ls'); lf.fee = val('#lfee'); lf.lateFee = val('#llate');
    lf.gName = val('#lgn'); lf.gPhone = val('#lgp'); lf.collateral = val('#lcol'); lf.notes = val('#lnotes');
    const sun = root.querySelector('#lsun'); lf.skipSun = sun ? sun.checked : true;
    return true;
  };
  const autoStart = () => {
    if (lf.startTouched) return;
    const d = lf.date || today();
    lf.start = lf.freq === 'monthly' ? isoAddMonths(d, 1) : lf.freq === 'weekly' ? isoAdd(d, 7) : isoAdd(d, 1);
    root.querySelector('#ls').value = lf.start;
  };
  let pvTimer = null;
  const queuePreview = () => {
    clearTimeout(pvTimer);
    pvTimer = setTimeout(() => { if (lf && root.isConnected) preview(); }, 180);
  };
  root.addEventListener('input', e => {
    if (!lf || !root.isConnected) return;
    if (e.target.id === 'ls') lf.startTouched = true;
    sync();
    if (e.target.id === 'ld') { autoStart(); sync(); }
    if (e.target.id === 'lp' || e.target.id === 'lr' || e.target.id === 'ln' || e.target.id === 'ls' || e.target.id === 'ld') queuePreview();
  });
  root.addEventListener('change', () => { if (lf && root.isConnected) { sync(); queuePreview(); } });
  bindChips(root, 'rt', v => { if (!lf) return; sync(); lf.rateType = v; root.querySelector('#rateRow').classList.toggle('hidden', v === 'none'); preview(); });
  bindChips(root, 'ru', v => { if (!lf) return; sync(); lf.rateUnit = v; preview(); });
  bindChips(root, 'fq', v => {
    if (!lf) return;
    sync(); lf.freq = v; root.querySelector('#sunRow').classList.toggle('hidden', v !== 'daily');
    const ln = root.querySelector('#ln');
    if (!ln.dataset.touched) ln.value = {monthly: '12', weekly: '26', daily: '100'}[v];
    autoStart(); sync(); preview();
  });
  root.querySelector('#ln').addEventListener('input', e => e.target.dataset.touched = '1');
  root.querySelector('#lnewp').onclick = () => partySheet(null, {type: 'customer', noOpening: true, onCreate: np => {
    lf.pid = String(np.id);
    lf = Object.assign({}, lf);
    render();
  }});

  async function preview() {
    if (!lf || !root.isConnected) return;
    sync();
    const L = formLoan(); const box = root.querySelector('#lprev');
    if (!box) return;
    if (!(L.principal > 0) || !(L.count > 0) || !L.start) { box.innerHTML = '<span class="muted">Enter amount, instalments and dates to see the EMI.</span>'; return; }
    if (L.count > 2000) { box.innerHTML = '<span class="give">Too many instalments (max 2000).</span>'; return; }
    const my = ++lfPreviewSeq;
    box.innerHTML = '<span class="muted"><span class="spin"></span>Calculating schedule…</span>';
    try {
      const res = await api('/emi', {method: 'POST', body: {
        principal_minor: L.principal, rate_type: L.rateType, rate: L.rate, rate_unit: L.rateUnit,
        freq: L.freq, count: L.count, start_date: L.start, skip_sundays: L.skipSun
      }});
      if (my !== lfPreviewSeq || !$('#lprev')) return;
      const rows = res.schedule || [];
      const fee = toPaise(lf.fee) || 0;
      const uniq = new Set(rows.slice(0, -1).map(r => r.amount_minor)).size <= 1;
      const lastDiff = rows.length > 1 && rows[rows.length - 1].amount_minor !== rows[0].amount_minor;
      box.innerHTML = `<div class="flex"><span>${FREQ[L.freq]} instalment</span><span class="big">${rupees(res.emi_minor)}${!uniq ? '<span class="tag"> varies</span>' : ''}</span></div>
        ${lastDiff ? `<div class="flex"><span class="muted">Last instalment</span><b>${rupees(res.last_instalment_minor)}</b></div>` : ''}
        <div class="flex"><span class="muted">Total interest</span><b>${rupees(res.total_interest_minor)}</b></div>
        <div class="flex"><span class="muted">Total repayable</span><b>${rupees(res.total_payable_minor)}</b></div>
        ${fee ? `<div class="flex"><span class="muted">Cash handed over (after fee)</span><b>${rupees(Math.max(0, L.principal - fee))}</b></div>` : ''}
        <div class="flex"><span class="muted">Schedule</span><b>${fmtShort(rows[0].due_date)} → ${fmtDate(rows[rows.length - 1].due_date)}</b></div>
        <details><summary class="link" style="cursor:pointer;margin-top:6px">View full schedule</summary>${schedTable(rows)}</details>`;
    } catch (err) {
      if (my === lfPreviewSeq && $('#lprev')) box.innerHTML = `<span class="give">${esc(err.message)}</span>`;
    }
  }
  preview();
  const saveBtn = root.querySelector('#lsave');
  saveBtn.onclick = async () => {
    sync();
    const L = formLoan();
    if (!lf.pid) return toast('Select or add a borrower');
    if (!(L.principal > 0)) return toast('Enter the loan amount');
    if (!(L.count >= 1 && L.count <= 2000)) return toast('Instalments must be between 1 and 2000');
    if (L.rateType !== 'none' && !(L.rate >= 0)) return toast('Enter a valid interest rate');
    if (!lf.date || !lf.start) return toast('Pick the loan date and first due date');
    if (lf.start < lf.date) return toast('First due date is before the loan date');
    const fee = toPaise(lf.fee); const late = toPaise(lf.lateFee);
    if (!isFinite(fee) || !isFinite(late)) return toast('Check the fee amounts');
    if (fee >= L.principal) return toast('Processing fee must be less than the loan amount');
    setBusy(saveBtn, true, 'Saving loan…');
    try {
      const loan = await api('/loans', {method: 'POST', body: {
        customer_id: Number(lf.pid), principal_minor: L.principal,
        rate_type: L.rateType, rate: L.rateType === 'none' ? 0 : L.rate, rate_unit: L.rateUnit,
        freq: L.freq, count: L.count, loan_date: lf.date, start_date: lf.start,
        skip_sundays: L.skipSun, fee_minor: fee, late_fee_minor: late,
        guarantor_name: lf.gName.trim(), guarantor_phone: lf.gPhone.trim(),
        collateral: lf.collateral.trim(), notes: lf.notes.trim()
      }});
      clearTimeout(pvTimer);
      lf = null;
      history.replaceState(null, '', '#/loan/' + loan.id);
      render();
      toast('Loan created');
    } catch (err) { setBusy(saveBtn, false); toast(err.message); }
  };
}
function schedTable(rows, withStatus) {
  const pill = {
    paid: '<span class="pill p-paid">Paid</span>', overdue: '<span class="pill p-over">Overdue</span>',
    today: '<span class="pill p-today">Today</span>', partial: '<span class="pill p-part">Part</span>',
    upcoming: '<span class="pill p-up">Due</span>', waived: '<span class="pill p-up">Waived</span>'
  };
  return `<table class="sch"><tr><th># Due</th>${withStatus ? '' : '<th>Principal</th><th>Interest</th>'}<th>Amount</th>${withStatus ? '<th>Status</th>' : ''}</tr>${rows.map(r => `<tr>
    <td>${r.seq}. ${fmtShort(r.due_date)}</td>${withStatus ? '' : `<td>${rupees(r.principal_minor)}</td><td>${rupees(r.interest_minor)}</td>`}
    <td><b>${rupees(r.amount_minor)}</b>${withStatus && (r.state === 'partial' || ((r.paid_minor || 0) > 0 && (r.left_minor || 0) > 0)) ? `<div class="tag">${rupees(r.left_minor)} left</div>` : ''}</td>${withStatus ? `<td>${pill[r.state] || ''}</td>` : ''}</tr>`).join('')}</table>`;
}

/* ================= LOAN detail ================= */
function renderLoan(L) {
  const s = lv(L); const p = borrowerOf(L);
  const payments = (L.payments || []).slice();
  const charges = L.charges || [];
  const rows = L.schedule || [];
  const tabBtn = (k, l) => `<button class="${state.loanTab === k ? 'on' : ''}" onclick="state.loanTab='${k}';render()">${l}</button>`;
  let body = '';
  if (state.loanTab === 'schedule') {
    body = `<div style="padding:0 16px">${schedTable(rows, true)}</div>`;
  } else if (state.loanTab === 'payments') {
    body = (payments.length || charges.length) ? `
      ${payments.map(x => `<div class="erow" data-pay="${x.id}"><div class="c1"><div class="d">${fmtDate(x.date)} · ${esc(x.method || 'Cash')}</div>${x.note ? `<div class="n">${esc(x.note)}</div>` : ''}</div><div class="c3 get" style="width:auto">${rupees(x.amount_minor)}</div></div>`).join('')}
      ${charges.map(c => `<div class="erow" data-chg="${c.id}"><div class="c1"><div class="d">${fmtDate(c.date)} · Charge</div><div class="n">${esc(c.note || 'Late fee')}</div></div><div class="c3 give" style="width:auto">+${rupees(c.amount_minor)}</div></div>`).join('')}
      <div class="note" style="padding:0 16px">Tap a payment or charge to delete it.</div>`
      : `<div class="empty" style="padding:28px">No payments recorded yet.</div>`;
  } else {
    const g = L.guarantor;
    body = `<div class="section" style="margin-top:6px">
      <div class="item"><div class="t">Terms<div class="s">${esc(loanTermsText(L))}${L.freq === 'daily' && L.skip_sundays ? ' · Sundays skipped' : ''}</div></div></div>
      <div class="item"><div class="t">Loan date<div class="s">${fmtDate(L.loan_date)} · first due ${fmtDate(L.start_date)} · last ${fmtDate(s.last)}</div></div></div>
      ${L.fee_minor ? `<div class="item"><div class="t">Processing fee<div class="s">${rupees(L.fee_minor)} (cash given ${rupees(L.principal_minor - L.fee_minor)})</div></div></div>` : ''}
      ${L.late_fee_minor ? `<div class="item"><div class="t">Late fee<div class="s">${rupees(L.late_fee_minor)} per missed instalment</div></div></div>` : ''}
      ${g ? `<button class="item" id="gcall" data-phone="${esc(g.phone || '')}">${I.call}<div class="t">Guarantor<div class="s">${esc(g.name || '')} ${esc(g.phone || '')}</div></div></button>` : ''}
      ${L.collateral ? `<div class="item"><div class="t">Collateral<div class="s">${esc(L.collateral)}</div></div></div>` : ''}
      ${L.notes ? `<div class="item"><div class="t">Notes<div class="s">${esc(L.notes)}</div></div></div>` : ''}
      ${s.waived ? `<div class="item"><div class="t">Waived at settlement<div class="s">${rupees(s.waived)}</div></div></div>` : ''}
    </div>`;
  }
  $('#app').innerHTML = `
  <div class="phead"><button class="iconbtn" onclick="goBack('/loans')" aria-label="Back">${I.back}</button>${avatar(p.name)}
    <div class="mid" onclick="go('/p/${L.customer_id}')"><div class="nm">${esc(p.name)}</div><div class="meta">${rupees(L.principal_minor)} loan · ${fmtDate(L.loan_date)}</div></div>
    <button class="iconbtn" id="lmenu" aria-label="Loan options">${I.dots}</button></div>
  <div class="balcard">
    <div class="flex"><div class="lbl">${s.closed ? 'Loan closed' : 'Outstanding'}</div>${loanBadge(L)}</div>
    <div class="amt" style="margin-top:4px">${rupees(s.closed ? s.paid : s.outstanding)}${s.closed ? ' <span class="tag">collected</span>' : ''}</div>
    <div class="progress"><i style="width:${s.pct}%"></i></div>
    <div class="flex meta" style="margin-top:6px"><span>Paid ${rupees(s.paid)}</span><span>${s.pct}% of ${rupees(s.payable)}</span></div>
  </div>
  <div class="grid2">
    <div class="kv"><div class="lbl">${FREQ[L.freq]} instalment</div><div class="v">${rupees(s.emi)}</div></div>
    <div class="kv"><div class="lbl">${s.overdue ? 'Overdue' : 'Next due'}</div><div class="v ${s.overdue ? 'give' : ''}">${s.overdue ? rupees(s.overdue) + ` · ${s.overCount} missed` : s.next ? rupees(s.next.left_minor) + ' · ' + fmtShort(s.next.due_date) : '—'}</div></div>
    <div class="kv"><div class="lbl">Interest (total)</div><div class="v">${rupees(s.totalInt)}</div></div>
    <div class="kv"><div class="lbl">Interest earned</div><div class="v get">${rupees(s.intColl)}</div></div>
    ${s.charges ? `<div class="kv"><div class="lbl">Charges / late fees</div><div class="v">${rupees(s.charges)}${s.chargesDue ? ` <span class="tag">${rupees(s.chargesDue)} unpaid</span>` : ''}</div></div>` : ''}
  </div>
  <div class="actions" style="margin-top:12px">
    <button id="lw">${I.wa}Remind</button><button id="ls2">${I.sms}SMS</button><button id="lc">${I.call}Call</button><button id="lsh">${I.share}Statement</button>
  </div>
  ${s.closed ? '' : `<div class="btnrow"><button id="lfee2">+ Late fee</button><button id="lsettle">Settle &amp; close</button></div>`}
  <div class="tabs" style="margin-top:14px">${tabBtn('schedule', 'Schedule')}${tabBtn('payments', `Payments (${payments.length})`)}${tabBtn('details', 'Details')}</div>
  <div style="margin-top:6px">${body}</div>
  <div class="pad-bottom"></div>
  ${s.closed ? `<div class="bottombar"><div class="in"><button class="btn-acc" id="lreopen">Reopen loan</button></div></div>`
    : `<div class="bottombar"><div class="in"><button class="btn-get" onclick="paySheet(${L.id})">COLLECT PAYMENT ₹</button></div></div>`}`;
  const needPhone = async () => {
    if (p.phone) return false;
    toast('Add a mobile number for ' + p.name);
    await editPartyById(L.customer_id);
    return true;
  };
  $('#lw').onclick = async () => { if (await needPhone()) return; whatsapp(p.phone, L.message); };
  $('#ls2').onclick = async () => { if (await needPhone()) return; sms(p.phone, L.message); };
  $('#lc').onclick = async () => { if (await needPhone()) return; call(p.phone); };
  $('#lsh').onclick = () => shareText(L.statement);
  if ($('#lfee2')) $('#lfee2').onclick = () => chargeSheet(L);
  if ($('#lsettle')) $('#lsettle').onclick = () => settleSheet(L);
  if ($('#lreopen')) $('#lreopen').onclick = async () => {
    if (!await confirmBox('Reopen loan?', s.waived ? `The ${rupees(s.waived)} waiver will be removed.` : 'The loan will be marked active again.', 'Reopen')) return;
    try { await api('/loans/' + L.id + '/reopen', {method: 'POST'}); render(); toast('Loan reopened'); }
    catch (err) { toast(err.message); }
  };
  $('#lmenu').onclick = () => loanMenu(L);
  const gcall = $('#gcall');
  if (gcall) gcall.onclick = () => { if (gcall.dataset.phone) call(gcall.dataset.phone); };
  $$('[data-pay]').forEach(r => r.onclick = async () => {
    const x = payments.find(y => Number(y.id) === Number(r.dataset.pay)); if (!x) return;
    const a = await dialog('Payment', `${rupees(x.amount_minor)} on ${fmtDate(x.date)} (${x.method || 'Cash'})`, [{text: 'Receipt', value: 'r'}, {text: 'Delete', value: 'd', cls: 'ok red'}, {text: 'Close', value: null}]);
    if (a === 'r') {
      try {
        const rc = await api('/payments/' + x.id + '/receipt');
        sendWhatsAppOrShare(p.phone, rc.message);
      } catch (err) { toast(err.message); }
    }
    if (a === 'd' && await confirmBox('Delete payment?', 'The loan balance will be recalculated.', 'Delete', true)) {
      try { await api('/payments/' + x.id, {method: 'DELETE'}); render(); toast('Payment deleted'); }
      catch (err) { toast(err.message); }
    }
  });
  $$('[data-chg]').forEach(r => r.onclick = async () => {
    const c = charges.find(y => Number(y.id) === Number(r.dataset.chg)); if (!c) return;
    if (await confirmBox('Delete charge?', `${rupees(c.amount_minor)} — ${c.note || 'Late fee'}`, 'Delete', true)) {
      try { await api('/charges/' + c.id, {method: 'DELETE'}); render(); toast('Charge deleted'); }
      catch (err) { toast(err.message); }
    }
  });
}
async function loanMenu(L) {
  const a = await dialog('Loan options', '', [{text: 'Edit details', value: 'e'}, {text: 'Delete loan', value: 'd', cls: 'ok red'}, {text: 'Close', value: null}]);
  if (a === 'e') loanEditSheet(L);
  if (a === 'd') {
    if (!await confirmBox('Delete this loan?', `The loan and its ${plural((L.payments || []).length, 'payment')} will be permanently removed.`, 'Delete', true)) return;
    try {
      await api('/loans/' + L.id, {method: 'DELETE'});
      history.replaceState(null, '', '#/loans');
      render();
      toast('Loan deleted');
    } catch (err) { toast(err.message); }
  }
}
function loanEditSheet(L) {
  const g = L.guarantor || {};
  openSheet(`<h2>Edit loan details</h2><div class="note" style="margin-top:0">Amount, rate and schedule can't be changed after payments start. To change terms, settle this loan and create a new one.</div>
    <div class="row2"><div><label class="f">Guarantor name</label><input id="egn" maxlength="120" value="${esc(g.name || '')}"></div><div><label class="f">Guarantor mobile</label><input id="egp" type="tel" maxlength="16" value="${esc(g.phone || '')}"></div></div>
    <label class="f">Collateral</label><input id="ecol" maxlength="240" value="${esc(L.collateral || '')}">
    <label class="f">Late fee per missed instalment (₹)</label><input id="elate" inputmode="decimal" value="${L.late_fee_minor ? L.late_fee_minor / 100 : ''}">
    <label class="f">Notes</label><textarea id="enotes" maxlength="1000" rows="3">${esc(L.notes || '')}</textarea>
    <button class="primary" id="esv">Save</button>`, sh => {
    const btn = sh.querySelector('#esv');
    btn.onclick = async () => {
      const late = toPaise(sh.querySelector('#elate').value);
      if (!isFinite(late)) return toast('Enter a valid late fee');
      setBusy(btn, true, 'Saving…');
      try {
        await api('/loans/' + L.id, {method: 'PATCH', body: {
          guarantor_name: sh.querySelector('#egn').value.trim(), guarantor_phone: sh.querySelector('#egp').value.trim(),
          collateral: sh.querySelector('#ecol').value.trim(), late_fee_minor: late, notes: sh.querySelector('#enotes').value.trim()
        }});
        finishSheet(); toast('Saved');
      } catch (err) { setBusy(btn, false); toast(err.message); }
    };
  });
}
async function paySheet(id) {
  let L;
  try { L = await api('/loans/' + id); }
  catch (err) { toast(err.message); return; }
  const s = lv(L); const p = borrowerOf(L);
  if (s.closed) return toast('This loan is closed');
  const suggestRaw = s.overdue > 0 ? s.overdue + (s.dueToday || 0) : (s.next ? s.next.left_minor : s.outstanding);
  const pre = Math.min(suggestRaw || s.outstanding, s.outstanding);
  const idemKey = (window.crypto && crypto.randomUUID) ? crypto.randomUUID() : ('gb-' + Date.now() + '-' + Math.random().toString(36).slice(2));
  openSheet(`<h2 style="color:var(--get)">Collect from ${esc(p.name)}</h2>
    <div class="meta">Outstanding ${rupees(s.outstanding)}${s.overdue ? ` · <span class="give">overdue ${rupees(s.overdue)}</span>` : ''}${s.next ? ` · next ${rupees(s.next.left_minor)} on ${fmtShort(s.next.due_date)}` : ''}</div>
    <label class="f">Amount received</label><div class="bigamt"><span>₹</span><input id="pa" inputmode="decimal" value="${pre / 100}"></div>
    <div class="chips" style="padding:8px 0 0">${[
      s.next ? `<button class="chip" data-amt="${s.next.left_minor}">Next instalment · ${rupees(s.next.left_minor)}</button>` : '',
      s.overdue ? `<button class="chip" data-amt="${Math.min(s.outstanding, s.overdue + s.dueToday)}">All overdue · ${rupees(Math.min(s.outstanding, s.overdue + s.dueToday))}</button>` : '',
      `<button class="chip" data-amt="${s.outstanding}">Full outstanding · ${rupees(s.outstanding)}</button>`
    ].join('')}</div>
    <label class="f">Method</label>${chipGroup('pm', METHODS.map(m => [m, m]), 'Cash')}
    <div class="row2"><div><label class="f">Date</label><input id="pd" type="date" value="${today()}"></div><div><label class="f">Note / ref no.</label><input id="pn2" maxlength="240" placeholder="Optional"></div></div>
    <button class="primary" id="psv" style="background:#13a874">Save payment</button>`, sh => {
    let method = 'Cash'; bindChips(sh, 'pm', v => method = v);
    sh.querySelectorAll('[data-amt]').forEach(b => b.onclick = () => { sh.querySelector('#pa').value = (+b.dataset.amt) / 100; });
    const btn = sh.querySelector('#psv');
    btn.onclick = async () => {
      const amt = toPaise(sh.querySelector('#pa').value);
      if (!(amt > 0)) return toast('Enter the amount received');
      if (amt > s.outstanding) return toast(`That's more than the outstanding ${rupees(s.outstanding)}`);
      setBusy(btn, true, 'Saving payment…');
      try {
        const res = await api('/loans/' + L.id + '/payments', {
          method: 'POST', headers: {'Idempotency-Key': idemKey},
          body: {amount_minor: amt, method, date: sh.querySelector('#pd').value || today(), note: sh.querySelector('#pn2').value.trim()}
        });
        const closed = res.loan.status === 'closed';
        const ns = lv(res.loan); const msg = res.receipt_message;
        finishSheet(() => {
          setTimeout(async () => {
            const a = await dialog(closed ? 'Loan fully repaid 🎉' : 'Payment saved', `${rupees(amt)} received from ${p.name}.\nRemaining: ${rupees(ns.outstanding)}`,
              [{text: 'Done', value: null}, {text: 'Send receipt', value: 'r', cls: 'ok'}]);
            if (a === 'r') sendWhatsAppOrShare(p.phone, msg);
          }, 90);
        });
      } catch (err) { setBusy(btn, false); toast(err.message); }
    };
  });
}
function chargeSheet(L) {
  const s = lv(L);
  const suggested = L.late_fee_minor ? (L.late_fee_minor * Math.max(1, s.overCount)) / 100 : '';
  openSheet(`<h2>Add late fee / charge</h2><div class="meta">${s.overCount ? `${plural(s.overCount, 'instalment')} overdue.` : 'No instalments overdue right now.'}</div>
    <label class="f">Amount</label><div class="bigamt"><span>₹</span><input id="ca" inputmode="decimal" value="${suggested}"></div>
    <label class="f">Reason</label><input id="cn" maxlength="240" value="Late fee${s.overCount > 1 ? ' (' + s.overCount + ' missed)' : ''}">
    <label class="f">Date</label><input id="cd" type="date" value="${today()}">
    <button class="primary" id="csv">Add charge</button>`, sh => {
    const btn = sh.querySelector('#csv');
    btn.onclick = async () => {
      const a = toPaise(sh.querySelector('#ca').value);
      if (!(a > 0)) return toast('Enter an amount');
      setBusy(btn, true, 'Adding…');
      try {
        await api('/loans/' + L.id + '/charges', {method: 'POST', body: {
          amount_minor: a, note: sh.querySelector('#cn').value.trim(), date: sh.querySelector('#cd').value || today()
        }});
        finishSheet(); toast('Charge added');
      } catch (err) { setBusy(btn, false); toast(err.message); }
    };
  });
}
function settleSheet(L) {
  const s = lv(L); const prev = L.settlement || {outstanding_minor: s.outstanding, future_interest_minor: 0, principal_only_minor: s.outstanding};
  const outstanding = prev.outstanding_minor;
  openSheet(`<h2>Settle &amp; close loan</h2>
    <div class="preview" style="margin-top:0"><div class="flex"><span class="muted">Outstanding</span><b>${rupees(outstanding)}</b></div>
      <div class="flex"><span class="muted">Of which future interest</span><b>${rupees(prev.future_interest_minor)}</b></div>
      <div class="flex"><span class="muted">Principal-only payoff</span><b>${rupees(prev.principal_only_minor)}</b></div></div>
    <label class="f">Final amount received now</label><div class="bigamt"><span>₹</span><input id="sa" inputmode="decimal" value="${outstanding / 100}"></div>
    <div class="chips" style="padding:8px 0 0"><button class="chip" data-amt="${outstanding}">Full · ${rupees(outstanding)}</button><button class="chip" data-amt="${prev.principal_only_minor}">Waive future interest</button><button class="chip" data-amt="0">Nothing (write off)</button></div>
    <label class="f">Method</label>${chipGroup('sm', METHODS.map(m => [m, m]), 'Cash')}
    <label class="f">Date</label><input id="sd" type="date" value="${today()}">
    <div class="note" id="swv"></div>
    <button class="primary" id="ssv">Close loan</button>`, sh => {
    let method = 'Cash'; bindChips(sh, 'sm', v => method = v);
    const inp = sh.querySelector('#sa');
    const upd = () => {
      const a = toPaise(inp.value) || 0; const w = outstanding - a;
      sh.querySelector('#swv').innerHTML = w > 0 ? `<span class="warn">${rupees(w)} will be waived.</span>` : w < 0 ? '<span class="give">More than the outstanding amount.</span>' : 'Loan will be fully paid.';
    };
    inp.addEventListener('input', upd); upd();
    sh.querySelectorAll('[data-amt]').forEach(b => b.onclick = () => { inp.value = (+b.dataset.amt) / 100; upd(); });
    const btn = sh.querySelector('#ssv');
    btn.onclick = async () => {
      const a = toPaise(inp.value);
      if (!isFinite(a)) return toast('Enter the amount received');
      if (a > outstanding) return toast('More than the outstanding amount');
      const w = outstanding - a;
      if (w > 0 && !await confirmBox('Waive ' + rupees(w) + '?', 'The loan will be closed and the remainder written off.', 'Close loan', true)) return;
      const date = sh.querySelector('#sd').value || today();
      setBusy(btn, true, 'Closing loan…');
      try {
        await api('/loans/' + L.id + '/settle', {method: 'POST', body: {amount_minor: a, method, date, note: 'Final settlement'}});
        finishSheet(); toast('Loan closed');
      } catch (err) { setBusy(btn, false); toast(err.message); }
    };
  });
}
async function remindLoan(id) {
  let L = loanCache.get(Number(id));
  if (!L || !L.message) {
    try { L = await api('/loans/' + id); loanCache.set(Number(id), L); }
    catch (err) { toast(err.message); return; }
  }
  const p = borrowerOf(L);
  if (!p.phone) { toast('Add a mobile number first'); await editPartyById(L.customer_id || p.id); return; }
  whatsapp(p.phone, L.message);
}
async function remindAllSheet() {
  let rows;
  try { const res = await api('/loans?filter=overdue'); rows = res.rows || []; cacheLoans(rows); }
  catch (err) { toast(err.message); return; }
  openSheet(`<h2>Remind overdue borrowers</h2><div class="note" style="margin-top:0">Tap each one to open WhatsApp with the message ready. You press send.</div>
    <div class="section" style="margin:10px 0 0">${rows.map(L => `<div class="crow" data-r="${L.id}">${avatar(borrowerOf(L).name, 36)}<div class="mid"><div class="nm">${esc(borrowerOf(L).name)}</div>
      <div class="meta give">${rupees(L.overdue_minor)} · ${plural(L.days_over || 0, 'day')}</div></div><button class="sbtn acc">${borrowerOf(L).phone ? I.wa + ' Send' : 'No phone'}</button></div>`).join('') || '<div class="empty">No overdue loans 🎉</div>'}</div>`, sh => {
    sh.querySelectorAll('[data-r]').forEach(r => r.querySelector('button').onclick = () => {
      const L = loanCache.get(Number(r.dataset.r));
      const p = borrowerOf(L);
      if (!p.phone) return toast('No mobile number saved');
      whatsapp(p.phone, L.message);
      const b = r.querySelector('button'); b.classList.remove('acc'); b.innerHTML = I.check + ' Sent';
    });
  });
}

/* ================= COLLECTIONS ================= */
async function renderCollect(seq) {
  const data = await api('/collections?days=' + state.collDays);
  if (seq !== renderSeq) return;
  cacheLoans(data.overdue || []);
  cacheLoans((data.upcoming || []).map(x => x.loan));
  const over = data.overdue || [], dueT = data.due_today || [], soon = data.upcoming || [];
  const row = (loan, amt, meta) => {
    const p = borrowerOf(loan);
    return `<div class="crow">${avatar(p.name, 38)}<div class="mid" onclick="go('/loan/${loan.id}')"><div class="nm">${esc(p.name)} · ${rupees(amt)}</div><div class="meta">${meta}</div></div>
      <button class="sbtn" onclick="remindLoan(${loan.id})" aria-label="Remind">${I.wa}</button><button class="sbtn acc" onclick="paySheet(${loan.id})">Collect</button></div>`;
  };
  $('#app').innerHTML = `
  <div class="top"><button class="iconbtn" onclick="goBack('/')" aria-label="Back">${I.back}</button><h1>Collections</h1></div>
  <div class="stats"><div class="stat"><div class="lbl">Overdue</div><div class="amt give">${rupees(data.overdue_total_minor)}</div></div>
    <div class="stat"><div class="lbl">Due today</div><div class="amt warn">${rupees(data.due_today_total_minor)}</div></div></div>
  <div class="sectitle">Overdue (${over.length}) ${over.length ? '<button onclick="remindAllSheet()">Remind all</button>' : ''}</div>
  <div class="section">${over.map(x => row(x, x.overdue_minor, `<span class="give">${plural(x.over_count || 0, 'instalment')} · ${plural(x.days_over || 0, 'day')} late</span>`)).join('') || '<div class="item"><div class="t muted">Nothing overdue</div></div>'}</div>
  <div class="sectitle">Due today (${dueT.length})</div>
  <div class="section">${dueT.map(x => {
    const seqNo = x.due_instalments && x.due_instalments[0] ? x.due_instalments[0].seq : null;
    return row(x, x.due_today_minor, seqNo ? `Instalment ${seqNo} of ${x.count}` : 'Due today');
  }).join('') || '<div class="item"><div class="t muted">Nothing due today</div></div>'}</div>
  <div class="sectitle">Upcoming <span>${[7, 30].map(d => `<button class="chip ${state.collDays === d ? 'on' : ''}" style="padding:4px 10px;margin-left:6px" onclick="state.collDays=${d};render()">${d} days</button>`).join('')}</span></div>
  <div class="section">${soon.map(x => row(x.loan, x.amount_minor, `${fmtDate(x.due_date)} · ${relDay(x.due_date)} · #${x.installment.seq}`)).join('') || '<div class="item"><div class="t muted">Nothing due in this period</div></div>'}</div>
  <div class="navpad"></div>${nav('home')}`;
}

/* ================= EMI CALCULATOR ================= */
function renderCalc() {
  const cf = state.calc;
  $('#app').innerHTML = `
  <div class="top"><button class="iconbtn" onclick="goBack('/more')" aria-label="Back">${I.back}</button><h1>EMI calculator</h1></div>
  <div class="formpage" id="cform">
    <label class="f">Loan amount</label><div class="bigamt"><span>₹</span><input id="cp" inputmode="decimal" value="${esc(cf.principal)}"></div>
    <label class="f">Interest</label>${chipGroup('rt', [['flat', 'Flat'], ['reducing', 'Reducing balance'], ['none', 'No interest']], cf.rateType)}
    <div id="crateRow" class="row2 rate ${cf.rateType === 'none' ? 'hidden' : ''}" style="margin-top:10px;align-items:center"><input id="cr" inputmode="decimal" placeholder="Rate %" value="${esc(cf.rate)}">${chipGroup('ru', [['month', '% / month'], ['year', '% / year']], cf.rateUnit)}</div>
    <label class="f">Repayment</label>${chipGroup('fq', [['monthly', 'Monthly'], ['weekly', 'Weekly'], ['daily', 'Daily']], cf.freq)}
    <label class="f">Number of instalments</label><input id="cn" inputmode="numeric" value="${esc(cf.count)}">
    <div class="preview" id="cprev"></div>
    <button class="primary" id="cuse">Create a loan with these terms</button>
  </div>`;
  const root = $('#cform');
  let timer = null;
  const queue = () => { clearTimeout(timer); timer = setTimeout(() => { if (root.isConnected) upd(); }, 120); };
  async function upd() {
    if (!root.isConnected) return;
    cf.principal = root.querySelector('#cp').value; cf.rate = root.querySelector('#cr').value; cf.count = root.querySelector('#cn').value;
    const box = root.querySelector('#cprev');
    const principal = toPaise(cf.principal), count = parseInt(cf.count, 10) || 0, rate = parseFloat(cf.rate) || 0;
    if (!(principal > 0) || !(count > 0) || count > 2000) { box.innerHTML = '<span class="muted">Enter an amount and number of instalments.</span>'; return; }
    const my = ++calcSeq;
    box.innerHTML = '<span class="muted"><span class="spin"></span>Calculating…</span>';
    try {
      const res = await api('/emi', {method: 'POST', body: {
        principal_minor: principal, rate_type: cf.rateType, rate: cf.rateType === 'none' ? 0 : rate,
        rate_unit: cf.rateUnit, freq: cf.freq, count, start_date: today()
      }});
      if (my !== calcSeq || !$('#cprev')) return;
      const pr = res.principal_pct;
      box.innerHTML = `<div class="flex"><span>${FREQ[cf.freq]} instalment</span><span class="big">${rupees(res.emi_minor)}</span></div>
        <div class="flex"><span class="muted">Total interest</span><b>${rupees(res.total_interest_minor)}</b></div><div class="flex"><span class="muted">Total repayable</span><b>${rupees(res.total_payable_minor)}</b></div>
        <div style="display:flex;height:10px;border-radius:6px;overflow:hidden;margin:10px 0 4px"><i style="width:${pr}%;background:#7c5cff"></i><i style="flex:1;background:#2ed39a"></i></div>
        <div class="flex meta"><span>■ Principal ${pr}%</span><span class="get">■ Interest ${100 - pr}%</span></div>
        ${res.flat_to_reducing_annual_pct != null ? `<div class="note">A flat rate of ${rate}%/${cf.rateUnit} is roughly equal to a reducing rate of ${Number(res.flat_to_reducing_annual_pct).toFixed(1)}% per year.</div>` : ''}
        <details><summary class="link" style="cursor:pointer;margin-top:8px">View schedule</summary>${schedTable(res.schedule || [])}</details>`;
    } catch (err) { if (my === calcSeq && $('#cprev')) box.innerHTML = `<span class="give">${esc(err.message)}</span>`; }
  }
  root.addEventListener('input', e => {
    if (e.target.id === 'cp' || e.target.id === 'cr' || e.target.id === 'cn') { cf.principal = root.querySelector('#cp').value; cf.rate = root.querySelector('#cr').value; cf.count = root.querySelector('#cn').value; queue(); }
  });
  bindChips(root, 'rt', v => { cf.rateType = v; root.querySelector('#crateRow').classList.toggle('hidden', v === 'none'); upd(); });
  bindChips(root, 'ru', v => { cf.rateUnit = v; upd(); });
  bindChips(root, 'fq', v => { cf.freq = v; const n = root.querySelector('#cn'); const d = {monthly: '12', weekly: '26', daily: '100'}[v]; n.value = d; cf.count = d; upd(); });
  root.querySelector('#cuse').onclick = () => go(`/loan-new?amt=${encodeURIComponent(cf.principal)}&type=${cf.rateType}&rate=${encodeURIComponent(cf.rate)}&unit=${cf.rateUnit}&freq=${cf.freq}&n=${encodeURIComponent(cf.count)}`);
  upd();
}

/* ================= REPORT ================= */
async function renderReport(seq) {
  const rep = state.report;
  const params = new URLSearchParams({range: rep.range, type: rep.type});
  if (rep.range === 'custom') { if (rep.from) params.set('date_from', rep.from); if (rep.to) params.set('date_to', rep.to); }
  const data = await api('/report?' + params.toString());
  if (seq !== renderSeq) return;
  const chip = (k, l) => `<button class="chip ${rep.range === k ? 'on' : ''}" onclick="state.report.range='${k}';render()">${l}</button>`;
  const tchip = (k, l) => `<button class="chip ${rep.type === k ? 'on' : ''}" onclick="state.report.type='${k}';render()">${l}</button>`;
  const l = data.loans, k = data.khata, tx = data.transactions || {payments: [], entries: []};
  const list = (data.transactions && (data.transactions.payments || []).length + (data.transactions.entries || []).length) || 0;
  $('#app').innerHTML = `
  <div class="top"><button class="iconbtn" onclick="goBack('/')" aria-label="Back">${I.back}</button><h1>Report</h1><button class="iconbtn" id="rshare" aria-label="Share">${I.share}</button></div>
  <div class="chips">${chip('today', 'Today')}${chip('week', 'Last 7 days')}${chip('month', 'This month')}${chip('last', 'Last month')}${chip('all', 'All time')}${chip('custom', 'Custom')}</div>
  ${rep.range === 'custom' ? `<div class="row2" style="padding:0 16px 8px"><input type="date" id="rf" value="${esc(rep.from || data.from)}"><input type="date" id="rt" value="${esc(rep.to || data.to)}"></div>` : ''}
  <div class="meta" style="padding:2px 16px 0">${esc(data.label)}</div>
  <div class="sectitle" style="margin-top:12px">Loans</div>
  <div class="stats">
    <div class="stat"><div class="lbl">Lent (${plural(l.loans_count, 'loan')})</div><div class="amt give">${rupees(l.lent_minor)}</div></div>
    <div class="stat"><div class="lbl">Collected</div><div class="amt get">${rupees(l.collected_minor)}</div></div>
    <div class="stat"><div class="lbl">Interest in collections (approx.)</div><div class="amt">${rupees(l.interest_approx_minor)}</div></div>
    <div class="stat"><div class="lbl">Waived / written off</div><div class="amt warn">${rupees(l.waived_minor)}</div></div>
  </div>
  <div class="sectitle">Khata</div>
  <div class="chips" style="padding-top:6px">${tchip('all', 'Everyone')}${tchip('customer', 'Customers')}${tchip('supplier', 'Suppliers')}</div>
  <div class="stats">
    <div class="stat"><div class="lbl">Gave / paid</div><div class="amt give">${rupees(k.gave_minor)}</div></div>
    <div class="stat"><div class="lbl">Got / bought</div><div class="amt get">${rupees(k.got_minor)}</div></div>
  </div>
  <div class="thead" style="margin-top:8px"><div class="c1">${plural(list, 'transaction')}</div><div class="c2">Out</div><div class="c3">In</div></div>
  ${(tx.payments || []).map(p => `<div class="erow" onclick="go('/loan/${p.loan_id}')"><div class="c1"><div class="d">${esc(p.party_name)} <span class="pill p-part">Loan</span></div><div class="n">${fmtDate(p.date)} · ${esc(p.method || '')}${p.note ? ' · ' + esc(p.note) : ''}</div></div><div class="c2"></div><div class="c3 get">${rupees(p.amount_minor)}</div></div>`).join('')}
  ${(tx.entries || []).map(e => `<div class="erow" onclick="go('/p/${e.party_id}')"><div class="c1"><div class="d">${esc(e.party_name)}</div><div class="n">${fmtDate(e.date)}${e.note ? ' · ' + esc(e.note) : ''}</div></div>
     <div class="c2 give">${e.kind === 'gave' ? rupees(e.amount_minor) : ''}</div><div class="c3 get">${e.kind === 'got' ? rupees(e.amount_minor) : ''}</div></div>`).join('')}
  ${!list ? `<div class="empty">${emptyGhost}<div>No transactions in this period.</div></div>` : ''}
  <div style="height:40px"></div>`;
  const rf = $('#rf'), rt = $('#rt');
  if (rf) rf.onchange = () => { state.report.from = rf.value; render(); };
  if (rt) rt.onchange = () => { state.report.to = rt.value; render(); };
  $('#rshare').onclick = () => shareText(data.summary_text);
}

/* ================= MORE / SETTINGS ================= */
function renderMore() {
  const st = state.settings;
  $('#app').innerHTML = `
  <div class="top"><div class="logo">${I.ghost}</div><div style="flex:1"><h1>More</h1><div class="sub">Tools &amp; settings</div></div></div>
  <div class="section">
    <button class="item" onclick="go('/collect')">${I.cal}<div class="t">Collections<div class="s">Overdue, due today and upcoming instalments</div></div></button>
    <button class="item" onclick="go('/report')">${I.chart}<div class="t">Reports<div class="s">Lending and khata totals by period</div></div></button>
    <button class="item" onclick="go('/calc')">${I.calc}<div class="t">EMI calculator<div class="s">Flat vs reducing, any frequency</div></div></button>
  </div>
  <div class="sectitle">Business</div>
  <div class="section">
    <button class="item" id="sb">${I.store}<div class="t">Business name<div class="s">${esc(st.business)}</div></div></button>
    <button class="item" id="su">${I.upi}<div class="t">UPI ID for reminders<div class="s">${st.upi ? esc(st.upi) : 'Not set. Added to reminders so borrowers can pay you'}</div></div></button>
    <button class="item" id="st">${I.msg}<div class="t">Reminder messages<div class="s">${st.tplLoan || st.tplKhata ? 'Custom template in use' : 'Using smart default messages'}</div></div></button>
  </div>
  <div class="sectitle">Notifications &amp; security</div>
  <div class="section">
    <button class="item" id="sr">${I.bell}<div class="t">Daily collection reminder<div class="s">${st.remind ? 'On at ' + fmtTime(st.remindAt) : 'Off'}</div></div></button>
    <button class="item" id="sl">${I.lock}<div class="t">App lock (PIN)<div class="s">${st.has_pin ? 'On. Tap to remove' : 'Off. Protect your books with a 4-digit PIN'}</div></div></button>
  </div>
  <div class="sectitle">Your data</div>
  <div class="section">
    <button class="item" id="sx">${I.up}<div class="t">Back up to a file<div class="s">Save a .json backup to your phone or Drive</div></div></button>
    <button class="item" id="si">${I.down}<div class="t">Restore or import<div class="s">GhostBook backup or LendDesk backup file</div></div></button>
    <button class="item" id="sc">${I.csv}<div class="t">Export CSV<div class="s">Loans, payments or khata, for Excel / Sheets</div></div></button>
    <button class="item" id="sd" style="color:var(--give)">${I.trash}<div class="t">Delete all data<div class="s">Wipes every customer, loan and entry</div></div></button>
  </div>
  <div class="sectitle">About</div>
  <div class="section"><div class="item">${I.info}<div class="t">GhostBook 2.5<div class="s wrap">Owner app backed by your LedgerBook server. Keep a backup file so you can restore your books on another device. WhatsApp and SMS buttons open your phone's apps with the message ready — you press send.</div></div></div></div>
  <div class="navpad"></div>${nav('more')}`;
  $('#sb').onclick = () => textSheet('Business name', st.business, async v => {
    state.settings = await api('/settings', {method: 'POST', body: {business: v || 'My Business'}});
  });
  $('#su').onclick = () => textSheet('UPI ID', st.upi, async v => {
    state.settings = await api('/settings', {method: 'POST', body: {upi: v}});
  }, 'e.g. yourname@okaxis');
  $('#st').onclick = templateSheet;
  $('#sr').onclick = reminderSheet;
  $('#sl').onclick = async () => {
    if (state.settings.has_pin) {
      if (await confirmBox('App lock', 'Remove the PIN?', 'Remove PIN', true)) {
        try { state.settings = await api('/pin', {method: 'DELETE'}); render(); toast('PIN removed'); }
        catch (err) { toast(err.message); }
      }
    } else setPinFlow();
  };
  $('#sx').onclick = async () => {
    try {
      const res = await fetch(API + '/backup');
      if (!res.ok) throw new Error('Could not create backup');
      const text = await res.text();
      let name = `GhostBook-backup-${today()}.json`;
      const cd = res.headers.get('content-disposition') || '';
      const m = cd.match(/filename="?([^";]+)"?/i); if (m) name = m[1];
      saveFile(name, 'application/json', text);
    } catch (err) { toast(err.message); }
  };
  $('#si').onclick = importFlow;
  $('#sc').onclick = async () => {
    const a = await dialog('Export CSV', 'Which data?', [{text: 'Loans', value: 'loans'}, {text: 'Payments', value: 'payments'}, {text: 'Khata', value: 'khata'}, {text: 'Cancel', value: null}]);
    if (a) exportCSV(a);
  };
  $('#sd').onclick = async () => {
    if (!await confirmBox('Delete everything?', 'All customers, suppliers, loans and entries will be permanently erased. Make a backup first.', 'Delete all', true)) return;
    if (!await confirmBox('Are you sure?', 'This really cannot be undone.', 'Yes, delete', true)) return;
    try {
      await api('/wipe', {method: 'POST'});
      state.tab = 'customer'; state.searchQ = ''; state.loanFilter = 'active'; state.loanQ = ''; khataCache = null; loansCache = null; loanCache.clear();
      history.replaceState(null, '', '#/');
      render(); toast('All data deleted');
    } catch (err) { toast(err.message); }
  };
}
function fmtTime(hm) {
  const [h, m] = (hm || '09:00').split(':').map(Number);
  const d = new Date(2000, 0, 1, h, m);
  return d.toLocaleTimeString('en-IN', {hour: 'numeric', minute: '2-digit'});
}
function textSheet(title, val, set, ph) {
  openSheet(`<h2>${esc(title)}</h2><input id="tv" maxlength="120" placeholder="${esc(ph || '')}" value="${esc(val || '')}"><button class="primary" id="ts">Save</button>`,
    sh => {
      const i = sh.querySelector('#tv'); setTimeout(() => i.focus(), 150);
      const btn = sh.querySelector('#ts');
      btn.onclick = async () => {
        setBusy(btn, true);
        try { await set(i.value.trim()); finishSheet(); toast('Saved'); }
        catch (err) { setBusy(btn, false); toast(err.message); }
      };
    });
}
function templateSheet() {
  const st = state.settings;
  openSheet(`<h2>Reminder messages</h2>
    <div class="note" style="margin-top:0">Leave blank to use GhostBook's smart messages (they change for overdue vs upcoming). Placeholders:<br>
    Loans: {name} {business} {overdue} {outstanding} {due_amount} {due_date} {instalment} {days} {upi}<br>Khata: {name} {business} {amount} {upi}</div>
    <label class="f">Loan reminder</label><textarea id="tl" rows="5" placeholder="Hello {name}, your instalment {instalment} of {due_amount} is due on {due_date}. Outstanding {outstanding}. UPI: {upi} — {business}">${esc(st.tplLoan || '')}</textarea>
    <label class="f">Khata reminder</label><textarea id="tk" rows="4" placeholder="Hi {name}, {amount} is pending with {business}. UPI: {upi}">${esc(st.tplKhata || '')}</textarea>
    <button class="primary" id="tsv">Save</button>`, sh => {
    const btn = sh.querySelector('#tsv');
    btn.onclick = async () => {
      setBusy(btn, true);
      try {
        state.settings = await api('/settings', {method: 'POST', body: {
          tplLoan: sh.querySelector('#tl').value.trim(), tplKhata: sh.querySelector('#tk').value.trim()
        }});
        finishSheet(); toast('Saved');
      } catch (err) { setBusy(btn, false); toast(err.message); }
    };
  });
}
function reminderSheet() {
  const st = state.settings;
  openSheet(`<h2>Daily collection reminder</h2>
    <div class="note" style="margin-top:0">Saves your preferred daily summary time on the server. On supported devices this can drive a daily notification. In this web app, use Remind and Remind all to open WhatsApp or SMS with the message ready.</div>
    <div class="switch"><span>Reminder on</span><input type="checkbox" id="ron" ${st.remind ? 'checked' : ''}></div>
    <label class="f">Time</label><input id="rat" type="time" value="${st.remindAt || '09:00'}">
    <button class="primary" id="rsv">Save</button>`, sh => {
    const btn = sh.querySelector('#rsv');
    btn.onclick = async () => {
      const remind = sh.querySelector('#ron').checked; const remindAt = sh.querySelector('#rat').value || '09:00';
      setBusy(btn, true);
      try {
        state.settings = await api('/settings', {method: 'POST', body: {remind, remindAt}});
        finishSheet(); toast(remind ? 'Reminder set for ' + fmtTime(remindAt) : 'Reminder off');
      } catch (err) { setBusy(btn, false); toast(err.message); }
    };
  });
}
async function exportCSV(kind) {
  try {
    const res = await fetch(API + '/export.csv?kind=' + encodeURIComponent(kind));
    if (!res.ok) throw new Error('Could not export CSV');
    const text = await res.text();
    let name = `GhostBook-${kind}-${today()}.csv`;
    const cd = res.headers.get('content-disposition') || '';
    const m = cd.match(/filename="?([^";]+)"?/i); if (m) name = m[1];
    saveFile(name, 'text/csv', text);
  } catch (err) { toast(err.message); }
}
function importFlow() {
  openSheet(`<h2>Restore or import</h2>
    <button class="primary" id="ifile" style="margin-top:0">Choose backup file</button>
    <div class="note">Accepts a GhostBook backup (.json) or a LendDesk backup (lenddesk-backup.json). LendDesk loans are <b>added</b> to your current data; a GhostBook backup <b>replaces</b> it.</div>
    <label class="f">…or paste a backup code from GhostBook 1.0</label><textarea id="icode" rows="4" placeholder="GHOSTBOOK1:..."></textarea>
    <button class="secondary" id="igo">Restore from code</button>`, sh => {
    sh.querySelector('#ifile').onclick = () => { const f = $('#filepick'); f.value = ''; f.click(); };
    sh.querySelector('#igo').onclick = () => {
      const raw = sh.querySelector('#icode').value.trim();
      try {
        if (!raw.startsWith('GHOSTBOOK1:')) throw new Error('bad prefix');
        const bin = atob(raw.slice(11).trim());
        const bytes = Uint8Array.from(bin, c => c.charCodeAt(0));
        const obj = JSON.parse(new TextDecoder().decode(bytes));
        importObject(obj);
      } catch (e) { toast("That doesn't look like a valid backup code"); }
    };
  });
}
$('#filepick').addEventListener('change', e => {
  const f = e.target.files && e.target.files[0]; if (!f) return;
  const r = new FileReader();
  r.onload = () => {
    try { importObject(JSON.parse(String(r.result).replace(/^\uFEFF/, ''))); }
    catch (err) { toast('Could not read that file. Is it a .json backup?'); }
  };
  r.onerror = () => toast('Could not open the file');
  r.readAsText(f);
});
async function importObject(obj) {
  if (!obj || typeof obj !== 'object') return toast("That file isn't a GhostBook or LendDesk backup");
  let envelope = null, data = null;
  if (obj.app === 'GhostBook' && obj.data) { envelope = obj; data = obj.data; }
  else if (Array.isArray(obj.parties) && Array.isArray(obj.entries)) {
    data = obj;
    envelope = {app: 'GhostBook', version: 2, exported: new Date().toISOString(), data: obj};
  }
  if (envelope && data) {
    const nl = (data.loans || []).length; const np = (data.parties || []).length; const ne = (data.entries || []).length;
    if (!await confirmBox('Replace current data?', `Restore ${plural(np, 'person', 'people')}, ${plural(ne, 'khata entry', 'khata entries')} and ${plural(nl, 'loan')}. Current data will be replaced.`, 'Restore', true)) return;
    try {
      const res = await api('/restore?mode=replace', {method: 'POST', body: envelope});
      const cs = res.created || {};
      closeSheet();
      history.replaceState(null, '', '#/');
      state.tab = 'customer'; state.searchQ = ''; state.loanFilter = 'active'; state.loanQ = ''; khataCache = null; loansCache = null; loanCache.clear();
      render();
      toast(`Backup restored · ${cs.loans || nl} loan(s), ${cs.customers || np} ${np === 1 ? 'person' : 'people'}`);
    } catch (err) { toast(err.message); }
    return;
  }
  if (Array.isArray(obj.loans) && !Array.isArray(obj.parties) && obj.app !== 'GhostBook') {
    const src = obj.loans.filter(l => l && l.name && Number(String(l.principal).replace(/[^0-9.]/g, '')) > 0 && Number(l.months) > 0);
    if (!src.length) return toast('No loans found in that file');
    if (!await confirmBox('Import from LendDesk?', `Add ${plural(src.length, 'loan')} with their payments. Borrowers are matched to existing customers by mobile number.`, 'Import')) return;
    try {
      const res = await api('/restore?mode=merge', {method: 'POST', body: obj});
      closeSheet();
      history.replaceState(null, '', '#/loans');
      khataCache = null; loansCache = null;
      render();
      toast(`Imported ${plural(res.added || 0, 'loan')}${res.skipped ? `, ${res.skipped} already imported` : ''}`);
    } catch (err) { toast(err.message); }
    return;
  }
  toast("That file isn't a GhostBook or LendDesk backup");
}

/* ================= PIN lock ================= */
function pinPad(title, sub, onDone, cancellable, onCancel) {
  const el = document.createElement('div'); el.className = 'lock'; let val = ''; let busy = false;
  const draw = () => { el.querySelector('.dots').innerHTML = [0, 1, 2, 3].map(i => `<i class="${i < val.length ? 'f' : ''}"></i>`).join(''); };
  el.innerHTML = `<div class="ghostbig">${I.ghost}</div><h2>${esc(title)}</h2><p>${esc(sub)}</p><div class="dots"></div>
   <div class="keys">${[1, 2, 3, 4, 5, 6, 7, 8, 9].map(n => `<button data-n="${n}">${n}</button>`).join('')}<button data-n="x" style="font-size:15px">⌫</button><button data-n="0">0</button><button data-n="c" style="font-size:14px">${cancellable ? 'Cancel' : ''}</button></div>`;
  el.querySelector('.keys').addEventListener('click', async e => {
    const b = e.target.closest('button'); if (!b || busy) return; const n = b.dataset.n;
    if (n === 'x') val = val.slice(0, -1);
    else if (n === 'c') { if (cancellable) { el.remove(); if (onCancel) onCancel(); } return; }
    else if (val.length < 4) val += n;
    draw();
    if (val.length === 4) {
      busy = true;
      const ok = await onDone(val);
      busy = false;
      if (ok) { el.remove(); if (onCancel) onCancel(); }
      else { val = ''; const d = el.querySelector('.dots'); d.classList.add('shake'); setTimeout(() => { d.classList.remove('shake'); draw(); }, 350); }
    }
  });
  document.body.appendChild(el); draw(); return el;
}
function setPinFlow() {
  pinPad('Set a PIN', 'Choose 4 digits to lock GhostBook', async first => {
    pinPad('Confirm PIN', 'Enter the same 4 digits again', async v => {
      if (v !== first) { toast("PINs didn't match"); return false; }
      try { state.settings = await api('/pin', {method: 'POST', body: {pin: v}}); render(); toast('App lock is on'); return true; }
      catch (err) { toast(err.message); return false; }
    }, true, () => {});
    return true;
  }, true, () => {});
}
function lockIfNeeded(afterUnlock) {
  if (!state.settings || !state.settings.has_pin || $('.lock')) { if (afterUnlock) afterUnlock(); return; }
  pinPad('GhostBook is locked', 'Enter your 4-digit PIN', async v => {
    try { await api('/pin/verify', {method: 'POST', body: {pin: v}}); if (afterUnlock) afterUnlock(); else render(); return true; }
    catch (err) { toast('Wrong PIN'); return false; }
  }, false);
}
let hiddenAt = 0;
document.addEventListener('visibilitychange', () => {
  if (document.hidden) hiddenAt = Date.now();
  else {
    if (state.settings && state.settings.has_pin && hiddenAt && Date.now() - hiddenAt > 60000) lockIfNeeded();
    else if (hiddenAt && Date.now() - hiddenAt > 30000) render();
  }
});

/* ================= boot ================= */
async function boot() {
  try {
    state.settings = await api('/settings');
  } catch (err) {
    $('#app').innerHTML = `<div class="top"><div class="logo">${I.ghost}</div><h1>GhostBook</h1></div>
      <div class="empty">${emptyGhost}<div>${esc(err.message || 'Could not load the app.')}</div><br><button class="primary" style="max-width:220px;margin:12px auto 0" onclick="boot()">Try again</button></div>`;
    return;
  }
  const start = () => { render(); };
  if (state.settings.has_pin) lockIfNeeded(start); else start();
}
boot();
