/* LePost — app.js (merged final)
   UI dari ui_baru, disambungkan ke api.py yang sudah lengkap.
   Perbaikan: /me, /public, /signup, /redeem, /admin/*, broadcast, grafik, undefined. */

const API = '/api';
const TABS = ['dashboard', 'posts', 'bypass', 'logs', 'support', 'accounts', 'rpc', 'auto-reply', 'admin'];
const REFRESH_MS = 10000;

const state = {
  token: localStorage.getItem('token') || '',
  me: null,
  accounts: [],
  queries: [],
  logs: [],
  logFilter: 'ALL',
  logSearch: '',
  channels: { post: [], bypass: [] },
  reqId: { post: 0, bypass: 0, ch: 0 },
  bypassRef: '',
  isAutoAll: false,
  isBypassAll: false,
  sig: {},
  loaded: {},
  bgErr: {},
  openers: {},
  contact: null,
  editEmbed: {},
  refreshTimer: null,   // id setInterval refreshCurrent, dibersihkan saat expired
  countdownTimer: null, // id setInterval tickCountdown
};

/* ───────── util ───────── */
const $ = id => document.getElementById(id);
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const chn = n => (n ? '#' + String(n).replace(/^#+/, '') : '');
const fixMsg = m => String(m ?? '').replace(/#{2,}/g, '#');
const sum = arr => arr.reduce((a, b) => a + b, 0);
const pad = n => String(n).padStart(2, '0');
const setText = (el, v) => {
  const node = typeof el === 'string' ? $(el) : el;
  if (node && node.textContent !== String(v)) node.textContent = v;
};
// Bug #7 fix: JSON.stringify tidak stable untuk object dengan key urutan berbeda
// (misalnya dari Python dict yang tidak ordered). Pakai replacer yang sort key
// agar object dengan data sama tapi urutan key beda tidak trigger re-render.
function stableStringify(val) {
  if (Array.isArray(val)) return '[' + val.map(stableStringify).join(',') + ']';
  if (val !== null && typeof val === 'object') {
    const keys = Object.keys(val).sort();
    return '{' + keys.map(k => JSON.stringify(k) + ':' + stableStringify(val[k])).join(',') + '}';
  }
  return JSON.stringify(val);
}
const changed = (key, value) => {
  const s = stableStringify(value);
  if (state.sig[key] === s) return false;
  state.sig[key] = s;
  return true;
};
const FOCUSABLE = 'a[href],button:not([disabled]),input:not([disabled]):not([type=hidden]),select:not([disabled]),textarea:not([disabled]),[tabindex]:not([tabindex="-1"])';

const PATHS = {
  play: '<path d="M8 5v14l11-7z" fill="currentColor" stroke="none"/>',
  stop: '<rect x="6" y="6" width="12" height="12" rx="2" fill="currentColor" stroke="none"/>',
  edit: '<path d="M12 20h9"/><path d="M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4z"/>',
  copy: '<rect x="9" y="9" width="11" height="11" rx="2"/><path d="M5 15V6a2 2 0 0 1 2-2h9"/>',
  trash: '<path d="M3 6h18M8 6V4h8v2M5 6l1 14h12l1-14M10 11v6M14 11v6"/>',
  clock: '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
  users: '<circle cx="9" cy="8" r="3.5"/><path d="M2.5 20a6.5 6.5 0 0 1 13 0M16 4.5a3.5 3.5 0 0 1 0 7M21.5 20a6.5 6.5 0 0 0-4-6"/>',
  send: '<path d="M22 2L11 13"/><path d="M22 2l-7 20-4-9-9-4z"/>',
  plus: '<path d="M12 5v14M5 12h14"/>',
  refresh: '<path d="M21 12a9 9 0 1 1-2.6-6.4L21 8"/><path d="M21 3v5h-5"/>',
  key: '<circle cx="8" cy="15" r="4"/><path d="M12 11.5l1.5 1.5L16 10l1.5 1.5"/>',
};
const icon = (name, cls = '') =>
  `<svg class="ico ${cls}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false">${PATHS[name] || ''}</svg>`;

function shortTime(ts) {
  if (!ts) return '';
  const d = new Date(ts);
  return isNaN(d) ? String(ts) : `${pad(d.getMonth()+1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}
function fullTime(ts) {
  if (!ts) return '';
  const d = new Date(ts);
  return isNaN(d) ? String(ts) : d.toLocaleString('sv-SE');
}
function fmtDur(sec) {
  sec = Math.max(0, Math.floor(sec));
  const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), x = sec % 60;
  if (h) return `${h}j ${m}m`;
  if (m) return `${m}m ${pad(x)}dtk`;
  return `${x}dtk`;
}
function dayLabel(date) {
  if (!date) return '-';
  const d = new Date(date + 'T00:00:00Z');
  return isNaN(d) ? '-' : d.toLocaleDateString((window.lepostLocale?.() || 'id-ID'), { weekday: 'short', timeZone: 'UTC' });
}
function nextOf(q) {
  if (!q) return '';
  const bypass = q.query_type === 'bypass';
  const n = Math.max((q.bypass_data || []).length, 1);
  // Bug fix: sesuaikan dengan logika worker: delay_sec = delay_min*60/n (untuk bypass)
  // delay_min sekarang = totalSM (menit penuh per siklus), worker bagi n untuk dapat jeda per akun
  const gap = Math.max((q.delay_min * 60) / (bypass ? n : 1), 5) * 1000;
  const last = q.last_run ? new Date(q.last_run).getTime() : 0;
  return last ? last + gap : '';
}

/* ───────── skeleton / empty / error ───────── */
const skeleton = n =>
  `<div class="stack" role="status" aria-label="Memuat data">${Array.from({length:n},()=>'<div class="skel" aria-hidden="true"></div>').join('')}</div>`;
const errorBlock = (title, msg) =>
  `<div class="notice" role="alert"><div><p class="notice-title">${esc(title)}</p><p class="notice-msg">${esc(msg)}</p></div><button type="button" class="btn" data-act="refresh">${icon('refresh')}Coba lagi</button></div>`;
const emptyBlock = (title, text, act, label, emblem = icon('send')) =>
  `<div class="empty"><span class="empty-ic${emblem === emptyBrandLogo ? ' empty-ic-brand' : ''}" aria-hidden="true">${emblem}</span><h3>${esc(title)}</h3><p>${esc(text)}</p>${act?`<button type="button" class="btn btn-primary" data-act="${act}">${icon('plus')}${esc(label)}</button>`:''}</div>`;
const emptyBrandLogo = '<img class="empty-brand-logo" src="/static/lepost-logo-192.webp" alt="">';
const inlineEmpty = (title, sub) =>
  `<div class="inline-empty"><p class="ie-title">${esc(title)}</p><p class="ie-sub">${esc(sub)}</p></div>`;

let toastTimer;
function toast(msg, isErr = false) {
  const t = $('toast');
  const panel = topOverlay()?.querySelector('.dlg, .dialog');
  if (isErr && panel) {
    let error = panel.querySelector('.dialog-feedback');
    if (!error) {
      error = document.createElement('p');
      error.className = 'dialog-feedback';
      error.setAttribute('role', 'alert');
      panel.firstElementChild?.after(error);
    }
    error.textContent = msg;
    error.hidden = false;
    error.scrollIntoView({ block: 'nearest', behavior: 'instant' });
    clearTimeout(toastTimer);
    t.classList.remove('show');
    return;
  }
  t.classList.toggle('err', isErr);
  $('toast-msg').textContent = msg;
  t.classList.add('show');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => t.classList.remove('show'), 3500);
}
function reportBg(key, msg) {
  if (state.bgErr[key]) return;
  state.bgErr[key] = true;
  toast(msg, true);
}
const clearBg = key => { state.bgErr[key] = false; };

/* ───────── api ───────── */
async function api(path, opts = {}) {
  const headers = { 'Content-Type': 'application/json' };
  if (state.token) headers.Authorization = 'Bearer ' + state.token;
  const { timeoutMs, ...fetchOpts } = opts;
  const controller = timeoutMs ? new AbortController() : null;
  const timer = controller ? setTimeout(() => controller.abort(), timeoutMs) : null;
  let r;
  try {
    try {
      r = await fetch(API + path, { ...fetchOpts, headers, ...(controller ? { signal: controller.signal } : {}) });
    } catch {
      if (controller?.signal.aborted) throw new Error('Server terlalu lama merespons. Coba lagi.');
      throw new Error('Tidak bisa terhubung ke server.');
    }
    if (r.status === 401 && path !== '/login') { logout(); throw new Error('Sesi habis, login lagi.'); }
    let txt;
    try { txt = await r.text(); }
    catch (e) {
      if (controller?.signal.aborted) throw new Error('Server terlalu lama merespons. Coba lagi.');
      throw e;
    }
    let data = {};
    try { data = txt ? JSON.parse(txt) : {}; } catch { data = { raw: txt }; }
    if (!r.ok) {
      let msg = 'Terjadi kesalahan di server.';
      if (typeof data.detail === 'string') msg = data.detail;
      else if (Array.isArray(data.detail)) msg = data.detail.map(d => (d.loc ? d.loc.slice(1).join('.') + ': ' : '') + d.msg).join('; ');
      if (/^\/(?:fetch\/(?:guilds|channels)\/|accounts\/\d+\/(?:presence|sync-profile)(?:$|\?))/.test(path)) {
        await refreshAccountStatusView();
      }
      throw new Error(msg);
    }
    return data;
  } finally {
    if (timer) clearTimeout(timer);
  }
}

const CONTACT_ICONS = {
  WhatsApp: `<svg class="contact-platform-ico" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M17.472 14.382c-.297-.149-1.758-.867-2.03-.967-.273-.099-.471-.148-.67.15-.197.297-.767.966-.94 1.164-.173.199-.347.223-.644.075-.297-.15-1.255-.463-2.39-1.475-.883-.788-1.48-1.761-1.653-2.059-.173-.297-.018-.458.13-.606.134-.133.298-.347.446-.52.149-.174.198-.298.298-.497.099-.198.05-.371-.025-.52-.075-.149-.669-1.612-.916-2.207-.242-.579-.487-.5-.669-.51-.173-.008-.371-.01-.57-.01-.198 0-.52.074-.792.372-.272.297-1.04 1.016-1.04 2.479 0 1.462 1.065 2.875 1.213 3.074.149.198 2.096 3.2 5.077 4.487.709.306 1.262.489 1.694.625.712.227 1.36.195 1.871.118.571-.085 1.758-.719 2.006-1.413.248-.694.248-1.289.173-1.413-.074-.124-.272-.198-.57-.347z"/><path d="M12 0C5.373 0 0 5.373 0 12c0 2.129.558 4.126 1.533 5.857L.057 23.857a.5.5 0 0 0 .619.633l6.19-1.63A11.95 11.95 0 0 0 12 24c6.627 0 12-5.373 12-12S18.627 0 12 0zm0 22c-1.861 0-3.609-.5-5.112-1.374l-.363-.214-3.76.991 1.009-3.68-.234-.381A9.943 9.943 0 0 1 2 12C2 6.477 6.477 2 12 2s10 4.477 10 10-4.477 10-10 10z"/></svg>`,
  Telegram: `<svg class="contact-platform-ico" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M12 0C5.373 0 0 5.373 0 12s5.373 12 12 12 12-5.373 12-12S18.627 0 12 0zm5.894 8.221-1.97 9.28c-.145.658-.537.818-1.084.508l-3-2.21-1.447 1.394c-.16.16-.295.295-.605.295l.213-3.053 5.56-5.023c.242-.213-.054-.333-.373-.12L7.293 13.69l-2.981-.934c-.648-.204-.66-.648.136-.961l11.647-4.491c.54-.194 1.012.13.799.917z"/></svg>`,
  Discord: `<svg class="contact-platform-ico" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M20.317 4.37a19.791 19.791 0 0 0-4.885-1.515.074.074 0 0 0-.079.037c-.21.375-.444.864-.608 1.25a18.27 18.27 0 0 0-5.487 0 12.64 12.64 0 0 0-.617-1.25.077.077 0 0 0-.079-.037A19.736 19.736 0 0 0 3.677 4.37a.07.07 0 0 0-.032.027C.533 9.046-.32 13.58.099 18.057a.082.082 0 0 0 .031.057 19.9 19.9 0 0 0 5.993 3.03.078.078 0 0 0 .084-.028 14.09 14.09 0 0 0 1.226-1.994.076.076 0 0 0-.041-.106 13.107 13.107 0 0 1-1.872-.892.077.077 0 0 1-.008-.128 10.2 10.2 0 0 0 .372-.292.074.074 0 0 1 .077-.01c3.928 1.793 8.18 1.793 12.062 0a.074.074 0 0 1 .078.01c.12.098.246.198.373.292a.077.077 0 0 1-.006.127 12.299 12.299 0 0 1-1.873.892.077.077 0 0 0-.041.107c.36.698.772 1.362 1.225 1.993a.076.076 0 0 0 .084.028 19.839 19.839 0 0 0 6.002-3.03.077.077 0 0 0 .032-.054c.5-5.177-.838-9.674-3.549-13.66a.061.061 0 0 0-.031-.03zM8.02 15.33c-1.183 0-2.157-1.085-2.157-2.419 0-1.333.956-2.419 2.157-2.419 1.21 0 2.176 1.096 2.157 2.42 0 1.333-.956 2.418-2.157 2.418zm7.975 0c-1.183 0-2.157-1.085-2.157-2.419 0-1.333.955-2.419 2.157-2.419 1.21 0 2.176 1.096 2.157 2.42 0 1.333-.946 2.418-2.157 2.418z"/></svg>`,
};

function contactHtml(c) {
  if (!c) return '<p class="hint">Kontak owner belum diatur.</p>';
  const items = [];
  if (c.wa) items.push(['WhatsApp', '+' + c.wa, `https://wa.me/${encodeURIComponent(c.wa)}`, '#25D366']);
  if (c.telegram) items.push(['Telegram', '@' + c.telegram, `https://t.me/${encodeURIComponent(c.telegram)}`, '#229ED9']);
  if (c.discord) {
    // Sanitasi: hanya izinkan URL yang sudah https:// Discord, atau bangun dari value mentah
    // Cegah javascript: / data: / vbscript: injection dari env var
    let discordUrl;
    let discordLabel = String(c.discord).trim();
    const ownerContact = document.querySelector('#kontak .contact-item-discord');
    const ownerHandle = ownerContact?.querySelector('.contact-item-body span').textContent;
    const handle = discordLabel.replace(/^@/, '').toLowerCase();
    if (ownerContact && (handle === 'garox089' || handle === ownerHandle?.slice(1).toLowerCase() ||
        discordLabel === ownerContact.href || discordLabel === ownerContact.href.split('/').pop())) {
      discordUrl = ownerContact.href;
      discordLabel = ownerHandle;
    } else if (/^https:\/\/(discord\.com|discordapp\.com|discord\.gg)\//i.test(discordLabel)) {
      discordUrl = discordLabel;
    } else if (discordLabel.includes('/')) {
      discordUrl = `https://discord.gg/${encodeURIComponent(discordLabel)}`;
    } else {
      discordUrl = `https://discord.com/users/${encodeURIComponent(discordLabel)}`;
    }
    items.push(['Discord', discordLabel, discordUrl, '#5865F2']);
  }
  if (!items.length) return '<p class="hint">Kontak owner belum diatur.</p>';
  return items.map(([n, v, href, color]) =>
    `<a class="contact-item contact-item-${n.toLowerCase()}" href="${esc(href)}" target="_blank" rel="noopener">
      <span class="contact-platform-icon" style="--platform-color:${color}" aria-hidden="true">${CONTACT_ICONS[n] || ''}</span>
      <div class="contact-item-body"><b>${n}</b><span>${esc(v)}</span></div>
      <svg class="contact-arrow" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><path d="M5 12h14M12 5l7 7-7 7"/></svg>
    </a>`
  ).join('');
}

async function loadContact() {
  try {
    const c = await api('/public');
    state.contact = c;
  } catch {
    // contact optional, abaikan error
  }
}

function logout() {
  state.token = '';
  localStorage.removeItem('lepost_show_home');
  localStorage.removeItem('token');
  location.reload();
}

/* ───────── lisensi ───────── */
function fmtLeft(sec) {
  if (sec == null) return 'Tanpa batas';
  if (sec <= 0) return 'Habis';
  const d = Math.floor(sec / 86400), h = Math.floor((sec % 86400) / 3600);
  return d > 0 ? `${d} hari ${h} jam` : `${h} jam ${Math.floor((sec % 3600) / 60)} menit`;
}
const lim = n => (n ? String(n) : '∞');

function renderMe() {
  const m = state.me; if (!m) return;
  if (m.discord_id) localStorage.setItem('discord_connected_before', '1');
  const b = $('hdr-lic');
  const profileName = $('sidebar-profile-name'), profilePlan = $('sidebar-profile-plan');
  if (profileName) profileName.textContent = m.discord_name || m.username;
  const avatar = document.querySelector(".sidebar-profile-avatar");
  if (avatar && /^\d+$/.test(m.discord_id || "") && /^(?:a_)?[a-f0-9]{32}$/.test(m.discord_avatar || "")) { avatar.textContent = ""; avatar.style.backgroundImage = `url(https://cdn.discordapp.com/avatars/${m.discord_id}/${m.discord_avatar}.png?size=64)`; avatar.style.backgroundSize = "cover"; }
  if (profilePlan) {
    const active = m.has_license && !m.expired;
    const planName = m.plan_name ? m.plan_name[0].toUpperCase() + m.plan_name.slice(1) : '';
    const label = m.is_admin ? 'Admin' : active && planName ? 'Paket ' + planName : 'Paket aktif';
    profilePlan.textContent = m.is_admin || active
      ? label
      : m.has_license ? 'Paket kedaluwarsa' : 'Belum ada paket';
    profilePlan.dataset.status = m.is_admin || active ? 'active' : m.has_license ? 'expired' : 'none';
    profilePlan.hidden = false;
  }
  if (m.is_admin || m.is_staff) {
    const navAdmin = $('nav-admin');
    if (navAdmin) navAdmin.hidden = false;
    const navAdminDiv = $('nav-admin-divider');
    if (navAdminDiv) navAdminDiv.hidden = false;
  }
  if (m.is_admin) {
    if (b) b.hidden = true;
    return;
  }
  if (!b) return;
  b.hidden = false;
  const soon = m.seconds_left != null && m.seconds_left < 3 * 86400;
  b.className = 'pill ' + (!m.has_license || m.expired ? 'pill-off' : soon ? 'pill-warn' : 'pill-on');
  b.textContent = !m.has_license ? 'Belum ada paket' : m.expired ? 'Masa aktif habis' : fmtLeft(m.seconds_left);
}

function openLicense(opener) {
  const m = state.me; if (!m) return;
  const row = (k, v) =>
    `<div class="acc-row"><div class="acc-text"><p class="acc-meta">${k}</p><p class="acc-name">${v}</p></div></div>`;
  $('lic-info').innerHTML = m.is_admin
    ? row('Akun', '<span data-user-content>' + esc(m.discord_name || m.username) + '</span>' + ' (admin)')
    : row('Akun', '<span data-user-content>' + esc(m.discord_name || m.username) + '</span>')
      + row('Discord ID', esc(m.discord_id || 'Belum tertaut'))
      + row('Paket', !m.has_license ? 'Belum ada paket' : m.expired ? 'Kedaluwarsa' : m.plan_name ? esc(m.plan_name[0].toUpperCase() + m.plan_name.slice(1)) : 'Aktif')
      + (m.has_license ? row('Sisa masa aktif', m.expired ? 'Habis' : esc(fmtLeft(m.seconds_left)))
      + row('Akun Discord', `${m.accounts} / ${lim(m.max_accounts)}`)
      + row('Jadwal', `${m.queries} / ${lim(m.max_queries)}`) : '');
  $('package-discord-link').textContent = m.has_license ? 'Perpanjang / upgrade lewat Discord' : 'Pesan paket lewat Discord';
  $('package-purchase-help').textContent = m.has_license
    ? 'Paketmu tetap tersimpan meski pindah browser. Untuk memperpanjang atau upgrade, buat ticket atau hubungi owner di server Discord LePost. Admin memperbarui paket setelah pembayaran dikonfirmasi.'
    : 'Untuk membeli paket, buat ticket atau hubungi owner di server Discord LePost. Admin mengaktifkan paket langsung ke akun Discord kamu setelah pembayaran dikonfirmasi.';
  const linkButton = $('discord-link');
  if (linkButton) linkButton.hidden = Boolean(m.discord_id);
  openDialog('dlg-lic', opener);
}

/* ───────── broadcast banner ───────── */
async function loadBroadcastBanner() {
  try {
    const bc = await api('/broadcast');
    if (!bc || !bc.message || !bc.message.trim()) return;
    // sisipkan banner di bawah header app
    const existing = document.getElementById('bc-banner');
    if (existing) existing.remove();
    const typeMap = { info: 'notice-info', warn: 'notice-warn', danger: 'notice-danger' };
    const cls = typeMap[bc.type] || 'notice-info';
    const banner = document.createElement('div');
    banner.id = 'bc-banner';
    banner.className = `notice ${cls}`;
    banner.setAttribute('role', 'alert');
    banner.style.cssText = 'margin:0 0 12px;border-radius:10px;';
    // Kalau notif per-user, tampilkan tombol dismiss
    const dismissBtn = bc.user_broadcast_id
      ? `<button onclick="dismissUserBroadcast(${bc.user_broadcast_id})" style="margin-top:8px;padding:4px 12px;border:none;border-radius:6px;cursor:pointer;background:rgba(0,0,0,0.15);color:inherit;font-size:0.85em;">Tutup</button>`
      : '';
    banner.innerHTML = `<div><p class="notice-title">${bc.type === 'danger' ? 'Penting' : bc.type === 'warn' ? 'Perhatian' : 'Info'}</p><p class="notice-msg" data-user-content>${esc(bc.message)}</p>${dismissBtn}</div>`;
    const main = $('main');
    if (main) main.prepend(banner);
  } catch { /* broadcast optional, abaikan error */ }
}

async function triggerExpiryNotify() {
  const r = await api('/admin/trigger-expiry-notify', { method: 'POST' });
  alert('Notif H-3 dikirim ke ' + (r.notified || 0) + ' user.');
}

async function dismissUserBroadcast(id) {
  try {
    await api(`/broadcast/dismiss/${id}`, { method: 'POST' });
    const banner = document.getElementById('bc-banner');
    if (banner) banner.remove();
  } catch { /* abaikan */ }
}

/* ───────── panel admin ───────── */
async function copyText(t) {
  try { await navigator.clipboard.writeText(t); }
  catch {
    const ta = document.createElement('textarea');
    ta.value = t; document.body.append(ta); ta.select();
    try { document.execCommand('copy'); } finally { ta.remove(); }
  }
  toast('Disalin.');
}

let _activeAdminTab = sessionStorage.getItem('lepost-admin-tab') || 'users';
let _adminMonitorTimer = null;
let _adminMonitorLoading = false;
let _adminAnalyticsLoading = false;
let _adminUserPage = 1, _adminUserPages = 1;
function setAdminTab(tab) {
  const allowed = ['users', 'stats', 'analytics', 'monitoring', 'security', 'broadcast', 'blacklist'];
  const permissions = state.me?.admin_permissions || [];
  const isOwner = state.me?.admin_role === 'owner';
  const available = allowed.filter(name => {
    const button = document.querySelector(`[data-atab="${name}"]`);
    const required = button?.dataset.permission;
    return !required || isOwner || permissions.includes(required);
  });
  document.querySelectorAll('[data-atab]').forEach(button => {
    const required = button.dataset.permission;
    button.hidden = !!required && !isOwner && !permissions.includes(required);
  });
  if (!available.includes(tab)) tab = available[0] || 'users';
  _activeAdminTab = tab;
  sessionStorage.setItem('lepost-admin-tab', tab);
  const sectionSelect = $('admin-section-select');
  if (sectionSelect) {
    sectionSelect.replaceChildren(...available.map(name => {
      const option = document.createElement('option'); option.value = name;
      option.textContent = document.querySelector(`[data-atab="${name}"]`).textContent;
      return option;
    }));
    sectionSelect.value = tab;
  }
  document.querySelectorAll('.admin-nav-group').forEach(group => {
    group.hidden = ![...group.querySelectorAll('[data-atab]')].some(button => !button.hidden);
  });

  document.querySelectorAll('[data-atab]').forEach(b =>
    b.setAttribute('aria-pressed', String(b.dataset.atab === tab)));
  $('atab-users').hidden = tab !== 'users';
  $('atab-stats').hidden = tab !== 'stats';
  $('atab-analytics').hidden = tab !== 'analytics';
  $('atab-monitoring').hidden = tab !== 'monitoring';
  $('atab-security').hidden = tab !== 'security';
  $('atab-broadcast').hidden = tab !== 'broadcast';
  $('atab-blacklist').hidden = tab !== 'blacklist';

  if (_adminMonitorTimer) clearInterval(_adminMonitorTimer);
  _adminMonitorTimer = null;
  if (tab === 'users') loadAdminUsers();
  else if (tab === 'stats') loadAdminStats();
  else if (tab === 'analytics') loadAdminAnalytics();
  else if (tab === 'monitoring') {
    loadAdminMonitoring();
    _adminMonitorTimer = setInterval(() => {
      const adminView = document.querySelector('[data-view="admin"]');
      if (_activeAdminTab === 'monitoring' && adminView && !adminView.hidden && !document.hidden) {
        loadAdminMonitoring();
      }
    }, 15000);
  } else if (tab === 'security') loadAdminSecurity();
  else if (tab === 'broadcast') loadBroadcastCurrent();
  else if (tab === 'blacklist') loadBlacklist();
}

function openAdmin(opener) { navigate('admin'); }

const fmtDate = iso => iso
  ? new Date(iso).toLocaleDateString((window.lepostLocale?.() || 'id-ID'), { day: 'numeric', month: 'short', year: 'numeric' })
  : '-';

function filterAdminRows(listId, searchId, statusId) {
  const list = $(listId), search = $(searchId), status = statusId ? $(statusId) : null;
  if (!list || !search) return;
  const term = search.value.trim().toLocaleLowerCase('id-ID');
  const selected = status ? status.value : 'all';
  Array.from(list.children).forEach(row => {
    // Abaikan placeholder kosong/loading; filter hanya kartu data.
    if (!row.classList.contains('acc-row') && !row.classList.contains('acc-item')) return;
    const matchesText = row.textContent.toLocaleLowerCase('id-ID').includes(term);
    const matchesStatus = !status || selected === 'all' || row.dataset.keyStatus === selected;
    row.hidden = !(matchesText && matchesStatus);
  });
}

async function loadAdminMonitoring() {
  if (_adminMonitorLoading) return;
  const box = $('admin-monitoring-box');
  const updated = $('monitor-updated');
  if (!box) return;
  _adminMonitorLoading = true;
  try {
    const r = await api('/admin/monitoring/overview', { timeoutMs: 20000 });
    const d = r.database || {}, w = r.workers || {}, host = r.host || {}, scheduler = r.scheduler || {};
    const cards = [
      ['Pelanggan', d.customers ?? '—'],
      ['Akun Discord', d.accounts ?? '—'],
      ['Query Aktif', d.queries_active ?? '—'],
      ['Worker Running', w.running ?? '—'],
      ['Post Berhasil · 24 Jam', d.posts_success_24h ?? '—'],
      ['Post Gagal · 24 Jam', d.posts_error_24h ?? '—'],
    ];
    const memory = host.memory_used_percent == null
      ? 'Tidak tersedia'
      : `${host.memory_used_percent}% terpakai · ${host.memory_available_mb} MB tersedia`;
    const memoryScope = host.memory_scope === 'container' ? 'Container'
      : host.memory_scope === 'host' ? 'Host' : 'Tidak tersedia';
    const load = Array.isArray(host.load_average) ? host.load_average.join(' / ') : 'Tidak tersedia';
    const workerRows = Array.isArray(w.items) ? w.items : [];
    const schedulerLabel = scheduler.status === 'running' ? 'Running'
      : scheduler.status === 'error' ? 'Error'
      : scheduler.status === 'stale' ? 'Heartbeat stale' : 'Menunggu heartbeat';
    box.innerHTML = `
      <div class="admin-stat-grid">
        ${cards.map(([label, value]) => `<div class="admin-stat"><p class="admin-stat-n">${esc(String(value))}</p><p class="admin-stat-l">${esc(label)}</p></div>`).join('')}
      </div>
      <div class="acc-row col">
        <div class="row-top"><p class="acc-name">Resource Runtime</p><span class="badge badge-adm">${esc(memoryScope)}</span></div>
        <p class="acc-meta">Memori: ${esc(memory)}</p>
        <p class="acc-meta">Load average 1 / 5 / 15 menit: ${esc(load)}</p>
        <p class="hint">Load average bukan persentase CPU. Metrik yang tidak tersedia tidak ditampilkan sebagai angka perkiraan.</p>
      </div>
      <div class="acc-row col">
        <div class="row-top"><p class="acc-name">Scheduler</p><span class="badge ${scheduler.status === 'running' ? 'badge-ok' : 'pill-warn'}">${esc(schedulerLabel)}</span></div>
        <p class="acc-meta">${scheduler.heartbeat_age_seconds == null ? 'Belum ada heartbeat' : 'Heartbeat ' + esc(String(scheduler.heartbeat_age_seconds)) + ' detik lalu'}</p>
        ${scheduler.last_error ? `<p class="hint" role="status">${esc(scheduler.last_error)}</p>` : ''}
      </div>
      <div class="acc-row col">
        <div class="row-top"><p class="acc-name">Status Worker</p><span class="badge ${(w.not_confirmed || 0) ? 'pill-warn' : 'badge-ok'}">${esc(String(w.running || 0))} / ${esc(String(w.active_queries || 0))} terkonfirmasi</span></div>
        <p class="acc-meta">${esc(String(w.not_confirmed || 0))} worker belum terkonfirmasi · ${esc(String(w.errors || 0))} worker error.</p>
      </div>
      <h3 class="sub-h">Detail query aktif</h3>
      ${workerRows.length ? workerRows.map(item => `
        <div class="acc-row col">
          <div class="row-top"><p class="acc-name">Query #${esc(String(item.query_id))} · ${esc(item.query_type || '—')}</p><span class="badge ${item.status === 'running' ? 'badge-ok' : 'pill-warn'}">${item.status === 'running' ? 'Running' : item.status === 'error' ? 'Error' : item.status === 'waiting' ? 'Menunggu heartbeat' : 'Heartbeat stale'}</span></div>
          <p class="acc-meta">${esc(item.channel_name || 'Channel tidak diketahui')} · ${item.heartbeat_age_seconds == null ? 'Belum ada heartbeat' : 'Heartbeat ' + esc(String(item.heartbeat_age_seconds)) + ' detik lalu'}</p>
          ${item.last_error ? `<p class="hint" role="status">${esc(item.last_error)}</p>` : ''}
        </div>`).join('') : '<p class="hint">Tidak ada query aktif saat ini.</p>'}
      <p class="hint">Sumber: database aktif, heartbeat worker, dan heartbeat scheduler proses aplikasi. Setelah restart, status menunggu heartbeat pertama sebelum dinyatakan berjalan.</p>`;
    if (updated) updated.textContent = r.generated_at ? 'Diperbarui ' + fullTime(r.generated_at) : 'Data terbaru diterima.';
  } catch (e) {
    box.innerHTML = errorBlock('Monitoring gagal dimuat', e.message);
    if (updated) updated.textContent = 'Data tidak tersedia.';
  } finally {
    _adminMonitorLoading = false;
  }
}

async function loadAdminSecurity() {
  const auditBox = $('security-audit-list');
  const loginBox = $('security-login-list');
  const staffBox = $('staff-management');
  if (!auditBox || !loginBox) return;
  auditBox.innerHTML = '<p class="hint">Memuat audit log...</p>';
  loginBox.innerHTML = '<p class="hint">Memuat riwayat login...</p>';
  if (staffBox) staffBox.hidden = state.me?.admin_role !== 'owner';
  try {
    const [all, logins] = await Promise.all([
      api('/admin/audit-logs?page=1&per_page=50'),
      api('/admin/audit-logs?page=1&per_page=50&action=admin_login')
    ]);
    const actions = {user_updated:'Pengaturan pengguna diperbarui', admin_login:'Admin masuk', user_suspended:'Pengguna disuspend', user_unsuspended:'Akses pengguna dipulihkan', premium_revoked:'Paket dicabut', staff_assigned:'Role staff ditambahkan', staff_removed:'Role staff dihapus', broadcast_created:'Broadcast dikirim', broadcast_cleared:'Broadcast dihapus'};
    const fields = {plan_name:'Paket',add_days:'Durasi',max_accounts:'Limit akun',max_queries:'Limit jadwal',allow_bypass:'Bypass',allow_dashboard:'Dashboard',allow_proxy:'Proxy',allow_rpc:'Custom RPC',allow_auto_reply:'Auto Reply',new_password:'Password'};
    const render = items => items.length ? items.map(item => {
      const details = item.details || {};
      const changed = Array.isArray(details.fields) ? details.fields.map(field => fields[field] || field).join(', ') : '';
      return `<div class="acc-row col admin-audit-record">
        <div class="row-top"><p class="acc-name">${esc(actions[item.action] || item.action)}</p><span class="acc-meta">${esc(fullTime(item.created_at))}</span></div>
        <p class="acc-meta">${esc(item.actor)} · ${esc(item.target_type)}${item.target_id == null ? '' : ' #' + esc(String(item.target_id))}</p>
        ${changed ? `<p class="hint">Diubah: ${esc(changed)}</p>` : ''}
        <details class="admin-audit-details"><summary>Detail aktivitas</summary><p class="acc-meta">IP: ${esc(item.ip_address || 'Tidak tercatat')}</p><pre>${esc(JSON.stringify(details, null, 2))}</pre></details>
      </div>`;
    }).join('') : '<div class="admin-empty-state"><p>Belum ada aktivitas tercatat.</p></div>';
    auditBox.innerHTML = render(all.items || []);
    loginBox.innerHTML = render(logins.items || []);
    if (state.me?.admin_role === 'owner') await loadAdminStaff();
  } catch (e) {
    auditBox.innerHTML = errorBlock('Security log gagal dimuat', e.message);
    loginBox.innerHTML = '<p class="hint">Data login tidak tersedia.</p>';
  }
}

async function loadAdminStaff() {
  const box = $('staff-list');
  if (!box || state.me?.admin_role !== 'owner') return;
  try {
    const result = await api('/admin/staff');
    const items = result.items || [];
    box.innerHTML = items.length ? items.map(item => `
      <div class="acc-row row-top">
        <div><p class="acc-name" data-user-content>${esc(item.username)} <span class="muted">#${esc(String(item.user_id))}</span></p><p class="acc-meta">${esc(item.role)} · ${esc(fmtDate(item.created_at))}</p></div>
        <button type="button" class="btn btn-sm btn-danger" onclick="removeAdminStaff(${Number(item.user_id)})">Hapus role</button>
      </div>`).join('') : '<p class="hint">Belum ada staff tambahan.</p>';
  } catch (e) {
    box.innerHTML = errorBlock('Data staff gagal dimuat', e.message);
  }
}

async function assignAdminStaff() {
  const userId = Number($('staff-user-id')?.value);
  const role = $('staff-role')?.value;
  if (!Number.isInteger(userId) || userId <= 0) {
    toast('Masukkan User ID yang valid.', true);
    return;
  }
  try {
    await api('/admin/staff', { method: 'POST', body: JSON.stringify({ user_id: userId, role }) });
    toast('Role staff disimpan.');
    $('staff-user-id').value = '';
    await loadAdminStaff();
  } catch (e) {
    toast(e.message, true);
  }
}

async function removeAdminStaff(userId) {
  if (!confirm(`Hapus akses staff dari user #${userId}?`)) return;
  try {
    await api(`/admin/staff/${userId}`, { method: 'DELETE' });
    toast('Akses staff dihapus.');
    await loadAdminStaff();
  } catch (e) {
    toast(e.message, true);
  }
}


async function loadAdminAnalytics() {
  const box = $('admin-analytics-box');
  if (!box || _adminAnalyticsLoading) return;
  _adminAnalyticsLoading = true;
  if (!box.dataset.loaded) box.innerHTML = '<p class="hint">Memuat analytics...</p>';
  try {
    const r = await api('/admin/analytics/overview', { timeoutMs: 20000 });
    const c = r.customers || {}, l = r.licenses || {}, o = r.operations || {};
    const cards = [
      ['Pelanggan aktif', c.active ?? '—'],
      ['Lisensi expired', c.expired ?? '—'],
      ['Pelanggan suspend', c.suspended ?? '—'],
      ['Belum ada paket', c.without_license ?? '—'],
      ['Lisensi segera habis · 7 hari', c.expiring_7d ?? '—'],
      ['Post sukses · 7 hari', o.posts_success_7d ?? '—'],
      ['Post error · 7 hari', o.posts_error_7d ?? '—'],
      ['Success rate · 7 hari', o.success_rate_7d == null ? 'Belum ada data' : `${o.success_rate_7d}%`],
    ];
    const days = Array.isArray(o.daily_activity_30d) ? o.daily_activity_30d : [];
    const max = Math.max(1, ...days.map(day => Number(day.success || 0) + Number(day.error || 0)));
    const activity = days.map(day => {
      const success = Math.max(0, Number(day.success || 0));
      const error = Math.max(0, Number(day.error || 0));
      const successWidth = Math.min(100, success / max * 100);
      const errorWidth = Math.min(100 - successWidth, error / max * 100);
      return `<div class="analytics-day">
        <span class="analytics-date">${esc(day.date)}</span>
        <div class="analytics-bar" aria-label="${success} sukses, ${error} error">
          <span class="analytics-success" style="width:${successWidth}%"></span>
          <span class="analytics-error" style="width:${errorWidth}%"></span>
        </div>
        <span class="analytics-count">${success} / ${error}</span>
      </div>`;
    }).join('');
    const revenue = r.revenue?.amount == null ? 'Belum tersedia' : String(r.revenue.amount);
    const retention = r.retention?.rate == null ? 'Belum tersedia' : `${r.retention.rate}%`;
    box.innerHTML = `
      <div class="admin-stat-grid">
        ${cards.map(([label, value]) => `<div class="admin-stat"><p class="admin-stat-n">${esc(String(value))}</p><p class="admin-stat-l">${esc(label)}</p></div>`).join('')}
      </div>
      ${r.revenue?.amount == null ? '' : `<div class="acc-row col"><div class="row-top"><p class="acc-name">Pendapatan terverifikasi</p><span class="badge badge-adm">${esc(revenue)}</span></div><p class="hint">${esc(r.revenue?.reason || '')}</p></div>`}
      ${r.retention?.rate == null ? '' : `<div class="acc-row col"><div class="row-top"><p class="acc-name">Retensi pelanggan</p><span class="badge badge-adm">${esc(retention)}</span></div><p class="hint">${esc(r.retention?.reason || '')}</p></div>`}
      <div class="acc-row col">
        <div class="row-top"><p class="acc-name">Aktivitas posting · 30 hari</p><span class="badge badge-adm">Retensi log ${esc(String(o.log_retention_days ?? '—'))} hari</span></div>
        <p class="hint">Setiap bar menunjukkan sukses / error. Angka hanya menghitung log yang masih tersimpan.</p>
        <div class="analytics-list">${activity || '<p class="hint">Belum ada aktivitas dalam periode ini.</p>'}</div>
      </div>`;
    box.dataset.loaded = 'true';
  } catch (e) {
    if (!box.dataset.loaded) box.innerHTML = errorBlock('Analytics gagal dimuat', e.message);
    else toast('Pembaruan analytics gagal: ' + e.message, true);
  } finally {
    _adminAnalyticsLoading = false;
  }
}

async function loadAdminStats() {
  const box = $('admin-stats-box');
  try {
    const users = await api('/admin/users');
    const members = users.filter(u => !u.is_admin);
    const active = members.filter(u => u.has_license && !u.expired && !u.is_suspended);
    const expired = members.filter(u => u.has_license && u.expired && !u.is_suspended);
    const suspended = members.filter(u => u.is_suspended);
    const noLicense = members.filter(u => !u.has_license);
    box.innerHTML = `
      <div class="admin-stat-grid">
        <div class="admin-stat"><p class="admin-stat-n">${active.length}</p><p class="admin-stat-l">User Aktif</p></div>
        <div class="admin-stat"><p class="admin-stat-n">${expired.length}</p><p class="admin-stat-l">User Expired</p></div>
        <div class="admin-stat"><p class="admin-stat-n">${suspended.length}</p><p class="admin-stat-l">User Suspend</p></div>
        <div class="admin-stat"><p class="admin-stat-n">${noLicense.length}</p><p class="admin-stat-l">Tanpa Lisensi</p></div>
      </div>
      <h3 class="sub-h" style="margin-top:16px">User aktif (masa aktif tersisa)</h3>
      ${active.length
        ? active
            .sort((a, b) => (a.seconds_left || 0) - (b.seconds_left || 0))
            .map(u => `
              <div class="acc-row col">
                <div class="row-top">
                  <p class="acc-name" data-user-content>${esc(u.discord_name || u.username)}</p>
                  <span class="badge badge-ok">Aktif</span>
                </div>
                <p class="acc-meta">Sisa ${esc(fmtLeft(u.seconds_left))} · akun ${u.accounts}/${lim(u.max_accounts)} · query ${u.queries}/${lim(u.max_queries)}</p>
                <div class="row-actions">
                  <button type="button" class="btn btn-sm btn-danger" data-act="admin-stop-user" data-id="${u.id}" data-name="${esc(u.username)}">Stop Query</button>
                </div>
              </div>`).join('')
        : '<p class="hint">Belum ada user aktif.</p>'}`;
  } catch (e) { box.innerHTML = `<p class="hint">${esc(e.message)}</p>`; }
}

async function adminStopUserQueries(id, name) {
  if (!(await ask('Stop query?', `Semua query aktif milik "${name}" akan dihentikan.`, 'Stop'))) return;
  try {
    const r = await api(`/admin/users/${id}/stop-queries`, { method: 'POST' });
    toast(`${r.stopped} query milik ${name} dihentikan.`);
    loadAdminStats();
  } catch (e) { toast(e.message, true); }
}

async function adminStopAll() {
  if (!(await ask('Stop semua query global?', 'Semua query dari semua user akan dihentikan paksa.', 'Stop Semua'))) return;
  try {
    await api('/admin/stop_all', { method: 'POST' });
    toast('Semua query dihentikan.');
  } catch (e) { toast(e.message, true); }
}

async function exportUsersCSV() {
  try {
    const users = await api('/admin/users');
    const rows = [['username','status','sisa_hari','max_accounts','max_queries','expires_at']];
    users.forEach(u => rows.push([
      u.username,
      u.is_admin ? 'admin' : u.is_suspended ? 'suspended' : !u.has_license ? 'no_license' : u.expired ? 'expired' : 'aktif',
      u.seconds_left != null ? Math.floor(u.seconds_left / 86400) : '∞',
      u.max_accounts || '∞',
      u.max_queries || '∞',
      u.expires_at || '-',
    ]));
    const csv = rows.map(r => r.map(v => `"${String(v).replace(/"/g,'""')}"`).join(',')).join('\n');
    const url = URL.createObjectURL(new Blob([csv], { type: 'text/csv' }));
    const a = document.createElement('a');
    a.href = url;
    a.download = `lepost-users-${new Date().toISOString().slice(0,10)}.csv`;
    document.body.append(a); a.click(); a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 5000);
    toast('CSV diunduh.');
  } catch (e) { toast(e.message, true); }
}

async function submitBroadcast(e) {
  e.preventDefault();
  const msg = $('bc-msg').value.trim(), type = $('bc-type').value;
  if (!msg) return toast('Pesan wajib diisi.', true);
  const btn = e.submitter || e.target.querySelector('[type=submit]');
  setBusy(btn, true);
  try {
    await api('/admin/broadcast', { method: 'POST', body: JSON.stringify({ message: msg, type }) });
    toast('Broadcast dikirim.');
    $('bc-msg').value = '';
    loadBroadcastCurrent();
  } catch (e) { toast(e.message, true); }
  finally { setBusy(btn, false); }
}

async function loadBroadcastCurrent() {
  const box = $('bc-current');
  try {
    const r = await api('/admin/broadcast');
    await loadBroadcastHistory();
    if (!r || !r.message) {
      box.innerHTML = '<p class="hint">Tidak ada broadcast aktif.</p>';
      return;
    }
    box.innerHTML = `<div class="notice notice-${esc(r.type||'info')}"><div><p class="notice-title">Broadcast aktif</p><p class="notice-msg" data-user-content>${esc(r.message)}</p></div></div>`;
  } catch { box.innerHTML = '<p class="hint">Gagal memuat broadcast.</p>'; }
}

async function loadBroadcastHistory() {
  const box = $('bc-history');
  if (!box) return;
  try {
    const rows = await api('/admin/broadcast/history');
    box.innerHTML = rows.length ? rows.map(r => `
      <div class="acc-row col">
        <div class="row-top">
          <span class="badge ${r.type === 'danger' ? 'badge-bad' : r.type === 'warn' ? 'pill-warn' : 'badge-adm'}">${esc(r.type || 'info')}</span>
          ${r.active ? '<span class="badge badge-ok">Aktif</span>' : '<span class="hint">Arsip</span>'}
          <span class="hint">${esc(fmtDate(r.created_at))}</span>
        </div>
        <p class="acc-meta" style="white-space:pre-wrap">${esc(r.message)}</p>
      </div>`).join('') : '<p class="hint">Belum ada riwayat broadcast.</p>';
  } catch (e) { box.innerHTML = `<p class="hint">${esc(e.message)}</p>`; }
}

async function clearBroadcast() {
  if (!(await ask('Hapus broadcast aktif?', 'Notifikasi yang sedang tampil akan dihapus dari dashboard user.', 'Hapus'))) return;
  try {
    await api('/admin/broadcast', { method: 'DELETE' });
    toast('Broadcast dihapus.');
    loadBroadcastCurrent();
  } catch (e) { toast(e.message, true); }
}

function toggleSelectAllUsers(checked) {
  document.querySelectorAll('[data-user-select]').forEach(input => { input.checked = !!checked; });
}

async function applyBulkUserAction() {
  const ids = Array.from(document.querySelectorAll('[data-user-select]:checked'))
    .map(input => Number(input.value)).filter(Number.isInteger);
  const action = $('user-bulk-action')?.value;
  if (!ids.length || !action) {
    toast('Pilih user dan aksi terlebih dahulu.', true);
    return;
  }
  const labels = { suspend: 'suspend', activate: 'mengaktifkan', stop_queries: 'menghentikan semua query milik' };
  if (!confirm(`Konfirmasi ${labels[action] || action} ${ids.length} user terpilih?`)) return;
  try {
    const result = await api('/admin/users/bulk-action', {
      method: 'POST',
      body: JSON.stringify({ ids, action })
    });
    toast(`${result.changed} user diproses.`);
    if ($('user-select-page')) $('user-select-page').checked = false;
    await loadAdminUsers();
  } catch (e) {
    toast(e.message, true);
  }
}

let adminUserRequest = 0;
async function loadAdminUsers(resetPage = false) {
  const requestId = ++adminUserRequest;
  const userList = $('user-list');
  if (userList) { userList.inert = true; userList.setAttribute('aria-busy', 'true'); }
  if (resetPage) _adminUserPage = 1;
  if ($('user-select-page')) $('user-select-page').checked = false;
  const params = new URLSearchParams({
    page: String(_adminUserPage),
    per_page: '20',
    search: $('user-search')?.value.trim() || '',
    sort: $('user-sort')?.value || 'id_desc'
  });
  const status = $('user-status-filter')?.value || '';
  if (status) params.set('status_filter', status);
  try {
    const result = await api('/admin/users/paginated?' + params.toString());
    if (requestId !== adminUserRequest) return;
    _adminUserPages = Number(result.pages || 0);
    if (_adminUserPages > 0 && _adminUserPage > _adminUserPages) {
      _adminUserPage = _adminUserPages;
      return loadAdminUsers();
    }
    const list = result.items || [];
    $('user-list').innerHTML = list.map(u => `
      <div class="acc-row col admin-user-card" data-uid="${u.id}" data-has-license="${u.has_license ? 'true' : 'false'}" data-user-status="${u.is_admin ? 'admin' : u.is_suspended ? 'suspended' : !u.has_license ? 'no-license' : u.expired ? 'expired' : 'active'}">
        <div class="row-top">
          <div class="admin-user-identity"><p class="acc-name">${u.is_admin ? '' : `<input type="checkbox" data-user-select value="${u.id}" aria-label="Pilih ${esc(u.discord_name || u.username)}"> `}${esc(u.discord_name || u.username)}</p><p class="acc-meta">User #${u.id}${u.discord_id ? ` · <span class="admin-discord-id">${esc(u.discord_id)}</span>` : ' · Discord belum tertaut'}</p></div>
          <span class="badge ${u.is_admin ? 'badge-adm' : u.is_suspended ? 'badge-bad' : !u.has_license ? 'badge-bad' : u.expired ? 'badge-bad' : 'badge-ok'}">${u.is_admin ? 'Admin' : u.is_suspended ? 'Suspended' : !u.has_license ? 'Belum ada paket' : u.expired ? 'Habis' : 'Aktif'}</span>
        </div>
        <div class="admin-user-usage"><span>${u.is_admin ? 'Admin · tanpa batas' : u.has_license ? `${esc(u.plan_name ? u.plan_name[0].toUpperCase() + u.plan_name.slice(1) : 'Paket khusus')} · ${u.expired ? 'Masa aktif habis' : esc(fmtLeft(u.seconds_left))}` : 'Belum ada paket aktif'}</span><span>Akun ${u.accounts}${u.is_admin ? "/∞" : u.has_license ? "/" + lim(u.max_accounts) : ""} · Jadwal ${u.queries}${u.is_admin ? "/∞" : u.has_license ? "/" + lim(u.max_queries) : ""}</span></div>
        ${u.has_license ? `<p class="acc-meta">Berakhir ${esc(fmtDate(u.expires_at))}</p>` : ''}
        ${u.is_admin ? '' : `
        <div class="row-actions" style="margin-top:6px">
          <button type="button" class="btn btn-sm btn-ghost" data-act="toggle-user-edit" data-id="${u.id}">Kelola paket</button>
          <details class="admin-user-more"><summary class="btn btn-sm btn-ghost">Lainnya</summary><div class="admin-user-secondary">
          <button type="button" class="btn btn-sm btn-ghost" data-act="view-user-logs" data-id="${u.id}" data-name="${esc(u.username)}">Log</button>
          <button type="button" class="btn btn-sm btn-ghost" data-act="view-user-notes" data-id="${u.id}" data-name="${esc(u.username)}">Catatan</button>
          ${u.discord_id ? `<button type="button" class="btn btn-sm btn-ghost" data-act="copy-discord-id" data-discord-id="${esc(u.discord_id)}">Salin Discord ID</button>` : ''}
          <div class="admin-user-danger">
          ${u.has_license && !u.expired ? `<button type="button" class="btn btn-sm btn-danger" data-act="revoke-premium" data-id="${u.id}" data-name="${esc(u.username)}">Cabut Premium</button>` : ''}
          <button type="button" class="btn btn-sm ${u.is_suspended ? 'btn-primary' : 'btn-warning'}" data-act="suspend-user" data-id="${u.id}">${u.is_suspended ? 'Aktifkan' : 'Suspend'}</button>
          <button type="button" class="btn btn-sm btn-danger" data-act="del-user" data-id="${u.id}" data-name="${esc(u.username)}">Hapus</button>
          </div></div></details>
        </div>
        <div class="user-edit-form" id="user-edit-${u.id}" hidden style="margin-top:8px">
        <h3 class="sub-h">Atur paket</h3>
        <p class="hint">Cocokkan ID dengan ticket pembeli, lalu pilih paket.</p>
        <div class="admin-package-fields"><label class="label">Paket<select class="input" data-user-preset><option value="">Pengaturan khusus</option><option value="starter">Starter · 7 hari</option><option value="pro">Pro · 30 hari</option><option value="business">Business · 30 hari</option></select></label>
        <label class="label">Tambah masa aktif (hari)<input class="input" data-f="days" type="number" inputmode="numeric" placeholder="Contoh: 30" aria-label="Tambah hari"></label></div>
        <p class="hint admin-plan-summary" data-plan-summary>Durasi, kuota, dan fitur terisi saat paket dipilih.</p>
        <p class="hint">Durasi ditambahkan ke sisa masa aktif; jika habis, dihitung dari sekarang.</p>
        <details class="admin-advanced"><summary>Pengaturan lanjutan</summary>
        <div class="two-col">
          <label class="label">Limit akun<input class="input" data-f="acc" type="number" min="0" inputmode="numeric" placeholder="${lim(u.max_accounts)}" aria-label="Limit akun"></label>
          <label class="label">Limit jadwal<input class="input" data-f="ch" type="number" min="0" inputmode="numeric" placeholder="${lim(u.max_queries)}" aria-label="Limit query"></label>
        </div>
        <div class="two-col" style="margin-top:4px">
          <label class="label"><input type="checkbox" data-f="bypass" ${u.allow_bypass ? 'checked' : ''}> Bypass</label>
          <label class="label"><input type="checkbox" data-f="proxy" ${u.allow_proxy ? 'checked' : ''}> Proxy per akun</label>
          <label class="label"><input type="checkbox" data-f="rpc" ${u.allow_rpc ? 'checked' : ''}> Custom RPC</label>
          <label class="label"><input type="checkbox" data-f="auto_reply" ${u.allow_auto_reply ? 'checked' : ''}> Auto Reply</label>
        </div>
        <p class="hint">Limit 0 berarti tanpa batas. Mengubah kuota atau fitur preset menjadikannya paket khusus.</p></details>
        <div class="row-actions" style="margin-top:12px">
            <button type="button" class="btn btn-sm btn-primary" data-act="save-user" data-id="${u.id}">Simpan paket</button>
            <button type="button" class="btn btn-sm btn-ghost" data-act="toggle-user-edit" data-id="${u.id}">Batal</button>
          </div>
        </div>`}
      </div>`).join('') || '<p class="hint">Tidak ada user untuk filter ini.</p>';
    updateAdminPager('user', _adminUserPage, _adminUserPages, result.total || 0);
    $('user-results-info').textContent = `${result.total || 0} pengguna${$('user-search').value.trim() || status ? ' cocok dengan pencarian/filter' : ''}`;
    $('user-reset-filters').hidden = !$('user-search').value.trim() && !status && $('user-sort').value === 'id_desc';
  } catch (e) {
    if (requestId === adminUserRequest) $('user-list').innerHTML = errorBlock('Pengguna gagal dimuat', e.message) + '<button type="button" class="btn btn-sm" onclick="loadAdminUsers()">Coba lagi</button>';
  } finally {
    if (requestId === adminUserRequest && userList) { userList.inert = false; userList.setAttribute('aria-busy', 'false'); }
  }
}

document.addEventListener('change', event => {
  const select = event.target.closest('[data-user-preset]');
  if (!select) return;
  const row = select.closest('[data-uid]');
  if (!select.value) { row.querySelector('[data-plan-summary]').textContent = 'Pengaturan khusus · sesuaikan durasi, kuota, dan fitur di bawah.'; return; }
  const plans = {
    starter: {days:7, acc:5, ch:15, bypass:false, proxy:false, rpc:false, auto_reply:false},
    pro: {days:30, acc:15, ch:50, bypass:true, proxy:true, rpc:true, auto_reply:false},
    business: {days:30, acc:25, ch:125, bypass:true, proxy:true, rpc:true, auto_reply:true}
  };
  const plan = plans[select.value];
  for (const name of ['days','acc','ch']) row.querySelector(`[data-f="${name}"]`).value = plan[name];
  for (const name of ['bypass','proxy','rpc','auto_reply']) row.querySelector(`[data-f="${name}"]`).checked = plan[name];
  row.querySelector('[data-plan-summary]').textContent = `${plan.acc} akun · ${plan.ch} jadwal · ${plan.days} hari. Kuota dan fitur otomatis sesuai paket.`;
});

function changeAdminUserPage(delta) {
  const next = _adminUserPage + delta;
  if (next < 1 || next > _adminUserPages) return;
  _adminUserPage = next;
  loadAdminUsers();
}

function updateAdminPager(prefix, page, pages, total) {
  const info = $(prefix + '-page-info');
  const prev = $(prefix + '-page-prev');
  const next = $(prefix + '-page-next');
  if (info) info.textContent = total ? `Halaman ${page}/${Math.max(1, pages)} · ${total} data` : 'Belum ada data';
  if (prev) prev.disabled = !total || page <= 1;
  if (next) next.disabled = !total || page >= pages;
}


async function saveUser(id, el) {
  if (typeof state.me?.allow_proxy !== 'boolean') return toast('Server perlu diperbarui sebelum mengatur izin fitur.', true);
  const row = el.closest('[data-uid]');
  const v = f => row.querySelector(`[data-f="${f}"]`).value.trim();
  const body = {};
  if (v('days') !== '') body.add_days = Number(v('days'));
  if (row.querySelector('[data-user-preset]')?.value) { body.allow_dashboard = true; body.plan_name = row.querySelector('[data-user-preset]').value; }
  if (v('acc')  !== '') body.max_accounts = Number(v('acc'));
  if (v('ch')   !== '') body.max_queries  = Number(v('ch'));
  const chkBypass = row.querySelector('[data-f="bypass"]');

  // No-license users must not gain a perpetual license from default unchecked flags.
  // Include feature flags only for an existing license or when days are being added now.
  const licenseWillExist = row.dataset.hasLicense === 'true' || body.add_days !== undefined;
  if (licenseWillExist && chkBypass) body.allow_bypass = chkBypass.checked;
  if (licenseWillExist) {
    for (const feature of ['proxy', 'rpc', 'auto_reply']) {
      body['allow_' + feature] = row.querySelector(`[data-f="${feature}"]`).checked;
    }
  }
  if (!Object.keys(body).length) return toast('Isi minimal satu kolom dulu.', true);
  if ([body.max_accounts, body.max_queries].some(value => value !== undefined && (!Number.isInteger(value) || value < 0))) return toast('Limit harus berupa bilangan bulat minimal 0.', true);
  if (body.add_days !== undefined && !Number.isInteger(body.add_days)) return toast('Durasi harus berupa bilangan bulat.', true);
  if (!(await ask('Simpan pengaturan paket?', `User #${id} · Discord ID ${row.querySelector('.admin-discord-id')?.textContent || 'belum tertaut'}. ${body.plan_name ? 'Paket ' + body.plan_name : 'Pengaturan khusus'}${body.add_days !== undefined ? ' · perubahan durasi ' + body.add_days + ' hari' : ''}.`, 'Simpan paket'))) return;
  setBusy(el, true);
  try {
    await api(`/admin/users/${id}`, { method: 'PATCH', body: JSON.stringify(body) });
    toast('Paket dan pengaturan pengguna diperbarui.');
    loadAdminUsers();
  } catch (e) { toast(e.message, true); }
  finally { setBusy(el, false); }
}

async function suspendUser(id, el) {
  const isSuspended = el.textContent.trim() === 'Suspend';
  const label = isSuspended ? 'Suspend' : 'Aktifkan';
  if (!(await ask(label + ' user?', isSuspended ? 'User tidak bisa login dan semua query-nya akan berhenti.' : 'User bisa login kembali.', label))) return;
  setBusy(el, true);
  try {
    await api('/admin/users/' + id + '/suspend', { method: 'POST' });
    toast('User ' + (isSuspended ? 'disuspend.' : 'diaktifkan.'));
    loadAdminUsers();
  } catch (e) { toast(e.message, true); }
  finally { setBusy(el, false); }
}

async function stopUserQueries(id) {
  if (!(await ask('Stop semua query?', 'Semua query aktif milik user ini akan dihentikan.', 'Stop'))) return;
  try {
    const r = await api('/admin/users/' + id + '/stop-queries', { method: 'POST' });
    toast('Query dihentikan: ' + r.stopped + ' query distop.');
    loadAdminUsers();
  } catch (e) { toast(e.message, true); }
}

function toggleUserEdit(id) {
  const form = document.getElementById('user-edit-' + id);
  if (!form) return;
  const opening = form.hidden;
  document.querySelectorAll('.user-edit-form').forEach(other => { other.hidden = true; });
  document.querySelectorAll('[data-act="toggle-user-edit"]').forEach(button => {
    if (!button.closest('.user-edit-form')) { button.textContent = 'Kelola paket'; button.setAttribute('aria-expanded', 'false'); }
  });
  form.hidden = !opening;
  const btn = document.querySelector('[data-act="toggle-user-edit"][data-id="' + id + '"]');
  if (btn) { btn.textContent = opening ? 'Tutup pengaturan' : 'Kelola paket'; btn.setAttribute('aria-expanded', String(opening)); }
  if (opening) {
    const reduced = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    if (!reduced && form.animate) form.animate([{opacity:.85,transform:'translateY(-5px)'},{opacity:1,transform:'none'}],{duration:180,easing:'ease-out'});
    form.querySelector('[data-user-preset]')?.focus({preventScroll:true});
    form.scrollIntoView({block:'nearest',behavior:reduced?'instant':'smooth'});
  }
}

async function viewUserNotes(id, name) {
  const overlayId = 'dlg-user-notes';
  let overlay = document.getElementById(overlayId);
  if (!overlay) {
    overlay = document.createElement('div');
    overlay.id = overlayId;
    overlay.className = 'overlay';
    overlay.setAttribute('role', 'dialog');
    overlay.setAttribute('aria-modal', 'true');
    overlay.innerHTML = `<div class="dialog" style="max-width:650px;width:95%">
      <h2 class="dlg-title" id="user-notes-title"></h2>
      <div id="user-notes-body" style="max-height:45vh;overflow-y:auto;margin:12px 0"></div>
      <form id="form-user-note" class="acc-form">
        <div class="field"><label class="label" for="user-note-input">Catatan internal</label><textarea id="user-note-input" class="textarea" rows="3" maxlength="2000" required placeholder="Catatan hanya terlihat oleh admin..."></textarea></div>
        <button type="submit" class="btn btn-primary">Simpan catatan</button>
      </form>
      <div class="dlg-actions"><button type="button" class="btn btn-ghost" id="user-notes-close">Tutup</button></div>
    </div>`;
    document.body.appendChild(overlay);
    overlay.querySelector('#user-notes-close').addEventListener('click', () => closeDialog(overlayId));
    overlay.addEventListener('click', event => { if (event.target === overlay) closeDialog(overlayId); });
  }
  overlay.querySelector('#user-notes-title').textContent = `Catatan internal: ${name}`;
  const form = overlay.querySelector('#form-user-note');
  form.onsubmit = event => addUserNote(event, id, name);
  await loadUserNotes(id);
  openDialog(overlayId);
}

async function loadUserNotes(id) {
  const box = $('user-notes-body');
  if (!box) return;
  box.innerHTML = '<p class="hint">Memuat catatan...</p>';
  try {
    const result = await api(`/admin/users/${id}/notes`);
    const items = result.items || [];
    box.innerHTML = items.length ? items.map(item => `
      <div class="acc-row col">
        <div class="row-top"><p class="acc-name" data-user-content>${esc(item.author)}</p><span class="badge badge-adm">${esc(fullTime(item.created_at))}</span></div>
        <p data-user-content class="acc-meta" style="white-space:pre-wrap">${esc(item.note)}</p>
      </div>`).join('') : '<p class="hint">Belum ada catatan internal.</p>';
  } catch (e) {
    box.innerHTML = errorBlock('Catatan gagal dimuat', e.message);
  }
}

async function addUserNote(event, id, name) {
  event.preventDefault();
  const note = $('user-note-input')?.value.trim();
  if (!note) return;
  try {
    await api(`/admin/users/${id}/notes`, {
      method: 'POST',
      body: JSON.stringify({ note })
    });
    $('user-note-input').value = '';
    toast('Catatan internal disimpan.');
    await loadUserNotes(id);
  } catch (e) {
    toast(e.message, true);
  }
}

async function viewUserLogs(id, name) {
  try {
    const logs = await api(`/admin/users/${id}/logs?limit=100`);
    // Buat overlay log khusus
    let overlay = document.getElementById('dlg-user-logs');
    if (!overlay) {
      overlay = document.createElement('div');
      overlay.id = 'dlg-user-logs';
      overlay.className = 'overlay';
      overlay.setAttribute('role', 'dialog');
      overlay.setAttribute('aria-modal', 'true');
      overlay.innerHTML = `<div class="dialog" style="max-width:600px;width:95%">
        <h2 class="dlg-title" id="user-logs-title"></h2>
        <div id="user-logs-body" style="max-height:55vh;overflow-y:auto;margin:12px 0;font-size:12px"></div>
        <div class="dlg-actions"><button type="button" class="btn btn-ghost" id="user-logs-close">Tutup</button></div>
      </div>`;
      document.body.appendChild(overlay);
      overlay.querySelector('#user-logs-close').addEventListener('click', () => closeDialog('dlg-user-logs'));
    }
    overlay.querySelector('#user-logs-title').textContent = `Log: ${name}`;
    const body = overlay.querySelector('#user-logs-body');
    body.innerHTML = logs.length === 0
      ? '<p style="color:var(--muted);padding:8px 0">Belum ada log.</p>'
      : `<ul class="loglist">${logs.map(l => {
          const err = l.level === 'ERROR', ok = l.level === 'SUCCESS';
          const cls = err ? 'lvl-err' : ok ? 'lvl-ok' : 'lvl-info';
          const label = err ? 'Error' : ok ? 'Sukses' : 'Info';
          const ts = l.created_at ? new Date(l.created_at).toLocaleString((window.lepostLocale?.() || 'id-ID')) : '';
          return `<li>
            <time class="log-time">${ts}</time>
            <span class="lvl ${cls}">${label}</span>
            <p class="log-msg${err ? ' is-err' : ''}">${esc(l.message)}</p>
          </li>`;
        }).join('')}</ul>`;
    openDialog('dlg-user-logs', document.activeElement);
  } catch(e) { toast(e.message, true); }
}

async function delUser(id, name) {
  if (!(await ask('Hapus user?', `User "${name}" beserta akun & query-nya akan dihapus permanen.`, 'Hapus'))) return;
  try { await api(`/admin/users/${id}`, { method: 'DELETE' }); toast('User dihapus.'); loadAdminUsers(); }
  catch (e) { toast(e.message, true); }
}

async function revokePremium(id, name) {
  if (!(await ask('Cabut Premium?', `Akses Premium ${name} akan berakhir. Riwayat perubahan tetap tersimpan.`, 'Cabut Premium'))) return;
  try { await api(`/admin/users/${id}/premium`, { method: 'DELETE' }); toast('Premium dicabut.'); loadAdminUsers(); }
  catch (e) { toast(e.message, true); }
}

let landingCountdownStarted = false;
function initLandingCountdown(landing) {
  if (landingCountdownStarted) return;
  landingCountdownStarted = true;

  const panel = landing.querySelector('.schedule-preview');
  const timers = [...panel.querySelectorAll('[data-demo-seconds]')].map(element => {
    const slots = [...element.textContent.trim()].map(character => {
      const slot = document.createElement('span');
      slot.className = character === ':' ? 'timer-separator' : 'timer-digit';
      slot.textContent = character;
      return slot;
    });
    element.replaceChildren(...slots);
    element.setAttribute('aria-hidden', 'true');
    return {slots, duration: Number(element.dataset.demoSeconds)};
  });
  let started;
  let timerId;

  function tick() {
    const elapsed = Math.floor((performance.now() - started) / 1000);
    for (const {slots, duration} of timers) {
      const seconds = duration - (elapsed % duration);
      const value = pad(Math.floor(seconds / 60)) + ':' + pad(seconds % 60);
      slots.forEach((slot, index) => {
        if (slot.textContent !== value[index]) slot.textContent = value[index];
      });
    }
  }

  function startTimers() {
    started ??= performance.now();
    tick();
    timerId ??= setInterval(tick, 200);
  }

  if (window.IntersectionObserver) {
    new IntersectionObserver(([entry]) => {
      if (entry.isIntersecting) startTimers();
      else {
        clearInterval(timerId);
        timerId = undefined;
      }
    }).observe(panel);
  } else {
    startTimers();
  }
}

/* ───────── dialog ───────── */
function clearDialogErrors(root) {
  root?.querySelectorAll('.dialog-feedback, .err-box, .alert-error, [id$="-err"], #acc-token-status').forEach(message => {
    message.textContent = '';
    message.hidden = true;
  });
}

document.addEventListener('reset', event => {
  if (['form-acc-dlg', 'form-edit-token', 'form-post'].includes(event.target.id)) {
    clearDialogErrors(event.target.closest('.overlay, .dialog-overlay'));
  }
}, true);

function openDialog(id, opener) {
  // Kalau suspended, hanya boleh buka dialog lisensi & admin
  if (state.me && state.me.is_suspended && id !== 'dlg-lic' && id !== 'dlg-admin' && id !== 'dlg-confirm') {
    toast('Akun kamu disuspend. Hubungi owner.', true);
    return;
  }
  const protectedDialog = {'dlg-add-acc': 'accounts', 'dlg-post': 'posts', 'dlg-bypass': 'bypass'}[id];
  if (protectedDialog && tabLocked(protectedDialog)) {
    openLicense(opener);
    return;
  }
  const d = $(id); if (!d) return;
  clearDialogErrors(d);
  state.openers[id] = opener || document.activeElement;
  d.hidden = false;
  if (id === 'dlg-post') {
    $('post-account-picker').open = false;
    $('post-account-search').value = '';
    refreshPostAccountPicker();
  }
  document.body.classList.add('lock');
  (d.querySelector('[data-autofocus]') || d.querySelector(FOCUSABLE))?.focus({preventScroll: true});
}
function closeDialog(id) {
  const d = $(id); if (!d) return;
  clearDialogErrors(d);
  if (d.hidden) return;
  if (id === 'dlg-add-acc') cancelTokenCheck();
  d.hidden = true;
  if (!topOverlay()) document.body.classList.remove('lock');
  if (id === 'dlg-post') resetPostForm();
  if (id === 'dlg-bypass') resetBypassForm();
  const back = state.openers[id];
  try { if (back && back.isConnected) back.focus({preventScroll: true}); } catch { /* ignore */ }
}
function topOverlay() {
  const open = document.querySelectorAll('.overlay:not([hidden]), .dialog-overlay:not([hidden])');
  return open[open.length - 1] || null;
}
function trapFocus(e, root) {
  const f = [...root.querySelectorAll(FOCUSABLE)].filter(el => el.getClientRects().length);
  if (!f.length) return;
  const first = f[0], last = f[f.length - 1];
  if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
  else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
}
document.addEventListener('keydown', e => {
  const top = topOverlay(); if (!top) return;
  if (e.key === 'Escape') { e.preventDefault(); top._cancel ? top._cancel() : closeDialog(top.id); }
  if (e.key === 'Tab') trapFocus(e, top);
});
let backdropPress = null;
document.addEventListener('pointerdown', event => {
  backdropPress = null;
  const overlay = event.target;
  // Touch users close dialogs explicitly, so swipes and keyboard dismissal stay safe.
  if (event.pointerType === 'touch' || matchMedia('(pointer: coarse)').matches || event.button !== 0) return;
  if (!(overlay instanceof Element) || !overlay.matches('.overlay, .dialog-overlay') || topOverlay() !== overlay) return;
  backdropPress = {overlay, pointerId: event.pointerId, x: event.clientX, y: event.clientY};
});
document.addEventListener('pointermove', event => {
  if (backdropPress && backdropPress.pointerId === event.pointerId &&
      Math.hypot(event.clientX - backdropPress.x, event.clientY - backdropPress.y) > 8) {
    backdropPress = null;
  }
});
document.addEventListener('pointercancel', () => { backdropPress = null; });
document.addEventListener('pointerup', event => {
  const press = backdropPress;
  backdropPress = null;
  if (!press || press.pointerId !== event.pointerId || event.target !== press.overlay ||
      topOverlay() !== press.overlay ||
      Math.hypot(event.clientX - press.x, event.clientY - press.y) > 8) return;
  press.overlay._cancel ? press.overlay._cancel() : closeDialog(press.overlay.id);
});

/* ───────── routing ───────── */
const landingRoutes = { '/masuk': 'auth-card', '/fitur': 'fitur', '/cara-mulai': 'cara-mulai', '/paket': 'harga', '/faq': 'faq', '/kontak': 'kontak' };
function showLandingRoute() {
  const legacy = location.hash.slice(1);
  const legacyPath = Object.keys(landingRoutes).find(path => landingRoutes[path] === legacy);
  if (legacyPath) history.replaceState(null, '', legacyPath);
  const target = document.getElementById(landingRoutes[location.pathname]);
  if (target) target.scrollIntoView({ behavior: 'instant', block: 'start' });
  else window.scrollTo({top: 0, left: 0, behavior: 'instant'});
}
document.getElementById('view-login').addEventListener('click', event => {
  const link = event.target.closest('a[data-landing-route]');
  if (!link || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
  event.preventDefault();
  const path = link.getAttribute('href');
  if (location.pathname !== path || location.hash) history.pushState(null, '', path);
  document.getElementById(landingRoutes[path])?.scrollIntoView({ behavior: 'instant', block: 'start' });
});
const currentRoute = () => {
  const p = location.pathname.replace(/^\//, '') || 'dashboard';
  return TABS.includes(p) ? p : 'dashboard';
};
function navigate(tab, push = true) {
  if (push) history.pushState(null, '', '/' + tab);
  showTab(tab);
}
function tabLocked(tab) {
  if (state.me?.is_admin) return false;
  const feature = {bypass: 'allow_bypass', 'auto-reply': 'allow_auto_reply', rpc: 'allow_rpc'}[tab];
  const paid = ['dashboard', 'accounts', 'posts', 'bypass', 'auto-reply', 'rpc', 'logs'].includes(tab);
  return paid && (!state.me?.has_license || state.me.expired || (feature && !state.me[feature]));
}

function showTab(tab) {
  // Never reveal a route before the server has verified this session.
  if (!state.me) return;
  $('session-loading')?.remove();
  if (state.me?.is_suspended) {
    tab = 'support';
    if (currentRoute() !== tab) history.replaceState(null, '', '/support');
    $('suspend-notice').hidden = false;
  }
  if (tab !== 'posts') $('filter-auto').open = false;
  const locked = tabLocked(tab);
  const section = document.querySelector(`[data-view="${tab}"]`);
  if (section) {
    let notice = section.querySelector('.feature-locked');
    if (!notice) {
      notice = document.createElement('div');
      notice.className = 'notice exp-banner feature-locked';
      notice.innerHTML = '<p class="notice-title">Fitur terkunci</p><p class="notice-msg">Pesan paket melalui ticket Discord. Admin mengaktifkan akses setelah pembayaran dikonfirmasi.</p><button type="button" class="btn btn-primary" data-act="open-lic">Lihat cara aktivasi</button>';
      section.prepend(notice);
    }
    notice.hidden = !locked;
    for (const child of section.children) {
      if (child !== notice) child.hidden = !!locked;
    }
  }
  $('suspend-notice').hidden = !state.me?.is_suspended;
  document.querySelectorAll('[data-view]').forEach(s => { s.hidden = s.dataset.view !== tab; });
  const main = document.querySelector('main');
  if (main) main.style.visibility = 'visible';
  document.querySelectorAll('[data-tab]').forEach(a => {
    const on = a.dataset.tab === tab;
    a.classList.toggle('active', on);
    if (on) a.setAttribute('aria-current', 'page'); else a.removeAttribute('aria-current');
  });
  if (!state.me?.is_suspended && !tabLocked('dashboard')) loadStats();
  if (!locked) loadView(tab);
}
window.addEventListener('popstate', () => {
  if (!state.token) { showLandingRoute(); return; }
  const t = currentRoute(); if (t !== 'rpc') window.scrollTo(0, 0); showTab(t);
});

function loadView(tab) {
  if (tabLocked(tab)) return;
  if (tab === 'dashboard') return Promise.all([loadActivity(), loadDashQueries(), loadDashLogs()]);
  if (tab === 'logs') return loadLogs();
  if (tab === 'support') return;
  if (tab === 'auto-reply') return loadAutoReply();
  if (tab === 'rpc') return loadRpcAccounts();
  if (tab === 'bypass' || tab === 'posts') refreshBulkStart(tab === 'posts' ? 'auto' : 'bypass');
  if (tab === 'accounts') { loadAccounts().then(ok => { if (ok) renderAccountList(); else $('acc-list').innerHTML = errorBlock('Akun belum bisa dimuat', 'Periksa koneksi lalu coba lagi.'); }); return; }
  if (tab === 'admin') { setAdminTab(_activeAdminTab); return; }
  return loadQueries();
}
function refreshNow() {
  // Jangan render ulang tab admin dari polling umum 10 detik.
  // Tab admin punya pemuatan sendiri; Monitoring juga punya timer khusus.
  if (currentRoute() === 'admin' || currentRoute() === 'auto-reply') return;
  if (!state.me?.is_suspended && !tabLocked('dashboard')) loadStats();
  // Bug #8 fix: loadAccounts tidak dipanggil di refreshNow sehingga daftar akun
  // di state.accounts bisa stale kalau akun diedit dari tab lain atau token diganti.
  // refreshCurrent memanggil refreshNow, jadi loadAccounts ikut terpanggil tiap interval.
  if (!state.me?.is_suspended && !tabLocked('accounts')) loadAccounts();
  return loadView(currentRoute());
}
function refreshCurrent() {
  if (document.hidden || topOverlay() || !state.token) return;
  refreshNow();
}

/* ───────── dashboard ───────── */
function setHeader(on, n) {
  $('hdr-status').className = `pill ${on ? 'pill-on' : 'pill-off'}`;
  setText('hdr-status-t', on ? `${n} aktif` : 'Tidak aktif');
}
function setRing(rate) {
  const pct = rate == null ? 0 : Math.max(0, Math.min(100, rate));
  const fg = $('ring-fg');
  if (fg) fg.style.strokeDashoffset = String(188.5 * (1 - pct / 100));
  setText('ring-text', rate == null ? '-' : `${rate}%`);
  const ring = $('ring');
  if (!ring) return;
  ring.setAttribute('aria-label', rate == null ? 'Tingkat sukses, belum ada data' : `Tingkat sukses ${rate} persen`);
  ring.classList.remove('ring-good', 'ring-warn', 'ring-bad');
  if (rate != null) {
    if (pct >= 80) ring.classList.add('ring-good');
    else if (pct >= 50) ring.classList.add('ring-warn');
    else ring.classList.add('ring-bad');
  }
}

async function loadStats() {
  try {
    const s = await api('/stats');
    const on = (s.active || 0) > 0;
    setText('stat-total', s.total_posts ?? 0);
    const retentionDays = s.log_retention_days ?? '—';
    setText('stat-total-label', `Post sukses · ${retentionDays} hari`);
    setText('stat-sub-total', `+${s.posts_24h ?? 0} dalam 24 jam`);
    setText('stat-active', s.active ?? 0);
    setText('stat-sub-active', `dari ${s.scheduled ?? 0} query total`);
    setText('stat-failed', s.failed ?? 0);
    setText('stat-failed-label', `Gagal · ${retentionDays} hari`);
    setText('stat-sub-failed', s.success_rate == null ? 'Belum ada data 7 hari' : `${100 - s.success_rate}% gagal dalam 7 hari terakhir`);
    setText('stat-accounts', state.accounts.length);
    setText('stat-sub-accounts', `${state.accounts.filter(a => a.proxy).length} pakai proxy`);
    const cardFailed = $('card-failed');
    if (cardFailed) cardFailed.classList.toggle('is-alert', (s.failed || 0) > 0);
    const cardActive = $('card-active');
    if (cardActive) cardActive.classList.toggle('is-live', on);
    const hero = $('hero');
    if (hero) hero.classList.toggle('is-live', on);
    setText('hero-date', new Date().toLocaleDateString((window.lepostLocale?.() || 'id-ID'), { weekday: 'long', day: 'numeric', month: 'long' }));
    setText('hero-title', on ? `${s.active} query sedang berjalan` : 'Semua query sedang berhenti');
    setText('hero-sub', on
      ? `${s.posts_24h ?? 0} post sukses dalam 24 jam terakhir`
      : (s.scheduled ? 'Buka Auto Post atau Bypass, lalu tekan Start.' : 'Belum ada query. Mulai dari Auto Post.'));
    const retryBtn = $('hero-retry');
    if (retryBtn) retryBtn.hidden = true;
    setRing(s.success_rate ?? null);
    setHeader(on, s.active ?? 0);
    clearBg('stats');
  } catch (e) {
    setText('hero-title', 'Data belum bisa dimuat');
    setText('hero-sub', e.message);
    const retryBtn = $('hero-retry');
    if (retryBtn) retryBtn.hidden = false;
    reportBg('stats', e.message);
  }
}

/* ───────── grafik aktivitas (canvas) ───────── */
function drawLineChart(canvas, rows) {
  if (!canvas) return;
  const dpr = window.devicePixelRatio || 1;
  const W = canvas.clientWidth || 320, H = canvas.clientHeight || 180;
  if (W === 0 || H === 0) return;
  canvas.width = Math.round(W * dpr);
  canvas.height = Math.round(H * dpr);
  const ctx = canvas.getContext('2d');
  if (!ctx) return;
  ctx.scale(dpr, dpr);
  const PAD = { top: 20, right: 20, bottom: 36, left: 40 };
  const cW = W - PAD.left - PAD.right;
  const cH = H - PAD.top  - PAD.bottom;
  if (cW <= 0 || cH <= 0) return;

  const safeRows = Array.isArray(rows) ? rows : [];
  const okV  = safeRows.map(r => (r && typeof r.success === 'number') ? r.success : 0);
  const errV = safeRows.map(r => (r && typeof r.error   === 'number') ? r.error   : 0);
  const maxVal = Math.max(1, ...okV, ...errV);
  const labels = safeRows.map(r => dayLabel(r && r.date ? r.date : ''));
  const n = safeRows.length;
  if (n === 0) return;

  const xOf = i => PAD.left + (n < 2 ? cW / 2 : i * cW / (n - 1));
  const yOf = v => PAD.top + cH - (v / maxVal * cH);

  // background area subtle
  const bgGrad = ctx.createLinearGradient(0, PAD.top, 0, PAD.top + cH);
  bgGrad.addColorStop(0, 'rgba(200,122,74,0.03)');
  bgGrad.addColorStop(1, 'transparent');
  ctx.fillStyle = bgGrad;
  ctx.fillRect(PAD.left, PAD.top, cW, cH);

  // grid lines horizontal
  const gridSteps = [0, 0.25, 0.5, 0.75, 1];
  gridSteps.forEach((t, idx) => {
    const y = PAD.top + cH * (1 - t);
    // main grid line
    ctx.strokeStyle = idx === 0 ? 'rgba(200,122,74,0.18)' : 'rgba(255,255,255,0.055)';
    ctx.lineWidth = idx === 0 ? 1.5 : 1;
    ctx.setLineDash(idx === 0 ? [] : [3, 4]);
    ctx.beginPath(); ctx.moveTo(PAD.left, y); ctx.lineTo(PAD.left + cW, y); ctx.stroke();
    ctx.setLineDash([]);
  });

  // vertical grid lines
  labels.forEach((_, i) => {
    if (i === 0 || i === n - 1) return;
    ctx.strokeStyle = 'rgba(255,255,255,0.03)';
    ctx.lineWidth = 1;
    ctx.beginPath(); ctx.moveTo(xOf(i), PAD.top); ctx.lineTo(xOf(i), PAD.top + cH); ctx.stroke();
  });

  // y-labels
  ctx.fillStyle = 'rgba(200,122,74,0.6)';
  ctx.font = '600 10px Inter,system-ui,sans-serif';
  ctx.textAlign = 'right';
  [0, 0.5, 1].forEach(t => {
    const val = Math.round(maxVal * t);
    ctx.fillText(val, PAD.left - 8, PAD.top + cH * (1 - t) + 4);
  });

  function drawLine(vals, color, fillColor, glowColor) {
    if (!vals.some(v => v > 0)) return;
    // smooth curve via bezier
    ctx.beginPath();
    vals.forEach((v, i) => {
      const x = xOf(i), y = yOf(v);
      if (i === 0) {
        ctx.moveTo(x, y);
      } else {
        const px = xOf(i - 1), py = yOf(vals[i - 1]);
        const cpx = (px + x) / 2;
        ctx.bezierCurveTo(cpx, py, cpx, y, x, y);
      }
    });
    // glow shadow
    ctx.save();
    ctx.shadowColor = glowColor;
    ctx.shadowBlur = 8;
    ctx.strokeStyle = color; ctx.lineWidth = 2.5;
    ctx.lineJoin = 'round'; ctx.lineCap = 'round'; ctx.stroke();
    ctx.restore();

    // area fill under curve
    ctx.beginPath();
    vals.forEach((v, i) => {
      const x = xOf(i), y = yOf(v);
      if (i === 0) {
        ctx.moveTo(x, y);
      } else {
        const px = xOf(i - 1), py = yOf(vals[i - 1]);
        const cpx = (px + x) / 2;
        ctx.bezierCurveTo(cpx, py, cpx, y, x, y);
      }
    });
    ctx.lineTo(xOf(vals.length - 1), PAD.top + cH);
    ctx.lineTo(xOf(0), PAD.top + cH);
    ctx.closePath();
    const areaGrad = ctx.createLinearGradient(0, PAD.top, 0, PAD.top + cH);
    areaGrad.addColorStop(0, fillColor);
    areaGrad.addColorStop(0.7, 'transparent');
    ctx.fillStyle = areaGrad; ctx.fill();

    // dots with ring
    ctx.save();
    vals.forEach((v, i) => {
      if (v > 0) {
        const x = xOf(i), y = yOf(v);
        // outer ring
        ctx.beginPath(); ctx.arc(x, y, 6, 0, Math.PI * 2);
        ctx.fillStyle = 'rgba(0,0,0,0.5)'; ctx.fill();
        // inner dot
        ctx.beginPath(); ctx.arc(x, y, 3.5, 0, Math.PI * 2);
        ctx.fillStyle = color; ctx.fill();
        // value label above dot
        ctx.fillStyle = color;
        ctx.font = '700 9px Inter,system-ui,sans-serif';
        ctx.textAlign = 'center';
        ctx.fillText(v, x, Math.max(y - 10, PAD.top + 8));
      }
    });
    ctx.restore();
  }

  drawLine(errV, '#ff6b6b', 'rgba(255,107,107,0.18)', 'rgba(255,107,107,0.4)');
  drawLine(okV,  '#c87a4a', 'rgba(200,122,74,0.22)', 'rgba(200,122,74,0.5)');

  // x-labels styled
  ctx.fillStyle = 'rgba(255,255,255,0.45)';
  ctx.font = '600 10px Inter,system-ui,sans-serif';
  ctx.textAlign = 'center';
  labels.forEach((l, i) => {
    const x = xOf(i);
    // active day tick
    ctx.fillStyle = 'rgba(200,122,74,0.4)';
    ctx.fillRect(x - 0.5, PAD.top + cH + 4, 1, 4);
    ctx.fillStyle = 'rgba(255,255,255,0.45)';
    ctx.fillText(l, x, H - 6);
  });
}

let _chartAnim = null;
async function loadActivity() {
  const box = $('chart');
  if (!box) return;
  try {
    const rows = await api('/stats/activity?days=7');
    if (!changed('chart', rows)) return;
    const safeRows = Array.isArray(rows) ? rows : [];
    const ok  = sum(safeRows.map(r => r.success || 0));
    const bad = sum(safeRows.map(r => r.error   || 0));
    setText('chart-sum', ok + bad ? `${ok} sukses, ${bad} gagal dalam 7 hari` : 'Belum ada aktivitas');
    if (!ok && !bad) {
      box.innerHTML = '<p class="chart-empty">Belum ada aktivitas dalam 7 hari terakhir.</p>';
      return;
    }
    box.innerHTML = '<canvas id="chart-canvas" style="width:100%;height:180px;display:block"></canvas>';
    const canvas = $('chart-canvas');
    if (!canvas) return;
    let frame = 0; const totalFrames = 40;
    if (_chartAnim) cancelAnimationFrame(_chartAnim);
    function animate() {
      frame++;
      const ease = 1 - Math.pow(1 - Math.min(frame / totalFrames, 1), 3);
      drawLineChart(canvas, safeRows.map(r => ({
        date: r.date,
        success: Math.round((r.success || 0) * ease),
        error:   Math.round((r.error   || 0) * ease),
      })));
      if (ease < 1) _chartAnim = requestAnimationFrame(animate);
    }
    requestAnimationFrame(animate);
  } catch (e) {
    box.innerHTML = errorBlock('Grafik belum bisa dimuat.', e.message);
  }
}

async function fetchQueries() {
  const list = await api('/queries');
  state.queries = Array.isArray(list) ? list : [];
  return state.queries;
}

async function loadDashQueries() {
  const box = $('dash-running');
  if (!box) return;
  try {
    const list = await fetchQueries();
    const act = list.filter(q => q.status === 'active');
    if (!changed('run', act)) { tickCountdown(); return; }
    box.innerHTML = act.length
      ? `<ul class="run-flat">${act.map(q => {
          const bypass = q.query_type === 'bypass';
          return `<li class="run-flat-item">
            <span class="run-dot"></span>
            <span class="run-flat-name">${esc(chn(q.channel_name) || '#channel')}</span>
            <span class="tag ${bypass ? 'tag-bypass' : 'tag-auto'}">${bypass ? 'Bypass' : 'Auto'}</span>
            <span class="cd js-count run-flat-cd" data-active="1" data-next="${nextOf(q)}"></span>
          </li>`;
        }).join('')}</ul>`
      : inlineEmpty('Belum ada yang berjalan.', 'Tekan Start di Auto Post atau Bypass.');
    tickCountdown();
  } catch (e) {
    box.innerHTML = errorBlock('Status query belum bisa dimuat.', e.message);
  }
}

const logItem = l => {
  const err = l.level === 'ERROR', ok = l.level === 'SUCCESS';
  const cls = err ? 'lvl-err' : ok ? 'lvl-ok' : 'lvl-info';
  const label = err ? 'Error' : ok ? 'Sukses' : 'Info';
  return `<li>
    <time class="log-time" datetime="${esc(l.ts)}">${esc(shortTime(l.ts))}</time>
    <span class="lvl ${cls}">${label}</span>
    <p class="log-msg${err ? ' is-err' : ''}">${esc(fixMsg(l.message))}</p>
  </li>`;
};

async function loadDashLogs() {
  const box = $('dash-log-list');
  if (!box) return;
  try {
    const list = await api('/logs?limit=5');
    if (!changed('dlog', list)) return;
    box.innerHTML = list.length
      ? `<ul class="loglist">${list.map(logItem).join('')}</ul>`
      : inlineEmpty('Belum ada aktivitas.', 'Log akan muncul setelah query dijalankan.');
  } catch (e) {
    box.innerHTML = errorBlock('Log belum bisa dimuat.', e.message);
  }
}

function tickCountdown() {
  const now = Date.now();
  document.querySelectorAll('.js-count').forEach(el => {
    if (el.dataset.active === '0') {
      const last = el.dataset.last;
      setText(el, last ? `Terakhir jalan ${fmtDur((now - new Date(last)) / 1000)} lalu` : 'Belum pernah jalan');
      return;
    }
    const n = Number(el.dataset.next);
    if (!n) { setText(el, 'Menunggu post pertama'); return; }
    const diff = (n - now) / 1000;
    setText(el, diff > 0 ? `Post berikutnya dalam ${fmtDur(diff)}` : 'Sedang diproses');
  });
}

/* ───────── accounts ───────── */
function setSelect(sel, items, placeholder) {
  sel.innerHTML = '';
  sel.append(new Option(placeholder, ''));
  items.forEach(([v, t]) => sel.append(new Option(t, v)));
  if (sel.id === 'post-acc') queueMicrotask(refreshPostAccountPicker);
}

function syncAccountPicker(select, accounts) {
  const items = accounts.map(a => [String(a.id), `${a.label} (@${a.dc_user || '?'})`]);
  const options = [...select.options].slice(1);
  if (items.length
    ? items.length === options.length && items.every(([id, label], i) => options[i].value === id && options[i].text === label)
    : options.length === 1 && options[0].disabled) return;

  const current = select.value;
  setSelect(select, items, 'Pilih akun');
  if (!items.length) {
    const empty = new Option('Belum ada akun', '');
    empty.disabled = true;
    select.append(empty);
  } else if (items.some(([id]) => id === current)) {
    select.value = current;
  }
}

function filterAccountCards() {
  const query = ($('account-search')?.value || '').trim().toLocaleLowerCase();
  const cards = [...document.querySelectorAll('#acc-list .acc-card')];
  let visible = 0;
  for (const card of cards) {
    card.hidden = !card.dataset.accountSearch.includes(query);
    if (!card.hidden) visible++;
  }
  if ($('account-search-count')) $('account-search-count').textContent = `${visible} / ${state.accounts.length}`;
  if ($('account-search-empty')) $('account-search-empty').hidden = !cards.length || visible > 0;
}

function filterBypassAccounts() {
  const query = ($('bypass-account-search')?.value || '').trim().toLocaleLowerCase();
  const rows = [...document.querySelectorAll('#bypass-accounts .pick')];
  let visible = 0;
  for (const row of rows) {
    row.hidden = !row.dataset.accountSearch.includes(query);
    if (!row.hidden) visible++;
  }
  if ($('bypass-account-empty')) $('bypass-account-empty').hidden = !rows.length || visible > 0;
}

function refreshPostAccountPicker() {
  const select = $('post-acc'), list = $('post-account-options');
  if (!select || !list) return;
  const choice = $('post-account-choice');
  const current = select.selectedOptions[0];
  choice.toggleAttribute('data-user-content', Boolean(select.value));
  choice.textContent = current?.text || 'Pilih akun';
  const query = $('post-account-search').value.trim().toLocaleLowerCase();
  list.replaceChildren();
  for (const option of select.options) {
    if (option.disabled || !option.text.toLocaleLowerCase().includes(query)) continue;
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'account-picker-option';
    button.tabIndex = -1;
    button.setAttribute('role', 'option');
    button.setAttribute('aria-selected', String(option.value === select.value));
    button.toggleAttribute('data-user-content', Boolean(option.value));
    button.dataset.value = option.value;
    button.textContent = option.text;
    list.append(button);
  }
  $('post-account-empty').hidden = list.childElementCount > 0;
}

function setupAccountSearch() {
  $('account-search')?.addEventListener('input', filterAccountCards);
  $('bypass-account-search')?.addEventListener('input', filterBypassAccounts);
  const picker = $('post-account-picker'), search = $('post-account-search');
  if (!picker || !search) return;
  search.addEventListener('input', refreshPostAccountPicker);
  $('post-acc').addEventListener('change', refreshPostAccountPicker);
  picker.addEventListener('toggle', () => {
    if (picker.open) {
      search.value = '';
      refreshPostAccountPicker();
      search.focus();
    }
  });
  $('post-account-options').addEventListener('click', event => {
    const option = event.target.closest('.account-picker-option');
    if (!option) return;
    const select = $('post-acc');
    select.value = option.dataset.value;
    picker.open = false;
    select.dispatchEvent(new Event('change', {bubbles:true}));
    $('post-account-trigger').focus();
  });
  picker.addEventListener('keydown', event => {
    if (event.key === 'Escape' && picker.open) {
      event.preventDefault();
      event.stopPropagation();
      picker.open = false;
      $('post-account-trigger').focus();
    } else if (['ArrowDown', 'ArrowUp', 'Home', 'End'].includes(event.key)) {
      const buttons = [...picker.querySelectorAll('.account-picker-option')];
      if (!picker.open || !buttons.length) return;
      if (event.target === search && event.key !== 'ArrowDown') return;
      event.preventDefault();
      const index = buttons.indexOf(document.activeElement);
      const next = event.key === 'Home' ? 0 : event.key === 'End' ? buttons.length - 1
        : (index + (event.key === 'ArrowDown' ? 1 : -1) + buttons.length) % buttons.length;
      buttons[next].focus();
    }
  });
  document.addEventListener('click', event => {
    if (picker.open && !picker.contains(event.target)) picker.open = false;
  });
}

let accountLoadSequence = 0;
async function loadAccounts() {
  const request = ++accountLoadSequence;
  try {
    const previousCount = state.accounts.length;
    const accounts = await api('/accounts');
    if (request !== accountLoadSequence) return false;
    state.accounts = accounts;
    const firstLoad = !state.loaded.accounts;
    state.loaded.accounts = true;
    if (state.loaded.queries && (firstLoad || previousCount !== state.accounts.length)) {
      renderQueries(state.queries || []);
    }
    const sel = $('post-acc');
    const cur = sel ? sel.value : '';
    if (sel) {
      setSelect(sel, state.accounts.map(a => [a.id, `${a.label} (@${a.dc_user || '?'})`]), 'Pilih akun');
      if (cur) sel.value = cur;
    }
    renderBypassAccounts();
    clearBg('accounts');
    
    // Auto-validate background dimatikan: cek token berulang ke Discord tanpa proxy
    // memicu force-logout sesi asli + token invalid (lihat insiden 19 Des 2026).
    // validateAccountsInBackground();
    return true;
  } catch (e) {
    if (request !== accountLoadSequence) return false;
    reportBg('accounts', 'Akun belum bisa dimuat: ' + e.message);
    return false;
  }
}

async function refreshAccountStatusView() {
  // Only reads Lepost's stored observations; never calls Discord validation.
  if (await loadAccounts()) renderAccountList(true);
}

function accountTokenBadge(account, now = Date.now()) {
  const title = 'Hasil pemeriksaan terakhir, bukan status sesi langsung';
  if (account.token_valid === false) {
    return {className: 'badge badge-danger', label: 'TOKEN INVALID', title};
  }
  const checkedAt = Date.parse(account.token_checked_at);
  const age = now - checkedAt;
  if (account.token_valid === true && Number.isFinite(checkedAt) && age >= 0 && age < 300000) {
    return {className: 'badge badge-ok', label: 'TERAKHIR VALID', title};
  }
  return {className: 'badge', label: 'BELUM TERVERIFIKASI', title};
}

let pendingTokenStatuses = null;
const tokenRetryAt = new Map();
async function validateAccountsInBackground() {
  if (pendingTokenStatuses) return;
  const now = Date.now();
  const due = state.accounts.filter(account =>
    !(Date.parse(account.token_checked_at) > now - 300000) &&
    !(tokenRetryAt.get(account.id) > now)
  );
  if (!due.length) return;
  pendingTokenStatuses = new Map(due.map(account => [account.id, account.token_valid]));
  try {
    // Keep Discord traffic sequential and publish the refreshed badges together.
    for (const account of due) {
      try {
        await api(`/accounts/${account.id}/validate`);
      } catch {
        // Preserve the last confirmed result during temporary failures.
      }
      tokenRetryAt.set(account.id, Date.now() + 60000);
    }
  } finally {
    pendingTokenStatuses = null;
  }
  if (await loadAccounts() && currentRoute() === 'accounts') renderAccountList();
}

let accountGestureId = null;
let accountRenderDelay = null;
let accountRenderPending = false;
let accountRenderForce = false;
document.addEventListener('pointerdown', event => {
  if (!(event.target instanceof Element) || !event.target.closest('#acc-list')) return;
  accountGestureId = event.pointerId;
  clearTimeout(accountRenderDelay);
  accountRenderDelay = null;
}, true);
function finishAccountGesture(event) {
  if (accountGestureId === null || (event && event.pointerId !== accountGestureId)) return;
  accountGestureId = null;
  // Let the same gesture's click finish before replacing any action buttons.
  accountRenderDelay = setTimeout(() => {
    accountRenderDelay = null;
    if (!accountRenderPending) return;
    const force = accountRenderForce;
    accountRenderPending = accountRenderForce = false;
    renderAccountList(force);
  }, 350);
}
document.addEventListener('pointerup', finishAccountGesture, true);
document.addEventListener('pointercancel', finishAccountGesture, true);
window.addEventListener('blur', () => finishAccountGesture());

const statusBadge = (a) => {
  const s = a.discord_status || 'online';
  const colors = {online:'#23a55a',idle:'#f0b232',dnd:'#f23f43',invisible:'#80848e'};
  const labels = {online:'Online',idle:'Idle',dnd:'DND',invisible:'Invisible'};
  const ko = a.keep_online ? '<span class="badge badge-ok" style="margin-left:4px;font-size:0.75em">24/7</span>' : '';
  return '<span style="display:inline-flex;align-items:center;gap:4px;font-size:0.78em;background:rgba(255,255,255,0.07);padding:2px 8px;border-radius:20px"><span style="width:8px;height:8px;border-radius:50%;background:' + colors[s] + ';display:inline-block"></span>' + labels[s] + '</span>' + ko;
};

function renderAccountList(force = false) {
  const box = $('acc-list');
  if (!box) return;
  if (accountGestureId !== null || accountRenderDelay !== null) {
    accountRenderPending = true;
    accountRenderForce ||= force;
    return;
  }
  const previousScrollTop = box.scrollTop;
  if (!state.accounts.length) {
    box.innerHTML = emptyBlock('Belum ada akun', 'Tambahkan akun pertama supaya bisa dipilih saat membuat jadwal.', 'add-account', 'Tambah Akun', emptyBrandLogo);
    state.sig['accounts'] = '';
    filterAccountCards();
    return;
  }
  if (!force && !changed('accounts', state.accounts.map(a => ({...a, token_badge: accountTokenBadge(a).label})))) return;
  box.innerHTML = state.accounts.map(a => {
    const avatarUrl = a.dc_id && a.dc_avatar
      ? `https://cdn.discordapp.com/avatars/${a.dc_id}/${a.dc_avatar}.png?size=64`
      : null;
    
    const initChar = esc((a.discord_username || a.label || '?').charAt(0).toUpperCase());
    const avatarContent = avatarUrl
      ? `<img src="${avatarUrl}" class="acc-avatar-img" data-acc="${a.id}" alt="${esc(a.label)}" onerror="this.onerror=null;this.outerHTML='<span class=\\'avatar\\' aria-hidden=\\'true\\'>${initChar}</span>'">`
      : `<span class="avatar" aria-hidden="true">${initChar}</span>`;
    const statusColors = {online:'#23a55a',idle:'#f0b232',dnd:'#f23f43',invisible:'#80848e'};
    const statusLabels = {online:'Online',idle:'Idle',dnd:'DND',invisible:'Invisible'};
    const s = a.discord_status || 'online';
    
    const badge = accountTokenBadge(a);
    const tokenBadge = `<span class="${badge.className}" title="${badge.title}">${badge.label}</span>`;

    return `
    <div class="acc-card" data-account-search="${esc(`${a.label} ${a.discord_username || a.dc_user || ''}`.toLocaleLowerCase())}" style="position:relative">
      <button type="button" class="btn btn-icon btn-sm" style="position:absolute;top:8px;right:8px;border:1px solid rgba(255,255,255,0.15);border-radius:6px;z-index:10" data-act="edit-label" data-id="${a.id}" data-label="${esc(a.label)}" aria-label="Edit nama ${esc(a.label)}">
        <svg class="ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><path d="M11 4H4a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-7"/><path d="M18.5 2.5a2.121 2.121 0 0 1 3 3L12 15l-4 1 1-4 9.5-9.5z"/></svg>
      </button>
      <div class="acc-card-top">
        <div class="acc-avatar-wrap">
          ${avatarContent}
          <span class="acc-status-dot" style="background:${statusColors[s]}" title="${statusLabels[s]}"></span>
        </div>
        <div class="acc-card-info">
          <div class="acc-card-name">${esc(a.label)}</div>
          <div class="acc-card-user">@${esc(a.discord_username || '?')}</div>
          <div class="acc-card-badges">
            ${tokenBadge}
            <span class="badge" style="background:${statusColors[s]}22;color:${statusColors[s]};border:1px solid ${statusColors[s]}55">${statusLabels[s]}</span>
            ${a.keep_online ? '<span class="badge badge-ok">Online 24/7</span>' : ''}
            ${a.proxy ? '<span class="badge" style="background:rgba(255,255,255,0.08);color:#ccc">Proxy</span>' : ''}
          </div>
        </div>
      </div>
      <div class="acc-card-actions" style="display:grid;grid-template-columns:1fr 1fr 1fr 36px;gap:6px;align-items:center">
        <button type="button" class="btn btn-sm" data-act="open-status" data-id="${a.id}">Atur status</button>
        <button type="button" class="btn btn-sm" data-act="open-webhook" data-id="${a.id}" data-label="${esc(a.label)}">Webhook</button>
        <button type="button" class="btn btn-sm" data-act="edit-token" data-id="${a.id}" data-label="${esc(a.label)}"><svg class="ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><circle cx="8" cy="15" r="4"/><path d="M12 11l8-8m-3 0l2 2m-4 1l2 2"/></svg> Perbarui token</button>
        <button type="button" class="btn btn-sm account-delete-button" style="border:1px solid rgba(255,255,255,0.15);border-radius:6px;" data-act="del-acc" data-id="${a.id}" aria-label="Hapus akun ${esc(a.label)}">${icon('trash')}<span class="account-delete-label">Hapus</span></button>
      </div>
    </div>`;
  }).join('');
  filterAccountCards();
  box.scrollTop = previousScrollTop;
}

function renderBypassAccounts() {
  const box = $('bypass-accounts');
  if (!box) return;
  if (!state.accounts.length) {
    box.innerHTML = emptyBlock('Belum ada akun', 'Tambahkan akun dari menu Kelola Akun. Bypass memerlukan minimal dua akun.', 'go-accounts', 'Tambah Akun', emptyBrandLogo);
    return;
  }
  box.innerHTML = state.accounts.map(a => `
    <div class="pick" data-account-search="${esc(`${a.label} ${a.dc_user || ''}`.toLocaleLowerCase())}">
      <label class="check">
        <input type="checkbox" class="bypass-check" value="${a.id}">
        <span>${esc(a.label)} <span class="muted">@${esc(a.dc_user || '?')}</span></span>
      </label>
      <textarea class="textarea bypass-text" rows="2" hidden aria-label="Pesan untuk ${esc(a.label)}" placeholder="Pesan untuk akun ini"></textarea>
    </div>`).join('');
  filterBypassAccounts();
}

async function hapusAkun(id) {
  const acc = state.accounts.find(a => a.id === id);
  if (!(await ask('Hapus akun ini?', `${acc ? acc.label : 'Akun'}. Query dan log tetap tersimpan. Query terkait dihentikan sementara. Pesan akun yang dihapus tetap dapat dibaca lewat Edit.`, 'Hapus'))) return;
  try {
    tokenRetryAt.delete(id);
    await api(`/accounts/${id}`, { method: 'DELETE' });
    await loadAccounts();
    renderAccountList();
    await loadQueries();
    loadStats();
    toast('Akun dihapus. Query dan log tetap tersimpan.');
  } catch (e) { toast(e.message, true); }
}

async function editLabel(id, currentLabel) {
  const dlg = $('dlg-edit-label');
  if (!dlg) return;
  $('edit-label-input').value = currentLabel;
  dlg.dataset.accId = id;
  openDialog('dlg-edit-label');
}

async function submitEditLabel(e) {
  e.preventDefault();
  const dlg = $('dlg-edit-label');
  const id = Number(dlg?.dataset.accId);
  const newLabel = $('edit-label-input')?.value.trim();
  if (!newLabel) return toast('Nama akun wajib diisi.', true);
  const btn = e.submitter || e.target.querySelector('[type=submit]');
  setBusy(btn, true);
  try {
    await api(`/accounts/${id}`, { method: 'PATCH', body: JSON.stringify({ label: newLabel }) });
    // Update label di state lokal — jangan fetch ulang supaya urutan tidak berubah
    const idx = state.accounts.findIndex(a => a.id === id);
    if (idx !== -1) state.accounts[idx].label = newLabel;
    closeDialog('dlg-edit-label');
    renderAccountList();
    toast('Nama akun berhasil diubah.');
  } catch (err) { toast(err.message, true); }
  finally { setBusy(btn, false); }
}

function openEditToken(id, label, opener) {
  const dlg = $('dlg-edit-token');
  if (!dlg) return;
  $('edit-token-label').textContent = label || 'Akun';
  $('edit-token-input').value = '';
  dlg.dataset.accId = id;
  openDialog('dlg-edit-token', opener);
}

async function submitEditToken(e) {
  e.preventDefault();
  const dlg = $('dlg-edit-token');
  const id = Number(dlg?.dataset.accId);
  const token = $('edit-token-input')?.value.trim();
  if (!token) return toast('Token baru wajib diisi.', true);
  const btn = e.submitter || e.target.querySelector('[type=submit]');
  setBusy(btn, true);
  try {
    tokenRetryAt.delete(id);
    await api(`/accounts/${id}`, { method: 'PATCH', body: JSON.stringify({ token }) });
    closeDialog('dlg-edit-token');
    await loadAccounts();
    renderAccountList(true);
    toast('Token berhasil diganti. Query yang pakai akun ini akan pakai token baru.');
  } catch (err) { toast(err.message, true); }
  finally { setBusy(btn, false); }
}

function openAccounts(opener) {
  navigate('accounts');
}

let _tokenCheckTimer = null;
let _tokenCheckGeneration = 0;
function cancelTokenCheck() {
  clearTimeout(_tokenCheckTimer);
  _tokenCheckTimer = null;
  _tokenCheckGeneration += 1;
  const status = $('acc-token-status');
  if (status) status.textContent = '';
}

function setupTokenCheck() {
  const input = $('acc-token');
  const status = $('acc-token-status');
  if (!input || !status) return;
  const scheduleCheck = () => {
    cancelTokenCheck();
    const token = input.value.trim();
    const proxy = $('acc-proxy')?.value.trim() || '';
    if (token.length < 20 || $('dlg-add-acc')?.hidden) return;
    const generation = _tokenCheckGeneration;
    const isCurrent = () => generation === _tokenCheckGeneration &&
      !$('dlg-add-acc')?.hidden && input.value.trim() === token &&
      ($('acc-proxy')?.value.trim() || '') === proxy;
    status.style.color = 'var(--muted)';
    status.textContent = 'Mengecek token...';
    _tokenCheckTimer = setTimeout(async () => {
      _tokenCheckTimer = null;
      if (!isCurrent()) return;
      try {
        const result = await api('/accounts/check-token', {
          method: 'POST', body: JSON.stringify({token, proxy}),
        });
        if (!isCurrent()) return;
        if (result.valid === true) {
          status.style.color = 'var(--go)';
          status.textContent = `✓ Valid — @${result.username || ''}`;
        } else if (result.valid === false) {
          status.style.color = 'var(--stop)';
          status.textContent = `✗ ${result.message || 'Token tidak valid'}`;
        } else {
          status.style.color = 'var(--muted)';
          status.textContent = result.message || 'Validitas token belum terkonfirmasi.';
        }
      } catch (error) {
        if (!isCurrent()) return;
        status.style.color = 'var(--muted)';
        status.textContent = `Pemeriksaan gagal: ${error.message}`;
      }
    }, 800);
  };
  // Disabled auto check-token on paste/input to prevent double Discord API calls
  $('form-acc-dlg')?.addEventListener('reset', cancelTokenCheck);
}

async function submitAccount(e) {
  e.preventDefault();
  const label = $('acc-label')?.value.trim() || '';
  const token = $('acc-token')?.value.trim() || '';
  const proxy = $('acc-proxy')?.value.trim() || '';
  if (!label || !token) return toast('Nama akun dan token wajib diisi.', true);
  cancelTokenCheck();
  const btn = e.submitter || e.target.querySelector('[type=submit]');
  setBusy(btn, true);
  try {
    await api('/accounts', { method: 'POST', body: JSON.stringify({ label, token, proxy }) });
    e.target.reset();
    const status = $('acc-token-status');
    if (status) status.textContent = '';
    closeDialog('dlg-add-acc');
    await loadAccounts();
    renderAccountList(true);
    loadStats();
    toast('Akun ditambahkan.');
  } catch (err) { toast(err.message, true); }
  finally { setBusy(btn, false); }
}

/* ───────── channel ───────── */
function resetChannels(mode) {
  state.channels[mode] = [];
  const search = $(`${mode}-ch-search`);
  if (search) search.value = '';
  const chSel = $(`${mode}-channel`);
  if (chSel) { setSelect(chSel, [], 'Pilih server dulu'); chSel.disabled = true; }
}

async function loadGuilds(accId, mode, keepChannel = false) {
  clearDialogErrors($(`dlg-${mode}`));
  const sel = $(`${mode}-guild`);
  if (!sel) return [];
  const req = ++state.reqId[mode];
  if (!keepChannel) resetChannels(mode);
  if (!accId) {
    setSelect(sel, [], 'Pilih akun dulu');
    sel.disabled = true;
    return [];
  }
  setSelect(sel, [], 'Memuat server...');
  sel.disabled = true;
  try {
    const guilds = await api(`/fetch/guilds/${accId}`);
    if (req !== state.reqId[mode]) return [];
    clearDialogErrors($(`dlg-${mode}`));
    setSelect(sel, guilds.map(g => [g.id, g.name]), 'Pilih server');
    sel.disabled = false;
    return guilds;
  } catch (e) {
    if (req !== state.reqId[mode]) return [];
    setSelect(sel, [], 'Gagal memuat server');
    sel.disabled = false;
    toast(e.message, true);
    return [];
  }
}

async function loadChannels(accId, gid, mode, keep = null) {
  const sel = $(`${mode}-channel`);
  if (!sel) return;
  // Bug fix: pakai state.reqId[mode] bukan state.reqId.ch yang di-share semua mode.
  // Kalau post dan bypass load channel bersamaan, reqId.ch yang shared bisa cancel
  // request yang salah, membuat channel salah satu form tidak muncul.
  const req = ++state.reqId[mode];
  state.channels[mode] = [];
  if (!gid || !accId) { resetChannels(mode); return; }
  setSelect(sel, [], 'Memuat channel...');
  sel.disabled = true;
  try {
    const chans = await api(`/fetch/channels/${accId}/${gid}`);
    if (req !== state.reqId[mode]) return;
    if (keep && keep.id && !chans.some(c => c.id === keep.id)) {
      chans.unshift({ id: keep.id, name: String(keep.name).replace(/^#/, ''), slowmode: 0 });
    }
    state.channels[mode] = chans;
    const search = $(`${mode}-ch-search`);
    if (search) search.value = '';
    renderChannelOptions(mode, keep?.id);
    sel.disabled = false;
  } catch (e) {
    if (req !== state.reqId[mode]) return;
    setSelect(sel, [], 'Gagal memuat channel');
    sel.disabled = false;
    toast(e.message, true);
  }
}

function renderChannelOptions(mode, selectId) {
  const sel = $(`${mode}-channel`);
  if (!sel) return;
  const all = state.channels[mode];
  const current = selectId ?? sel.value;
  const searchEl = $(`${mode}-ch-search`);
  const kw = searchEl ? searchEl.value.trim().toLowerCase().replace(/^#/, '') : '';
  const list = all.filter(c => c.name.toLowerCase().includes(kw));
  const items = list.map(c => [c.id, chn(c.name)]);
  setSelect(sel, items, all.length ? (items.length ? 'Pilih channel' : 'Channel tidak ketemu') : 'Pilih server dulu');
  if (current && items.some(([v]) => v === current)) sel.value = current;
  sel.disabled = !all.length;
}

function channelOf(mode) {
  const sel = $(`${mode}-channel`);
  if (!sel) return { id: '', name: '' };
  const id = sel.value;
  const name = sel.options[sel.selectedIndex]?.text || '';
  return { id, name: id ? name : '' };
}

function onPickChannel(mode) {
  const id = $(`${mode}-channel`)?.value;
  const c = state.channels[mode].find(x => x.id === id);
  if (!c) return;
  const mins = c.slowmode > 0 ? Math.ceil(c.slowmode / 60) : 1;
  if (mode === 'post') {
    const pd = $('post-delay');
    if (pd) pd.value = mins;
  } else {
    const bts = $('bypass-total-slowmode');
    if (bts) { bts.value = mins; recalcBypassDelay(); }
  }
}

function removedMessagesHtml(removed) {
  if (!removed?.length) return '';
  return `<details class="more removed-account-messages"><summary>Pesan dari akun yang dihapus</summary>
    <p class="hint">Pesan tetap tersimpan. Pilih akun pengganti lewat Edit untuk melanjutkan.</p>
    ${removed.map(target => `<div class="field"><span data-user-content>${esc(target.label || 'Akun')}</span><textarea class="textarea" rows="3" readonly aria-label="Pesan tersimpan" data-user-content>${esc(target.content || '')}</textarea></div>`).join('')}
  </details>`;
}

function showRemovedMessages(mode, removed = []) {
  const box = $(`${mode}-removed-messages`);
  if (!box) return;
  box.hidden = !removed.length;
  box.innerHTML = removedMessagesHtml(removed);
}

/* ───────── post dialog ───────── */
function resetPostForm() {
  showRemovedMessages('post');
  state.editEmbed = {};
  const f = $('form-post'); if (f) f.reset();
  const pid = $('post-id'); if (pid) pid.value = '';
  const title = $('dlg-post-title'); if (title) title.textContent = 'Buat Post';
  const webhook = $('post-webhook-url');
  if (webhook) webhook.value = localStorage.getItem('lepost_webhook') || '';
  const guild = $('post-guild');
  if (guild) { setSelect(guild, [], 'Pilih akun dulu'); guild.disabled = true; }
  resetChannels('post');
  // Load last settings
  try {
    const last = JSON.parse(localStorage.getItem('lepost_last_post') || '{}');
    if (last.acc) { const a = $('post-acc'); if (a) a.value = last.acc; }
    if (last.delay) { const d = $('post-delay'); if (d) d.value = last.delay; }
    if (last.random) { const r = $('post-delay-random'); if (r) r.value = last.random; }
    if (last.acc && last.guild) {
      loadGuilds(last.acc, 'post').then(guilds => {
        const gSel = $('post-guild');
        if (gSel && guilds && guilds.some(g => g.id === last.guild)) {
          gSel.value = last.guild;
          loadChannels(last.acc, last.guild, 'post').then(() => {
            if (last.channel) {
              const cSel = $('post-channel');
              if (cSel) { cSel.value = last.channel; cSel.dispatchEvent(new Event('change')); }
            }
          });
        }
      });
    }
  } catch(e) {}
}

function openPost(opener) {
  if (!state.accounts.length) return toast('Tambah akun dulu lewat menu Akun.', true);
  resetPostForm();
  const accSel = $('post-acc');
  if (accSel && state.accounts[0]) {
    accSel.value = state.accounts[0].id;
    loadGuilds(state.accounts[0].id, 'post');
  }
  openDialog('dlg-post', opener);
}

async function submitPost(e) {
  e.preventDefault();
  const id = $('post-id')?.value || '';
  const accId = Number($('post-acc')?.value || 0);
  const ch = channelOf('post');
  const content = $('post-content')?.value || '';
  const delay = Math.ceil(Number($('post-delay')?.value || 5));
  if (!accId) return toast('Pilih akun dulu.', true);
  if (!ch.id) return toast('Pilih server dan channel dulu.', true);
  if (!content.trim()) return toast('Isi pesan dulu.', true);
  if (!(delay >= 1)) return toast('Delay minimal 1 menit.', true);
  const webhook = $('post-webhook-url')?.value.trim() || '';
  if (webhook) localStorage.setItem('lepost_webhook', webhook);
  const payload = {
    query_type: 'auto',
    bypass_data: [{ account_id: accId, content }],
    guild_id: $('post-guild')?.value || '',
    channel_id: ch.id, channel_name: ch.name,
    content, embed: state.editEmbed || {}, webhook_url: webhook, delay_min: delay,
    delay_random_min: Number($('post-delay-random')?.value) || 0,
    typing_sim: true,
  };
  // Save last settings
  try {
    localStorage.setItem('lepost_last_post', JSON.stringify({
      acc: $('post-acc')?.value,
      delay: $('post-delay')?.value,
      random: $('post-delay-random')?.value,
    }));
  } catch(e) {}
  await saveQuery(e.target, id, payload, 'Post disimpan.', 'dlg-post');
}

/* ───────── bypass dialog ───────── */
const firstChecked = () => document.querySelector('.bypass-check:checked')?.value || '';

function recalcBypassDelay() {
  const totalEl = $('bypass-total-slowmode');
  const total = Math.max(1, parseInt(totalEl?.value || '1', 10) || 1);
  const n = document.querySelectorAll('.bypass-check:checked').length;
  // Bug fix: bypass-delay hanya untuk tampilan info (menit per akun = total/n).
  // Nilai yang dikirim ke API adalah totalSM langsung (bukan per-akun),
  // karena worker sudah bagi sendiri. Jadi field ini read-only/display only.
  const delayEl = $('bypass-delay');
  if (delayEl) delayEl.value = n > 0 ? Math.ceil(total / n) : total;
  setText('bypass-count', `${n} akun dipilih`);
}

function syncBypassRef() {
  const ref = firstChecked();
  if (ref === state.bypassRef) return;
  state.bypassRef = ref;
  if (ref) loadGuilds(ref, 'bypass');
  else {
    const bg = $('bypass-guild');
    if (bg) { setSelect(bg, [], 'Pilih akun dulu'); bg.disabled = true; }
    resetChannels('bypass');
  }
}

function onBypassPick(e) {
  const cb = e.target;
  if (!cb.matches('.bypass-check')) return;
  const pick = cb.closest('.pick');
  pick.classList.toggle('is-on', cb.checked);
  pick.querySelector('.bypass-text').hidden = !cb.checked;
  recalcBypassDelay();
  syncBypassRef();
}

function selectAllBypass() {
  document.querySelectorAll('.bypass-check').forEach(cb => {
    cb.checked = true;
    const pick = cb.closest('.pick');
    pick.classList.add('is-on');
    pick.querySelector('.bypass-text').hidden = false;
  });
  recalcBypassDelay();
  syncBypassRef();
}

function resetBypassForm() {
  showRemovedMessages('bypass');
  $('bypass-account-search').value = '';
  filterBypassAccounts();
  const f = $('form-bypass'); if (f) f.reset();
  const bid = $('bypass-id'); if (bid) bid.value = '';
  const title = $('dlg-bypass-title'); if (title) title.textContent = 'Buat Bypass';
  document.querySelectorAll('.pick').forEach(p => {
    p.classList.remove('is-on');
    p.querySelector('.bypass-text').hidden = true;
  });
  state.bypassRef = '';
  const bg = $('bypass-guild');
  if (bg) { setSelect(bg, [], 'Pilih akun dulu'); bg.disabled = true; }
  resetChannels('bypass');
  recalcBypassDelay();
  // Load last bypass settings
  try {
    const last = JSON.parse(localStorage.getItem('lepost_last_bypass') || '{}');
    if (last.accs && Array.isArray(last.accs)) {
      last.accs.forEach(accId => {
        const cb = document.querySelector(`.bypass-check[value="${accId}"]`);
        if (cb) { cb.checked = true; cb.closest('.pick').classList.add('is-on'); cb.closest('.pick').querySelector('.bypass-text').hidden = false; }
      });
      recalcBypassDelay();
    }
  } catch(e) {}
}

function openBypass(opener) {
  if (state.accounts.length < 2) return toast('Bypass butuh minimal 2 akun.', true);
  resetBypassForm();
  openDialog('dlg-bypass', opener);
}

async function submitBypass(e) {
  e.preventDefault();
  const id = $('bypass-id')?.value || '';
  const data = [...document.querySelectorAll('.bypass-check:checked')].map(c => ({
    account_id: Number(c.value),
    content: c.closest('.pick').querySelector('.bypass-text').value,
  }));
  const ch = channelOf('bypass');
  if (data.length < 2) return toast('Pilih minimal 2 akun.', true);
  if (data.some(d => !d.content.trim())) return toast('Isi pesan untuk setiap akun yang dipilih.', true);
  if (!ch.id) return toast('Pilih server dan channel dulu.', true);
  const totalSM = Math.max(1, Math.ceil(parseFloat($('bypass-total-slowmode')?.value) || 120));
  // Bug fix: kirim totalSM langsung ke API sebagai delay_min.
  // Worker sudah bagi sendiri (delay_min * 60 / nAcc) supaya tiap akun dapat jatah waktunya.
  // Dulu frontend bagi dulu (totalSM/nAcc) lalu worker bagi lagi = double-division, bypass jalan nAcc² lebih cepat.
  const payload = {
    query_type: 'bypass', bypass_data: data,
    guild_id: $('bypass-guild')?.value || '',
    channel_id: ch.id, channel_name: ch.name,
    delay_min: totalSM,
  };
  // Save last bypass settings
  try {
    const checkedAccs = [...document.querySelectorAll('.bypass-check:checked')].map(c => c.value);
    localStorage.setItem('lepost_last_bypass', JSON.stringify({ accs: checkedAccs }));
  } catch(e) {}
  await saveQuery(e.target, id, payload, 'Bypass disimpan.', 'dlg-bypass');
}

async function saveQuery(form, id, payload, okMsg, dialogId) {
  const btn = form.querySelector('[type=submit]');
  setBusy(btn, true);
  try {
    const body = JSON.stringify(payload);
    if (id) await api(`/queries/${id}`, { method: 'PATCH', body });
    else await api('/queries', { method: 'POST', body });
    toast(okMsg);
    closeDialog(dialogId);
    refreshNow();
  } catch (err) { toast(err.message, true); }
  finally { setBusy(btn, false); }
}

function setBusy(el, busy) {
  if (!el) return;
  el.disabled = busy;
  el.setAttribute('aria-busy', busy ? 'true' : 'false');
}

/* ───────── edit query ───────── */
async function editQ(id) {
  const q = state.queries.find(x => x.id === id);
  if (!q) return toast('Query tidak ditemukan, muat ulang daftar.', true);
  const keep = { id: q.channel_id, name: q.channel_name || q.channel_id };
  const opener = document.activeElement;

  if (q.query_type === 'auto') {
    resetPostForm();
    state.editEmbed = q.embed || {};
    showRemovedMessages('post', q.removed_accounts || []);
    const accId = q.bypass_data?.[0]?.account_id || '';
    const title = $('dlg-post-title'); if (title) title.textContent = 'Edit Post';
    const pid = $('post-id'); if (pid) pid.value = q.id;
    const pacc = $('post-acc'); if (pacc) pacc.value = accId;
    const pc = $('post-content'); if (pc) pc.value = q.content || q.bypass_data?.[0]?.content || '';
    const pd = $('post-delay'); if (pd) pd.value = q.delay_min;
    const pdr = $('post-delay-random'); if (pdr) pdr.value = q.delay_random_min || 0;
    const pw = $('post-webhook-url'); if (pw) pw.value = q.webhook_url || '';
    openDialog('dlg-post', opener);
    const guilds = await loadGuilds(accId, 'post', true);
    if (q.guild_id && guilds.some(g => g.id === q.guild_id)) {
      const pg = $('post-guild'); if (pg) pg.value = q.guild_id;
      await loadChannels(accId, q.guild_id, 'post', keep);
    }
  } else {
    resetBypassForm();
    showRemovedMessages('bypass', q.removed_accounts || []);
    const title = $('dlg-bypass-title'); if (title) title.textContent = 'Edit Bypass';
    const bid = $('bypass-id'); if (bid) bid.value = q.id;
    // Hitung total slowmode: delay_min (tersimpan = totalSM langsung sejak bug fix)
    // Untuk data lama (sebelum fix) yang menyimpan per-akun, coba deteksi:
    // kalau delay_min kecil dan nAcc > 1, kemungkinan data lama → kalikan nAcc sebagai fallback
    const nAccQ = (q.bypass_data || []).length || 1;
    const totalSlowQ = q.delay_min;
    const bts = $('bypass-total-slowmode'); if (bts) bts.value = totalSlowQ;
    // Bug fix: akun yang sudah dihapus dulu di-skip diam-diam tanpa peringatan ke user.
    // Sekarang hitung dulu akun yang hilang, tampilkan toast peringatan.
    let missingAccs = 0;
    (q.bypass_data || []).forEach(d => {
      const cb = document.querySelector(`.bypass-check[value="${d.account_id}"]`);
      if (!cb) { missingAccs++; return; }
      cb.checked = true;
      const pick = cb.closest('.pick');
      pick.classList.add('is-on');
      const t = pick.querySelector('.bypass-text');
      t.hidden = false; t.value = d.content;
    });
    if (missingAccs > 0) {
      toast(`⚠️ ${missingAccs} akun di bypass ini sudah dihapus dan tidak bisa dipulihkan. Simpan ulang untuk memperbarui.`, true);
    }
    recalcBypassDelay();
    openDialog('dlg-bypass', opener);
    state.bypassRef = firstChecked();
    if (!state.bypassRef) return;
    const guilds = await loadGuilds(state.bypassRef, 'bypass', true);
    if (q.guild_id && guilds.some(g => g.id === q.guild_id)) {
      const bg = $('bypass-guild'); if (bg) bg.value = q.guild_id;
      await loadChannels(state.bypassRef, q.guild_id, 'bypass', keep);
    }
  }
}

/* ───────── query list ───────── */
const countLabel = arr =>
  arr.length ? `${arr.length} query, ${arr.filter(q => q.status === 'active').length} berjalan` : 'Belum ada query';

function toggleBtn(id, on) {
  const b = $(id); if (!b) return;
  const type = id === 'btn-toggle-auto' ? 'auto' : 'bypass';
  if (bulkStartJobs[type].active) on = true;
  b.innerHTML = on ? `${icon('stop')}Stop semua` : `${icon('play')}Start semua`;
  b.className = `btn ${on ? 'btn-stop' : 'btn-start'}`;
}

const msgBlock = text => {
  const t = String(text ?? '');
  if (t.length > 140) {
    return `<details class="more"><summary>Lihat pesan (${t.length} karakter)</summary><p class="msg msg-full">${esc(t)}</p></details>`;
  }
  return `<p class="msg msg-short">${esc(t)}</p>`;
};

function cardHtml(q, n) {
  const bypass = q.query_type === 'bypass';
  const on = q.status === 'active';
  const needsAccount = q.can_start === false;
  const accs = Array.isArray(q.bypass_data) ? q.bypass_data : [];
  const cnt = accs.length;
  const per = bypass && cnt ? ` · ${Math.ceil(q.delay_min / cnt)}m/akun` : '';
  const title = esc(chn(q.channel_name) || '#channel');
  let body;
  if (bypass) {
    body = `<ul class="acc-msgs">${accs.map(d => {
      const a = state.accounts.find(x => x.id === d.account_id);
      return `<li class="acc-line"><span class="chip"><span>${esc(a ? a.label : 'Akun tidak dikenal')}</span></span>${msgBlock(d.content)}</li>`;
    }).join('')}</ul>`;
  } else {
    body = msgBlock(q.content);
  }
  let accChip;
  if (bypass) accChip = `${icon('users')}<span>${cnt} akun</span>`;
  else {
    const a = state.accounts.find(x => x.id === accs[0]?.account_id);
    accChip = `${icon('users')}<span>${a ? `<span data-user-content>${esc(a.label)}</span>` : 'Pilih akun pengganti'}</span>`;
  }
  return `<article class="qcard${on ? ' is-on' : ''}">
    <div class="qhead">
      <h3 class="qtitle">${title}</h3>
      <span class="pill ${on ? 'pill-on' : 'pill-off'}">${on ? 'Berjalan' : 'Berhenti'}</span>
    </div>
    ${body}
    ${removedMessagesHtml(q.removed_accounts)}
    ${needsAccount ? '<p class="hint">Akun belum cukup. Pilih akun pengganti lewat Edit.</p>' : ''}
    <div class="meta">
      <span class="chip ${bypass ? 'chip-bypass' : 'chip-auto'}">${bypass ? 'Bypass' : 'Auto'} #${n}</span>
      <span class="chip">${icon('clock')}<span>${q.delay_min}m${per}</span></span>
      <span class="chip">${accChip}</span>
    </div>
    <p class="cd js-count" data-active="${on ? 1 : 0}" data-next="${on ? nextOf(q) : ''}" data-last="${esc(q.last_run || '')}"></p>
    <div class="qfoot">
      <button type="button" class="btn ${on ? 'btn-stop' : 'btn-start'}" data-act="toggle" data-id="${q.id}" data-status="${esc(q.status)}" ${!on && needsAccount ? 'disabled title="Pilih akun pengganti lewat Edit"' : ''}>${icon(on ? 'stop' : 'play')}<span>${on ? 'Stop' : 'Start'}</span></button>
      <button type="button" class="btn" data-act="edit" data-id="${q.id}">${icon('edit')}<span>Edit</span></button>
      <button type="button" class="btn" data-act="clone" data-id="${q.id}">${icon('copy')}<span>Clone</span></button>
      <button type="button" class="btn btn-danger" data-act="delete" data-id="${q.id}" ${q.status==='active'?'disabled title="Stop query dulu sebelum menghapus"':''} >${icon('trash')}<span>Hapus</span></button>
    </div>
  </article>`;
}

function renderQueryFilter(auto) {
  const accounts = new Map();
  for (const query of auto) {
    const account = query.bypass_data?.[0];
    if (account?.account_id == null) continue;
    const id = String(account.account_id);
    if (!accounts.has(id)) {
      accounts.set(id, {id, label: account.label || `Akun ${id}`, count: 0});
    }
    accounts.get(id).count += 1;
  }

  if (!accounts.has(state.filterAcc)) state.filterAcc = 'all';
  const options = [{id: 'all', label: 'Semua akun', count: auto.length}, ...accounts.values()];
  setText('post-account-filter-label', accounts.get(state.filterAcc)?.label || 'Semua akun');
  $('post-account-filter-label').toggleAttribute('data-user-content', state.filterAcc !== 'all');
  if (!changed('post-account-options', [state.filterAcc, options])) return;

  $('post-account-filter-options').innerHTML = options.map(({id, label, count}) => `
    <button type="button" data-filter-acc="${esc(id)}" aria-pressed="${id === state.filterAcc}">
      <span ${id === 'all' ? '' : 'data-user-content'}>${esc(label)}</span><span class="post-account-count">${count}</span>
    </button>`).join('') + (accounts.size ? '' : '<p>Belum ada akun dengan Auto Post.</p>');
}

function renderQueries(list) {
  const auto   = list.filter(q => q.query_type === 'auto');
  const bypass = list.filter(q => q.query_type === 'bypass');
  const num = {};
  auto.forEach((q, i)   => { num[q.id] = i + 1; });
  bypass.forEach((q, i) => { num[q.id] = i + 1; });
  const eligibleAuto = auto.filter(q => q.can_start !== false);
  const eligibleBypass = bypass.filter(q => q.can_start !== false);
  state.isAutoAll = eligibleAuto.length > 0 && eligibleAuto.every(q => q.status === 'active');
  state.isBypassAll = eligibleBypass.length > 0 && eligibleBypass.every(q => q.status === 'active');
  setText('count-auto',   countLabel(auto));
  setText('count-bypass', countLabel(bypass));
  toggleBtn('btn-toggle-auto',   state.isAutoAll);
  toggleBtn('btn-toggle-bypass', state.isBypassAll);
  renderQueryFilter(auto);
  const filteredAuto = state.filterAcc && state.filterAcc !== 'all'
    ? auto.filter(q => String(q.bypass_data?.[0]?.account_id) === state.filterAcc)
    : auto;
  const autoBox = $('q-list-auto');
  if (autoBox) autoBox.innerHTML = filteredAuto.length
    ? filteredAuto.map(q => cardHtml(q, num[q.id])).join('')
    : auto.length
      ? '<p class="hint" style="padding:1rem">Tidak ada query untuk akun ini.</p>'
      : emptyBlock('Belum ada Auto Post', 'Buat post otomatis pertama. Pesan dikirim berkala ke channel yang kamu pilih.', 'new-post', 'Tambah Post', emptyBrandLogo);
  const bypassBox = $('q-list-bypass');
  if (bypassBox) bypassBox.innerHTML = bypass.length
    ? bypass.map(q => cardHtml(q, num[q.id])).join('')
    : state.loaded.accounts && state.accounts.length < 2
      ? emptyBlock(
          state.accounts.length ? 'Akun belum cukup' : 'Belum ada akun',
          'Bypass memerlukan minimal dua akun. Tambahkan akun dari menu Kelola Akun.',
          'go-accounts', 'Tambah Akun', emptyBrandLogo
        )
      : emptyBlock('Belum ada Bypass', 'Gabungkan minimal dua akun untuk posting bergiliran di satu channel.', 'new-bypass', 'Tambah Bypass', emptyBrandLogo);
}


async function loadQueries() {
  const boxes = [$('q-list-auto'), $('q-list-bypass')];
  if (!state.loaded.queries) boxes.forEach(b => { if (b) b.innerHTML = skeleton(2); });
  try {
    const list = await fetchQueries();
    state.loaded.queries = true;
    clearBg('queries');
    if (changed('queries', [list, state.accounts])) renderQueries(list);
    tickCountdown();
  } catch (e) {
    if (state.loaded.queries) return reportBg('queries', e.message);
    boxes.forEach(b => { if (b) b.innerHTML = errorBlock('Daftar query belum bisa dimuat.', e.message); });
  }
}

async function toggleQ(id, status, btn) {
  const isActive = status === 'active';
  if (!isActive) {
    const q = state.queries.find(x => x.id === id);
    if (!(await ask('Start query ini?', chn(q?.channel_name), 'Start', false))) return;
  }
  setBusy(btn, true);
  try {
    await api(`/queries/${id}`, { method: 'PATCH', body: JSON.stringify({ status: isActive ? 'stopped' : 'active' }) });
    toast(isActive ? 'Query dihentikan.' : 'Query dijalankan.');
    refreshNow();
  } catch (e) { toast(e.message, true); setBusy(btn, false); }
}

async function delQ(id) {
  const q = state.queries.find(x => x.id === id);
  if (!(await ask('Hapus query ini?', chn(q?.channel_name), 'Hapus'))) return;
  try { await api(`/queries/${id}`, { method: 'DELETE' }); toast('Query dihapus.'); refreshNow(); } catch(e) { toast(e.message || 'Gagal hapus query.', true); return; }
}

const bulkStartJobs = {auto:{active:false}, bypass:{active:false}};
const bulkStartPolls = {auto:null, bypass:null};
async function refreshBulkStart(type) {
  try {
    const previouslyActive = bulkStartJobs[type].active;
    const job = await api(`/queries/${type}/start-all`);
    bulkStartJobs[type] = job;
    const route = type === 'auto' ? 'posts' : 'bypass';
    const label = type === 'auto' ? 'Auto Post' : 'Bypass';
    if (currentRoute() === route && (previouslyActive || job.active)) await loadQueries();
    const progress = $(`${type}-start-progress`);
    progress.hidden = !job.active && (!job.total || (job.completed === job.total && !job.failed));
    if (!job.active && !progress.hidden) progress.textContent = `Antrean ${label} berhenti: ${job.completed}/${job.total} diproses · ${job.failed} gagal`;
    if (job.active) {
      progress.textContent = `Memulai ${label} ${job.completed}/${job.total} · jeda 10 detik antaraktivasi`;
      toggleBtn(`btn-toggle-${type}`, true);
      if (!bulkStartPolls[type]) bulkStartPolls[type] = setInterval(() => refreshBulkStart(type), 2000);
    } else {
      clearInterval(bulkStartPolls[type]);
      bulkStartPolls[type] = null;
      toggleBtn(`btn-toggle-${type}`, type === 'auto' ? state.isAutoAll : state.isBypassAll);
    }
  } catch { /* A later view refresh can recover the job state. */ }
}

const bulkActionsBusy = new Set();
async function toggleAll(type) {
  if (bulkActionsBusy.has(type)) return;
  bulkActionsBusy.add(type);
  try {
    const list = await fetchQueries();
    let targets = list.filter(q => q.query_type === type);
    if (!targets.length) return toast('Belum ada query di daftar ini.', true);
    await refreshBulkStart(type);
    const eligible = targets.filter(q => q.can_start !== false);
    const wasOn = bulkStartJobs[type].active || (eligible.length > 0 && eligible.every(q => q.status === 'active'));
    if (!wasOn) targets = eligible;
    if (!targets.length) return toast('Akun belum cukup. Pilih akun pengganti lewat Edit.', true);
    const next  = wasOn ? 'stopped' : 'active';
    const label = type === 'auto' ? 'Auto Post' : 'Bypass';
    if (!(await ask(
      `${wasOn ? 'Stop' : 'Start'} semua ${label}?`,
      `${targets.length} query akan ${wasOn ? 'dihentikan' : 'dijalankan'}.`,
      wasOn ? 'Stop' : 'Start', wasOn))) return;
    if (next === 'active') {
      await api(`/queries/${type}/start-all`, {method:'POST'});
      await refreshBulkStart(type);
      toast(`Antrean aktivasi ${label} dimulai.`);
      refreshNow();
      return;
    }
    await api(`/queries/${type}/start-all`, {method:'DELETE'});
    targets = (await fetchQueries()).filter(q => q.query_type === type);
    await refreshBulkStart(type);
    const results = await Promise.allSettled(
      targets.filter(q => q.status !== next)
        .map(q => api(`/queries/${q.id}`, { method: 'PATCH', body: JSON.stringify({ status: next }) }))
    );
    const failed = results.filter(r => r.status === 'rejected').length;
    if (failed) toast(`${failed} query gagal di${next === 'active' ? 'jalankan' : 'hentikan'}.`, true);
    else toast(`Semua ${label} ${next === 'active' ? 'dijalankan' : 'dihentikan'}.`);
    refreshNow();
  } catch (e) { toast(e.message, true); }
  finally { bulkActionsBusy.delete(type); }
}

async function cloneQ(id) {
  const q = state.queries.find(x => x.id === id);
  if (!q) return toast('Query tidak ditemukan, muat ulang daftar.', true);
  const p = {
    query_type: q.query_type, bypass_data: q.bypass_data || [],
    guild_id: q.guild_id || '', channel_id: q.channel_id,
    channel_name: q.channel_name, delay_min: q.delay_min,
    content: q.content || '',
    embed: q.embed || {},
    webhook_url: q.webhook_url || '',
  };
  try {
    await api('/queries', { method: 'POST', body: JSON.stringify(p) });
    toast('Query berhasil di-clone!');
    refreshNow();
  } catch (e) { toast(e.message, true); }
}

/* ───────── confirm dialog ───────── */
function ask(title, msg, okLabel = 'OK', danger = true) {
  return new Promise(resolve => {
    const d = $('dlg-confirm');
    $('confirm-title').textContent = title;
    $('confirm-msg').textContent = msg || '';
    const ok = $('confirm-ok');
    ok.textContent = okLabel;
    ok.className = `btn ${danger ? 'btn-stop' : 'btn-start'}`;
    const done = v => {
      d._cancel = null; ok.onclick = null;
      closeDialog('dlg-confirm'); resolve(v);
    };
    ok.onclick = () => done(true);
    $('confirm-no').onclick = () => done(false);
    d._cancel = () => done(false);
    openDialog('dlg-confirm', document.activeElement);
  });
}

/* ───────── logs ───────── */
function renderLogs() {
  const box = $('log-body');
  if (!box) return;
  const kw = state.logSearch.trim().toLowerCase();
  const rows = state.logs.filter(l =>
    (state.logFilter === 'ALL' || l.level === state.logFilter) &&
    (!kw || fixMsg(l.message).toLowerCase().includes(kw)));
  setText('log-count', `${rows.length} dari ${state.logs.length} log`);
  if (!rows.length) {
    box.innerHTML = state.logs.length
      ? emptyBlock('Tidak ada log yang cocok.', 'Coba ubah filter atau kata kunci.', '', '', emptyBrandLogo)
      : emptyBlock('Belum ada log.', 'Riwayat kiriman akan muncul setelah jadwal berjalan.', '', '', emptyBrandLogo);
    return;
  }
  box.innerHTML = `<ul class="loglist">${rows.map(logItem).join('')}</ul>`;
}

async function loadLogs() {
  const box = $('log-body');
  if (!state.loaded.logs && box) box.innerHTML = skeleton(1);
  try {
    const list = await api('/logs?limit=200');
    state.loaded.logs = true;
    clearBg('logs');
    if (changed('logs', list)) { state.logs = list; renderLogs(); }
  } catch (e) {
    if (state.loaded.logs) return reportBg('logs', e.message);
    if (box) box.innerHTML = errorBlock('Log belum bisa dimuat.', e.message);
  }
}

function exportLogs() {
  if (!state.logs.length) return toast('Belum ada log untuk diunduh.', true);
  const q = s => '"' + String(s ?? '').replace(/"/g, '""') + '"';
  const csv = ['time,level,message',
    ...state.logs.map(l => [fullTime(l.ts), l.level, fixMsg(l.message)].map(q).join(','))
  ].join('\n');
  const url = URL.createObjectURL(new Blob([csv], { type: 'text/csv' }));
  const a = document.createElement('a');
  a.href = url;
  a.download = 'lepost-logs.csv';
  document.body.append(a); a.click(); a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 5000);
}

$('filter-auto').addEventListener('keydown', event => {
  if (event.key !== 'Escape' || !$('filter-auto').open) return;
  event.preventDefault();
  $('filter-auto').open = false;
  $('post-account-filter-trigger').focus();
});

/* ───────── event delegation ───────── */
document.addEventListener('click', e => {
  const filter = $('filter-auto');
  const accountOption = e.target.closest('#post-account-filter-options [data-filter-acc]');
  if (accountOption) {
    state.filterAcc = accountOption.dataset.filterAcc;
    filter.open = false;
    $('post-account-filter-trigger').focus();
    renderQueries(state.queries || []);
    return;
  }
  if (filter.open && !filter.contains(e.target)) filter.open = false;
  const el = e.target.closest('[data-act]');
  if (!el || el.disabled) return;
  const id = Number(el.dataset.id);
  switch (el.dataset.act) {
    case 'logout':           ask('Kembali ke beranda?', 'Akun tetap masuk di perangkat ini. Gunakan Keluar sepenuhnya dari profil jika ingin keluar dari akun.', 'Kembali', false).then(ok => { if (ok) { localStorage.setItem('lepost_show_home', '1'); location.assign('/'); } }); return;
    case 'logout-full':      ask('Keluar sepenuhnya?', 'Sesi di browser ini akan dihapus. Kamu perlu masuk lagi untuk membuka dashboard.', 'Keluar', true).then(ok => { if (ok) logout(); }); return;
    case 'open-admin':       return openAdmin(el);
    case 'open-lic':         return openLicense(el);
    case 'copy-discord-id': return copyText(el.dataset.discordId);
    case 'revoke-premium':   return revokePremium(id, el.dataset.name);
    case 'save-user':        return saveUser(id, el);
    case 'del-user':         return delUser(id, el.dataset.name);
    case 'view-user-logs':   return viewUserLogs(id, el.dataset.name);
    case 'view-user-notes': return viewUserNotes(id, el.dataset.name);
    case 'toggle-user-edit': return toggleUserEdit(id);
    case 'suspend-user':     return suspendUser(id, el);
    case 'stop-queries':     return stopUserQueries(id);
    case 'refresh':          return refreshNow();
    case 'toggle':           return toggleQ(id, el.dataset.status, el);
    case 'edit':             return editQ(id);
    case 'clone':            { const q = state.queries.find(x => x.id === id); ask('Clone Query', q ? `Clone "${q.channel_name}"?` : 'Clone query ini?', 'Clone', false).then(ok => { if (ok) cloneQ(id); }); return; }
    case 'delete':           return delQ(id);
    case 'toggle-all':       return toggleAll(el.dataset.type);
    case 'new-post':         return openPost(el);
    case 'new-bypass':       return openBypass(el);
    case 'add-account':      return openDialog('dlg-add-acc', el);
    case 'go-accounts':
      if (!$('dlg-bypass')?.hidden) closeDialog('dlg-bypass');
      return navigate('accounts');
    case 'open-acc':         return openAccounts(el);
    case 'del-acc':          return hapusAkun(id);
    case 'edit-label':       return editLabel(id, el.dataset.label);
    case 'open-status': {
      const acc = state.accounts.find(a => a.id === parseInt(el.dataset.id));
      if (acc) openStatusDialog(acc);
      break;
    }
    case 'edit-token':       return openEditToken(id, el.dataset.label, el);
    case 'open-webhook':     return openWebhookDialog(id, el.dataset.label);
    case 'close-edit-token': return closeDialog('dlg-edit-token');
    case 'select-all':       return selectAllBypass();
    case 'export-csv':       return exportLogs();
    case 'close':            return closeDialog(el.dataset.dialog);
    case 'admin-stop-user':  return adminStopUserQueries(id, el.dataset.name);
    case 'ban-ip': banIP(); break;
    case 'admin-stop-all':   return adminStopAll();
    case 'export-users-csv': return exportUsersCSV();
    case 'clear-broadcast':  return clearBroadcast();
  }
});

/* ───────── intercept nav clicks (SPA) ───────── */
document.addEventListener('click', e => {
  const a = e.target.closest('a[data-tab]');
  if (!a) return;
  e.preventDefault();
  const tab = a.dataset.tab;
  if (TABS.includes(tab)) navigate(tab);
});

/* ───────── wiring form & nav ───────── */
$('form-broadcast')?.addEventListener('submit', submitBroadcast);
$('admin-section-select')?.addEventListener('change', event => setAdminTab(event.target.value));
document.querySelectorAll('[data-atab]').forEach(b =>
  b.addEventListener('click', () => setAdminTab(b.dataset.atab)));

// Admin user filters are applied server-side as the input changes.
let adminSearchTimer;
$('user-reset-filters')?.addEventListener('click', () => {
  clearTimeout(adminSearchTimer); $('user-search').value = ''; $('user-status-filter').value = ''; $('user-sort').value = 'id_desc'; loadAdminUsers(true);
});

$('user-search')?.addEventListener('input', () => {
  clearTimeout(adminSearchTimer);
  adminUserRequest++;
  adminSearchTimer = setTimeout(() => loadAdminUsers(true), 300);
});
$('user-search')?.addEventListener('keydown', event => {
  if (event.key === 'Enter') { event.preventDefault(); clearTimeout(adminSearchTimer); loadAdminUsers(true); }
});
for (const id of ['user-status-filter', 'user-sort']) $(id)?.addEventListener('change', () => {
  clearTimeout(adminSearchTimer); loadAdminUsers(true);
});
document.addEventListener('input', event => {
  if (!event.target.matches('.user-edit-form [data-f="acc"], .user-edit-form [data-f="ch"]')) return;
  const row = event.target.closest('[data-uid]'); row.querySelector('[data-user-preset]').value = '';
  row.querySelector('[data-plan-summary]').textContent = 'Paket khusus · periksa kuota dan fitur sebelum menyimpan.';
});
document.addEventListener('change', event => {
  if (!event.target.matches('.user-edit-form input[type="checkbox"]')) return;
  const row = event.target.closest('[data-uid]'); row.querySelector('[data-user-preset]').value = '';
  row.querySelector('[data-plan-summary]').textContent = 'Paket khusus · periksa kuota dan fitur sebelum menyimpan.';
});
$('blacklist-search')?.addEventListener('input', () =>
  filterAdminRows('blacklist-list', 'blacklist-search'));
$('form-post')?.addEventListener('submit', submitPost);
$('form-bypass')?.addEventListener('submit', submitBypass);
$('form-acc-dlg')?.addEventListener('submit', submitAccount);
setupTokenCheck();
setupAccountSearch();
$('form-edit-token')?.addEventListener('submit', submitEditToken);
$('form-edit-label')?.addEventListener('submit', submitEditLabel);
$('post-acc')?.addEventListener('change', e => loadGuilds(e.target.value, 'post'));
$('post-guild')?.addEventListener('change', e => loadChannels($('post-acc').value, e.target.value, 'post'));
$('bypass-guild')?.addEventListener('change', e => loadChannels(state.bypassRef, e.target.value, 'bypass'));
$('bypass-accounts')?.addEventListener('change', onBypassPick);
$('bypass-total-slowmode')?.addEventListener('input', recalcBypassDelay);
['post', 'bypass'].forEach(mode => {
  $(`${mode}-ch-search`)?.addEventListener('input', () => renderChannelOptions(mode));
  $(`${mode}-channel`)?.addEventListener('change', () => onPickChannel(mode));
});
$('log-seg')?.addEventListener('click', e => {
  const b = e.target.closest('button[data-l]');
  if (!b) return;
  state.logFilter = b.dataset.l;
  document.querySelectorAll('#log-seg button').forEach(x =>
    x.setAttribute('aria-pressed', String(x === b)));
  renderLogs();
});
$('log-q')?.addEventListener('input', e => { state.logSearch = e.target.value; renderLogs(); });

/* ───────── boot ───────── */
async function boot() {
  loadContact();
  if (!state.token) state.token = localStorage.getItem('token') || '';
  const vl = $('view-login');
  if (!state.token || localStorage.getItem('lepost_show_home') === '1') {
    const stillSignedIn = Boolean(state.token);
    if (stillSignedIn) {
      $('discord-login').textContent = 'Buka Dashboard';
    }
    if (vl) {
      vl.hidden = false;
      initLandingCountdown(vl);
    }
    document.documentElement.removeAttribute('data-lepost-app-entry');
    showLandingRoute();
    return;
  }
  if (vl) vl.hidden = true;
  document.documentElement.removeAttribute('data-lepost-app-entry');
  const app = $('app');
  if (app) app.hidden = false;
  if (!TABS.includes(location.pathname.replace(/^\//, ''))) history.replaceState(null, '', '/dashboard');
  // Keep all feature views hidden until account and package verification completes.
  const main = $('main');
  const route = currentRoute();
  document.querySelectorAll('[data-view]').forEach(section => { section.hidden = true; });
  if (main) {
    const loading = document.createElement('p');
    loading.id = 'session-loading';
    loading.className = 'hint';
    loading.setAttribute('role', 'status');
    loading.textContent = 'Memeriksa akun dan paket…';
    main.prepend(loading);
  }
  document.querySelectorAll('[data-tab]').forEach(link => {
    const active = link.dataset.tab === route;
    link.classList.toggle('active', active);
    if (active) link.setAttribute('aria-current', 'page'); else link.removeAttribute('aria-current');
  });
  if (route === 'admin') {
    const buttons = [...document.querySelectorAll('[data-atab]')];
    if (!buttons.some(button => button.dataset.atab === _activeAdminTab)) _activeAdminTab = 'users';
    buttons.forEach(button => button.setAttribute('aria-pressed', String(button.dataset.atab === _activeAdminTab)));
    buttons.forEach(button => { const section = $('atab-' + button.dataset.atab); if (section) section.hidden = button.dataset.atab !== _activeAdminTab; });
  }
  if (route === 'accounts') $('acc-list').innerHTML = skeleton(3);
  if (main) { main.inert = true; main.style.visibility = 'visible'; }
  try { state.me = await api('/me', { timeoutMs: 15000 }); }
  catch (error) {
    if (state.token && main) {
      main.inert = false;
      main.innerHTML = '<div class="notice" role="alert"><p class="notice-title">Halaman belum bisa dimuat</p><p class="notice-msg">' + esc(error.message) + '</p><button type="button" class="btn" onclick="location.reload()">Coba lagi</button></div>';
    }
    return;
  }
  if (main) main.inert = false;
  renderMe();
  if (!state.me.is_admin && state.me.allow_proxy === false) {
    $('acc-proxy').disabled = true;
    $('proxy-locked-note').hidden = false;
  }
  if (!state.me.is_admin) {
    if (state.me.is_suspended) {
      showTab('support');
      return;
    }
  }
  showTab(currentRoute());
  if (!tabLocked('accounts') && !['accounts', 'rpc'].includes(currentRoute())) loadAccounts();
  loadBroadcastBanner();
  state.refreshTimer   = setInterval(refreshCurrent, REFRESH_MS);
  state.countdownTimer = setInterval(tickCountdown, 1000);
  setInterval(() => api('/me').then(m => {
    const wasExpired = state.me?.expired;
    const previousLicense = state.me?.has_license;
    const previousBypass = state.me?.allow_bypass;
    const previousRpc = state.me?.allow_rpc;
    const previousReply = state.me?.allow_auto_reply;
    const previousAdmin = state.me?.is_admin;
    const wasSuspended = state.me?.is_suspended;
    state.me = m;
    renderMe();
    // Akun baru saja di-suspend saat user sedang aktif
    if (m.is_suspended) {
      clearInterval(state.refreshTimer);
      clearInterval(state.countdownTimer);
      if (!wasSuspended) showTab('support');
      return;
    }
    if (wasSuspended) { location.reload(); return; }
    if (m.has_license !== previousLicense || m.expired !== wasExpired ||
        m.allow_bypass !== previousBypass || m.allow_rpc !== previousRpc ||
        m.allow_auto_reply !== previousReply || m.is_admin !== previousAdmin) {
      showTab(currentRoute());
    }
  }).catch(() => {
    // api() sudah handle 401 dengan memanggil logout() langsung, abaikan error lain
  }), 15000);
  setInterval(loadBroadcastBanner, 15000);
}
async function startDiscord(link) {
  try {
    const response = await api(link ? '/auth/discord/link' : '/auth/discord/start', {method:'POST'});
    if (!response.url || !response.url.startsWith('https://discord.com/oauth2/authorize?')) throw new Error('Alamat Discord tidak valid.');
    const discordUrl = new URL(response.url);
    discordUrl.searchParams.delete('prompt');
    location.assign(discordUrl.href);
  } catch (error) { toast(error.message, true); }
}
$('discord-login')?.addEventListener('click', () => {
  if (state.token && localStorage.getItem('lepost_show_home') === '1') {
    localStorage.removeItem('lepost_show_home');
    location.assign('/dashboard');
  } else { startDiscord(false); }
});
$('discord-link')?.addEventListener('click', () => startDiscord(true));
async function startApp() {
  const params = new URLSearchParams(location.search);
  if (params.get('discord') === 'complete') {
    history.replaceState(null, '', '/dashboard');
    try {
      const response = await fetch('/api/auth/discord/complete', {method:'POST', headers:{'Content-Type':'application/json'}});
      if (!response.ok) throw new Error('Login Discord belum berhasil. Silakan coba lagi.');
      const result = await response.json();
      state.token = result.token;
      localStorage.setItem('token', result.token);
    } catch (err) { toast(err.message, true); }
  }
  boot();
}
startApp();

// === BLACKLIST IP ===
async function loadBlacklist() {
  const box = $('blacklist-list');
  if (!box) return;
  try {
    const data = await api('/admin/blacklist');
    if (!data.length) { box.innerHTML = '<p class="hint">Belum ada IP yang di-ban.</p>'; return; }
    box.innerHTML = data.map(r => `
      <div class="acc-item" data-search="${esc(r.ip)} ${esc(r.reason || '')}" style="display:flex;justify-content:space-between;align-items:center;gap:8px">
        <div>
          <strong>${esc(r.ip)}</strong>
          ${r.reason ? `<span class="hint" style="margin-left:8px">${esc(r.reason)}</span>` : ''}
          <span class="hint" style="margin-left:8px">${r.created_at ? r.created_at.slice(0,10) : ''}</span>
        </div>
        <button class="btn btn-sm btn-danger" onclick="unbanIP(${r.id}, '${esc(r.ip)}')">Unban</button>
      </div>
    `).join('');
    filterAdminRows('blacklist-list', 'blacklist-search');
  } catch(e) {
    box.innerHTML = '<p class="hint">Gagal memuat blacklist.</p>';
  }
}

async function unbanIP(id, ip) {
  if (!await ask('Unban IP ini?', ip, 'Unban')) return;
  try {
    await api('/admin/blacklist/' + id, { method: 'DELETE' });
    toast('IP ' + ip + ' berhasil di-unban.');
    loadBlacklist();
  } catch(e) {
    toast('Gagal unban: ' + e.message, true);
  }
}

async function banIP() {
  const ip = $('bl-ip').value.trim();
  const reason = $('bl-reason').value.trim();
  if (!ip) { toast('IP tidak boleh kosong', true); return; }
  try {
    await api('/admin/blacklist', { method: 'POST', body: JSON.stringify({ ip, reason }) });
    toast('IP ' + ip + ' berhasil di-ban.');
    $('bl-ip').value = '';
    $('bl-reason').value = '';
    loadBlacklist();
  } catch(e) {
    toast('Gagal ban: ' + e.message, true);
  }
}

/* ── Sidebar ── */
document.addEventListener('DOMContentLoaded', () => {
  const sidebar = $('sidebar');
  const trigger = $('sidebar-toggle-btn');
  const closeButton = $('sidebar-close-btn');
  const backdrop = $('sidebar-backdrop');
  const header = trigger.closest('.app-header');
  const main = $('main');

  function setSidebar(open, focusTarget) {
    sidebar.classList.toggle('open', open);
    backdrop.classList.toggle('open', open);
    trigger.setAttribute('aria-expanded', String(open));
    sidebar.inert = !open;
    header.inert = open;
    main.inert = open;
    document.body.classList.toggle('sidebar-lock', open);
    focusTarget.focus({preventScroll: true});
  }

  trigger.addEventListener('click', () => setSidebar(true, closeButton));
  closeButton.addEventListener('click', () => setSidebar(false, trigger));
  backdrop.addEventListener('click', () => setSidebar(false, trigger));
  sidebar.querySelectorAll('.sidebar-item').forEach(link => {
    link.addEventListener('click', () => setSidebar(false, main));
  });
  document.addEventListener('keydown', event => {
    if (sidebar.inert || event.defaultPrevented || topOverlay()) return;
    if (event.key === 'Escape') {
      event.preventDefault();
      setSidebar(false, trigger);
    }
    if (event.key === 'Tab') trapFocus(event, sidebar);
  });
});
/* ───────── Status Discord ───────── */
function openStatusDialog(acc) {
  $('status-acc-id').value = acc.id;
  $('dlg-status-sub').textContent = 'Pengaturan status untuk ' + acc.label + '.';
  document.querySelectorAll('#status-seg [data-s]').forEach(b => {
    b.setAttribute('aria-pressed', String(b.dataset.s === (acc.discord_status || 'online')));
  });
  $('status-emoji').value = acc.discord_custom_emoji || '';
  $('status-text').value = acc.discord_custom_text || '';
  $('status-keep-online').checked = !!(acc.keep_online);
  openDialog('dlg-status');
}

document.addEventListener('click', e => {
  const sb = e.target.closest('#status-seg [data-s]');
  if (sb) {
    document.querySelectorAll('#status-seg [data-s]').forEach(b => b.setAttribute('aria-pressed', 'false'));
    sb.setAttribute('aria-pressed', 'true');
  }
});

let _statusLastSave = 0;
const STATUS_COOLDOWN_MS = 5000; // 5 detik cooldown
$('btn-save-status') && ($('btn-save-status').onclick = async () => {
  const keepOnline = $('status-keep-online').checked;
  const now = Date.now();
  const sisa = STATUS_COOLDOWN_MS - (now - _statusLastSave);
  if (keepOnline && sisa > 0) {
    toast(`Tunggu ${Math.ceil(sisa/1000)} detik sebelum mengubah status lagi (menghindari rate limit Discord).`, true);
    return;
  }
  const aid = $('status-acc-id').value;
  const status = document.querySelector('#status-seg [aria-pressed="true"]')?.dataset.s || 'online';
  const customText = $('status-text').value.trim();
  const customEmoji = $('status-emoji').value.trim();
  const btn = $('btn-save-status');
  setBusy(btn, true);
  try {
    await api(`/accounts/${aid}/presence`, {
      method: 'PATCH',
      body: JSON.stringify({
        discord_status: status,
        discord_custom_text: customText,
        discord_custom_emoji: customEmoji,
        keep_online: keepOnline ? 1 : 0,
      })
    });
      const accIdx = state.accounts.findIndex(a => String(a.id) === String(aid));
      if (accIdx !== -1) Object.assign(state.accounts[accIdx], {discord_status: status, discord_custom_text: customText, discord_custom_emoji: customEmoji, keep_online: keepOnline ? 1 : 0});
    if (keepOnline) _statusLastSave = Date.now();
    renderAccountList();
    toast(keepOnline ? 'Status disimpan.' : '24/7 dimatikan. Setelan lokal disimpan; status Discord tidak diubah.');
    closeDialog('dlg-status');
  } catch (err) {
    toast(err.message, true);
  } finally {
    setBusy(btn, false);
  }
});

$('btn-reset-status')?.addEventListener('click', () => {
  document.querySelectorAll('#status-seg [data-s]').forEach(button => {
    button.setAttribute('aria-pressed', String(button.dataset.s === 'online'));
  });
  $('status-text').value = '';
  $('status-emoji').value = '';
  $('status-keep-online').checked = false;
  $('btn-save-status').click();
});

/* ───────── Bulk Webhook ───────── */
function openWebhookDialog(aid, label) {
  $('webhook-acc-id').value = aid;
  $('dlg-webhook-sub').textContent = 'Ganti webhook semua channel milik akun ' + label + '.';
  $('webhook-url-input').value = '';
  openDialog('dlg-webhook');
}

$('btn-save-webhook') && ($('btn-save-webhook').onclick = async () => {
  const aid = $('webhook-acc-id').value;
  const webhook_url = $('webhook-url-input').value.trim();
  const btn = $('btn-save-webhook');
  setBusy(btn, true);
  try {
    const res = await api(`/accounts/${aid}/webhook`, {
      method: 'PATCH',
      body: JSON.stringify({ webhook_url })
    });
    toast(`Webhook diperbarui. ${res.updated} channel diupdate.`);
    closeDialog('dlg-webhook');
  } catch (err) {
    toast(err.message, true);
  } finally {
    setBusy(btn, false);
  }
});

/* ───────── Custom RPC ───────── */
$('rpc-account')?.addEventListener('change', loadRpcPage);

async function loadRpcAccounts() {
  const select = $('rpc-account');
  const status = $('rpc-account-status');
  if (!state.loaded.accounts) {
    status.textContent = 'Memuat akun…';
    status.hidden = false;
  }
  if (!await loadAccounts()) {
    status.textContent = 'Akun belum bisa dimuat. Buka kembali Custom RPC untuk mencoba lagi.';
    status.hidden = false;
    return;
  }
  status.hidden = true;
  const selection = select.value;
  syncAccountPicker(select, state.accounts);
  if (!$('btn-save-rpc') || selection !== select.value) loadRpcPage();
}

function loadRpcPage() {
  const select = $('rpc-account');
  const content = $('rpc-content');
  if (!select || !content) return;
  const acc = state.accounts.find(a => String(a.id) === select.value);
  if (!acc) {
    content.innerHTML = state.loaded.accounts && !state.accounts.length
      ? emptyBlock('Belum ada akun', 'Tambahkan akun sebelum mengatur tampilan aktivitas.', 'go-accounts', 'Tambah Akun', emptyBrandLogo)
      : '';
    return;
  }
  let rpc = {};
  try { rpc = JSON.parse(acc.rpc_json || '{}'); } catch {}
  content.innerHTML = `
    <div class="acc-form">
      <h3>Pengaturan RPC untuk ${esc(acc.label)}</h3>
      <div class="field"><label class="label">Activity type</label>
        <select id="rpc-type" class="select">
          <option value="0" ${rpc.type==0?'selected':''}>Playing (Bermain)</option>
          <option value="1" ${rpc.type==1?'selected':''}>Streaming</option>
          <option value="2" ${rpc.type==2?'selected':''}>Listening</option>
          <option value="3" ${rpc.type==3?'selected':''}>Watching</option>
          <option value="5" ${rpc.type==5?'selected':''}>Competing</option>
        </select>
      </div>
      <div class="field"><label class="label">Activity name</label><input id="rpc-name" class="input" placeholder="Contoh: LePost" value="${esc(rpc.name||'')}"></div>
      <div class="field"><label class="label">Application ID</label><input id="rpc-appid" class="input" placeholder="Angka dari Developer Portal" value="${esc(rpc.app_id||'')}"></div>
      <div class="field"><label class="label">Details</label><input id="rpc-details" class="input" placeholder="Baris pertama" value="${esc(rpc.details||'')}"></div>
      <div class="field"><label class="label">State</label><input id="rpc-state" class="input" placeholder="Baris kedua" value="${esc(rpc.state||'')}"></div>
      <div class="field"><label class="label">Gambar besar (URL atau nama asset)</label><input id="rpc-large-img" class="input" placeholder="https://..." value="${esc(rpc.large_image||'')}"></div>
      <div class="field"><label class="label">Large tooltip</label><input id="rpc-large-text" class="input" placeholder="Teks saat gambar besar disorot" value="${esc(rpc.large_text||'')}"></div>
      <div class="field"><label class="label">Small image URL</label><input id="rpc-small-img" class="input" placeholder="https://..." value="${esc(rpc.small_image||'')}"></div>
      <div class="field"><label class="label">Small tooltip</label><input id="rpc-small-text" class="input" placeholder="Teks saat gambar kecil disorot" value="${esc(rpc.small_text||'')}"></div>
      <div class="field"><label class="label">Tombol 1 label</label><input id="rpc-btn1-label" class="input" placeholder="Contoh: Order sekarang" value="${esc(rpc.btn1_label||'')}"></div>
      <div class="field"><label class="label">Tombol 1 URL</label><input id="rpc-btn1-url" class="input" placeholder="https://..." value="${esc(rpc.btn1_url||'')}"></div>
      <div class="field"><label class="label">Tombol 2 label</label><input id="rpc-btn2-label" class="input" placeholder="Contoh: Gabung Discord" value="${esc(rpc.btn2_label||'')}"></div>
      <div class="field"><label class="label">Tombol 2 URL</label><input id="rpc-btn2-url" class="input" placeholder="https://..." value="${esc(rpc.btn2_url||'')}"></div>
      <div class="field">
        <label class="label" style="display:flex;align-items:center;gap:8px">
          <input type="checkbox" id="rpc-elapsed" ${rpc.elapsed?'checked':''}> Elapsed time (waktu berjalan)
        </label>
        <div id="rpc-elapsed-fields" style="margin-top:8px;flex-direction:column;gap:6px;display:${rpc.elapsed?'flex':'none'}">
          <div style="display:flex;align-items:center;gap:8px">
            <input id="rpc-elapsed-h" class="input" type="number" min="0" placeholder="0" value="${rpc.elapsed_h||0}" style="flex:1"> <span style="min-width:40px">jam</span>
          </div>
          <div style="display:flex;align-items:center;gap:8px">
            <input id="rpc-elapsed-m" class="input" type="number" min="0" max="59" placeholder="0" value="${rpc.elapsed_m||0}" style="flex:1"> <span style="min-width:40px">menit</span>
          </div>
          <div style="display:flex;align-items:center;gap:8px">
            <input id="rpc-elapsed-s" class="input" type="number" min="0" max="59" placeholder="0" value="${rpc.elapsed_s||0}" style="flex:1"> <span style="min-width:40px">detik</span>
          </div>
          <button type="button" class="btn btn-sm" style="width:fit-content" onclick="$('rpc-elapsed-h').value=0;$('rpc-elapsed-m').value=0;$('rpc-elapsed-s').value=0">&#x21BA; Reset ke 0</button>
          <p class="hint" style="margin:0">Isi waktu yang sudah berjalan saat ini, misalnya 2 jam. Tombol reset mengulang dari 00:00:00.</p>
        </div>
      </div>
      <div class="acc-form" style="margin-top:16px;border-top:1px solid rgba(255,255,255,0.08);padding-top:16px">
        <div style="display:flex;align-items:center;gap:10px;margin-bottom:12px">
          <b>Pratinjau</b>
          <span class="badge ${rpc.enabled?'badge-ok':'badge-bad'}">${rpc.enabled?'Aktif':'Nonaktif'}</span>
        </div>
        <div id="rpc-preview" style="background:#1e2029;border-radius:8px;padding:12px;display:flex;gap:12px;align-items:center">
          ${rpc.large_image?`<img src="${esc(rpc.large_image)}" style="width:60px;height:60px;border-radius:8px;object-fit:cover">` : '<div style="width:60px;height:60px;border-radius:8px;background:#2e3038"></div>'}
          <div>
            <p style="font-size:0.8em;color:#b0b4c1;margin:0">${rpc.type==1?'Streaming':rpc.type==2?'Listening to':rpc.type==3?'Watching':rpc.type==5?'Competing in':'Sedang bermain'}</p>
            <p style="margin:2px 0;font-weight:600">${esc(rpc.name||'Nama aktivitas')}</p>
            ${rpc.details?`<p style="font-size:0.85em;margin:0;color:#b0b4c1">${esc(rpc.details)}</p>`:''}
            ${rpc.state?`<p style="font-size:0.85em;margin:0;color:#b0b4c1">${esc(rpc.state)}</p>`:''}
          </div>
        </div>
      </div>
      <div style="display:flex;gap:8px;margin-top:16px"><button type="button" id="btn-save-rpc" class="btn btn-primary">Simpan dan aktifkan RPC</button><button type="button" id="btn-disable-rpc" class="btn btn-danger">Nonaktifkan</button></div>
      <p class="hint" style="margin-top:8px">Tombol RPC tidak terlihat di profilmu sendiri, hanya oleh orang lain. Gambar memerlukan dukungan dari Discord dan Application ID. Status online, idle, atau jangan ganggu diatur di menu Akun Discord, tombol Atur status.</p>
    </div>
  `;
  // Pratinjau realtime
  function updatePreview() {
    const type = parseInt($('rpc-type').value)||0;
    const name = $('rpc-name').value.trim()||'Nama aktivitas';
    const details = $('rpc-details').value.trim();
    const state = $('rpc-state').value.trim();
    const img = $('rpc-large-img').value.trim();
    const typeLabel = type==1?'Streaming':type==2?'Listening to':type==3?'Watching':type==5?'Competing in':'Sedang bermain';
    const preview = document.getElementById('rpc-preview');
    if (!preview) return;
    preview.innerHTML = `
      <div style="background:#1e2029;border-radius:8px;padding:12px;display:flex;gap:12px;align-items:center">
        ${img ? `<img src="${esc(img)}" style="width:60px;height:60px;border-radius:8px;object-fit:cover" onerror="this.style.display='none'">` : '<div style="width:60px;height:60px;border-radius:8px;background:#2e3038;flex-shrink:0"></div>'}
        <div>
          <p style="font-size:0.8em;color:#b0b4c1;margin:0">${typeLabel}</p>
          <p data-user-content style="margin:2px 0;font-weight:600">${esc(name)}</p>
          ${details ? `<p data-user-content style="font-size:0.85em;margin:0;color:#b0b4c1">${esc(details)}</p>` : ''}
          ${state ? `<p data-user-content style="font-size:0.85em;margin:0;color:#b0b4c1">${esc(state)}</p>` : ''}
        </div>
      </div>`;
  }
  const elapsedCb = $('rpc-elapsed');
  const elapsedFields = document.getElementById('rpc-elapsed-fields');
  if (elapsedCb && elapsedFields) {
    elapsedFields.style.display = elapsedCb.checked ? 'flex' : 'none';
    elapsedCb.addEventListener('change', () => {
      elapsedFields.style.display = elapsedCb.checked ? 'flex' : 'none';
    });
  }
  ['rpc-type','rpc-name','rpc-details','rpc-state','rpc-large-img'].forEach(id => {
    const el = $(id); if (el) el.addEventListener('input', updatePreview);
  });
  updatePreview();

  const btnDis = $('btn-disable-rpc');
  if (btnDis) btnDis.addEventListener('click', async () => {
    setBusy(btnDis, true);
    try {
      await api(`/accounts/${acc.id}/rpc`, { method: 'PATCH', body: JSON.stringify({ rpc_json: JSON.stringify({ ...rpc, enabled: false }) }) });
      toast('Pengaturan RPC dinonaktifkan. Status Discord belum terkonfirmasi.');
      await loadAccounts();
      if (select.value === String(acc.id)) loadRpcPage();
    } catch(err) { toast(err.message, true); }
    finally { setBusy(btnDis, false); }
  });
  $('btn-save-rpc').addEventListener('click', async () => {
    const btn = $('btn-save-rpc');
    const eh = parseInt($('rpc-elapsed-h').value)||0;
    const em = parseInt($('rpc-elapsed-m').value)||0;
    const es = parseInt($('rpc-elapsed-s').value)||0;
    const rpcData = {
      enabled: true,
      type: parseInt($('rpc-type').value)||0,
      name: $('rpc-name').value.trim(),
      app_id: $('rpc-appid').value.trim(),
      details: $('rpc-details').value.trim(),
      state: $('rpc-state').value.trim(),
      large_image: $('rpc-large-img').value.trim(),
      large_text: $('rpc-large-text').value.trim(),
      small_image: $('rpc-small-img').value.trim(),
      small_text: $('rpc-small-text').value.trim(),
      btn1_label: $('rpc-btn1-label').value.trim(),
      btn1_url: $('rpc-btn1-url').value.trim(),
      btn2_label: $('rpc-btn2-label').value.trim(),
      btn2_url: $('rpc-btn2-url').value.trim(),
      elapsed: $('rpc-elapsed').checked,
      elapsed_h: eh, elapsed_m: em, elapsed_s: es,
      elapsed_sec: eh*3600 + em*60 + es,
    };
    setBusy(btn, true);
    try {
      await api(`/accounts/${acc.id}/rpc`, {
        method: 'PATCH',
        body: JSON.stringify({ rpc_json: JSON.stringify(rpcData) })
      });
      toast('Pengaturan RPC disimpan. Status Discord belum terkonfirmasi.');
      await loadAccounts();
      if (select.value === String(acc.id)) loadRpcPage();
    } catch (err) {
      toast(err.message, true);
    } finally {
      setBusy(btn, false);
    }
  });
}

async function loadAutoReply() {
  const select = $('reply-account');
  try {
    const accounts = await api('/accounts');
    syncAccountPicker(select, accounts);
    await loadAutoReplySettings();
  } catch (e) { $('reply-status').textContent = e.message; }
}

let replyLoadId = 0;
async function loadAutoReplySettings() {
  const id = $('reply-account').value;
  const requestId = ++replyLoadId;
  $('reply-message').value = '';
  $('reply-cooldown').value = 300;
  $('reply-enabled').checked = false;
  $('reply-status').textContent = '';
  if (!id) return;
  try {
    const result = await api('/accounts/' + encodeURIComponent(id) + '/auto-reply');
    if (requestId !== replyLoadId) return;
    $('reply-message').value = result.message;
    $('reply-cooldown').value = result.cooldown_seconds;
    $('reply-enabled').checked = result.enabled;
  } catch (e) { if (requestId === replyLoadId) $('reply-status').textContent = e.message; }
}

async function saveAutoReply(event) {
  event.preventDefault();
  const id = $('reply-account').value;
  if (!id) return;
  const button = event.submitter;
  if (button) button.disabled = true;
  try {
    await api('/accounts/' + encodeURIComponent(id) + '/auto-reply', {
      method: 'PUT',
      body: JSON.stringify({enabled: $('reply-enabled').checked,
        message: $('reply-message').value, cooldown_seconds: Number($('reply-cooldown').value)})
    });
    $('reply-status').textContent = 'Pengaturan tersimpan. Status koneksi belum terkonfirmasi.';
  } catch (e) { $('reply-status').textContent = e.message; }
  finally { if (button) button.disabled = false; }
}

const landingMenu = document.querySelector('.land-menu');
if (landingMenu) {
  landingMenu.querySelectorAll('nav a').forEach(link => {
    link.addEventListener('click', () => { landingMenu.open = false; });
  });
  document.addEventListener('keydown', event => {
    if (event.key === 'Escape' && landingMenu.open) {
      landingMenu.open = false;
      landingMenu.querySelector('summary').focus();
    }
  });
  document.addEventListener('click', event => {
    if (landingMenu.open && !landingMenu.contains(event.target)) landingMenu.open = false;
  });
}



/* Small, state-driven disclosures scoped to the admin page. Native details remain
   usable without JavaScript; rapid taps always resolve to the latest request. */
(() => {
  const root = document.querySelector('[data-view="admin"]');
  if (!root) return;
  const initialized = new WeakSet();
  const finishers = new WeakMap();
  const reduced = window.matchMedia('(prefers-reduced-motion: reduce)');
  let sequence = 0;
  function prepare(details) {
    if (initialized.has(details)) return;
    initialized.add(details);
    const summary = details.querySelector(':scope > summary');
    if (!summary) return;
    const content = document.createElement('div');
    content.className = 'admin-disclosure-content';
    content.id = 'admin-disclosure-' + (++sequence);
    while (summary.nextSibling) content.append(summary.nextSibling);
    details.append(content);
    summary.setAttribute('aria-controls', content.id);
    let targetOpen = details.open;
    let animation = null;
    function indicate() {
      summary.setAttribute('aria-expanded', String(targetOpen));
      details.dataset.disclosureOpen = String(targetOpen);
    }
    function settle() {
      if (animation) { animation.cancel(); animation = null; }
      details.open = targetOpen;
      content.style.removeProperty('overflow');
      indicate();
    }
    indicate();
    finishers.set(details, settle);
    summary.addEventListener('click', event => {
      // Let clicks on any nested interactive controls keep their normal behavior.
      if (event.target.closest('a,button,input,select,textarea')) return;
      event.preventDefault();
      const start = details.open ? content.getBoundingClientRect().height : 0;
      if (animation) { animation.cancel(); animation = null; }
      targetOpen = !targetOpen;
      indicate();
      if (reduced.matches || !content.animate) { settle(); return; }
      details.open = true;
      content.style.overflow = 'hidden';
      const end = targetOpen ? content.scrollHeight : 0;
      const current = content.animate(
        [{height: start + 'px', opacity: start ? 1 : .75}, {height: end + 'px', opacity: targetOpen ? 1 : .75}],
        {duration:220, easing:'cubic-bezier(.2,.7,.2,1)', fill:'both'}
      );
      animation = current;
      current.onfinish = () => { if (animation === current) settle(); };
    });
    details.addEventListener('toggle', () => {
      if (!animation) { targetOpen = details.open; indicate(); }
    });
  }
  function scan() { root.querySelectorAll('details').forEach(prepare); }
  scan();
  reduced.addEventListener('change', () => {
    if (reduced.matches) root.querySelectorAll('details').forEach(details => finishers.get(details)?.());
  });
  new MutationObserver(scan).observe(root, {childList:true, subtree:true});
})();

window.addEventListener('lepost-language-change', () => { if (state.me && currentRoute() === 'dashboard') loadStats(); });
