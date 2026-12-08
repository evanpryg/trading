// STARLIGHT dashboard - vanilla single-page app (hash routes), no external code.
// All untrusted text (Telegram messages, chat titles, log lines) is inserted with textContent only.
(() => {
  'use strict';

  // ------------------------------------------------------------------ DOM helpers
  const $ = (sel, root = document) => root.querySelector(sel);
  const NS = 'http://www.w3.org/2000/svg';
  const PROPS = new Set(['checked', 'value', 'disabled', 'selected', 'indeterminate']);

  function setAttrs(el, attrs, isSvg) {
    if (!attrs) return;
    for (const [k, v] of Object.entries(attrs)) {
      if (v == null || v === false) continue;
      if (k === 'class') el.setAttribute('class', v);
      else if (k === 'text') el.textContent = v;
      else if (k.startsWith('on') && typeof v === 'function') el.addEventListener(k.slice(2), v);
      else if (k === 'dataset') Object.assign(el.dataset, v);
      else if (!isSvg && PROPS.has(k)) el[k] = v;
      else el.setAttribute(k, v === true ? '' : String(v));
    }
  }
  function append(el, kids) {
    for (const k of kids.flat(Infinity)) {
      if (k == null || k === false) continue;
      el.append(k instanceof Node ? k : String(k));
    }
    return el;
  }
  function h(tag, attrs, ...kids) { const el = document.createElement(tag); setAttrs(el, attrs, false); return append(el, kids); }
  function s(tag, attrs, ...kids) { const el = document.createElementNS(NS, tag); setAttrs(el, attrs, true); return append(el, kids); }
  function icon(d) { return s('svg', { viewBox: '0 0 24 24', 'aria-hidden': 'true' }, s('path', { d })); }

  // ------------------------------------------------------------------ formatting (id-ID, WIB)
  const LOCALE = 'id-ID';
  const DASH = '—';
  const MINUS = '−';
  const nfCache = new Map();
  const nf = (min, max) => {
    const key = `${min}:${max}`;
    if (!nfCache.has(key)) nfCache.set(key, new Intl.NumberFormat(LOCALE, { minimumFractionDigits: min, maximumFractionDigits: max }));
    return nfCache.get(key);
  };
  const isNum = (v) => typeof v === 'number' && Number.isFinite(v);
  const fmtInt = (v) => (isNum(v) ? nf(0, 0).format(v) : DASH);
  const fmtDec = (v, d = 2) => (isNum(v) ? nf(d, d).format(v) : DASH);
  const priceDecimals = (v) => { const a = Math.abs(v); return a >= 1000 ? 2 : a >= 1 ? 3 : a >= 0.01 ? 5 : 7; };
  const fmtPrice = (v) => (isNum(v) ? nf(priceDecimals(v), priceDecimals(v)).format(v) : DASH);
  const sign = (v) => (v > 0 ? '+' : v < 0 ? MINUS : '');
  const fmtSigned = (v, d = 2, suffix = '') => (isNum(v) ? `${sign(v)}${nf(d, d).format(Math.abs(v))}${suffix}` : DASH);
  const fmtRatioPct = (v, d = 1) => (isNum(v) ? `${nf(d, d).format(v * 100)}%` : DASH);
  const fmtPct = (v, d = 1) => (isNum(v) ? `${nf(d, d).format(v)}%` : DASH);
  const fmtCompact = (v) => (isNum(v) ? new Intl.NumberFormat(LOCALE, { notation: 'compact', maximumFractionDigits: 1 }).format(v) : DASH);

  let tz = 'Asia/Jakarta';
  try { new Intl.DateTimeFormat('en', { timeZone: tz }); } catch (e) { tz = 'UTC'; }
  const dtfTime = new Intl.DateTimeFormat(LOCALE, { timeZone: tz, hour: '2-digit', minute: '2-digit', hour12: false });
  const dtfTimeSec = new Intl.DateTimeFormat(LOCALE, { timeZone: tz, hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false });
  const dtfDay = new Intl.DateTimeFormat(LOCALE, { timeZone: tz, day: 'numeric', month: 'short' });
  const dtfIsoDay = new Intl.DateTimeFormat('en-CA', { timeZone: tz, year: 'numeric', month: '2-digit', day: '2-digit' });
  const toDate = (iso) => { if (!iso) return null; const d = new Date(iso); return Number.isNaN(d.getTime()) ? null : d; };
  const fmtTime = (iso) => { const d = toDate(iso); return d ? dtfTime.format(d) : DASH; };
  const fmtDayTime = (iso) => {
    const d = toDate(iso);
    if (!d) return DASH;
    const today = dtfIsoDay.format(new Date());
    return dtfIsoDay.format(d) === today ? `Hari ini ${dtfTime.format(d)}` : `${dtfDay.format(d)} ${dtfTime.format(d)}`;
  };
  const fmtAgo = (sec) => {
    if (!isNum(sec)) return DASH;
    if (sec < 60) return `${Math.round(sec)} dtk`;
    if (sec < 3600) return `${Math.floor(sec / 60)} mnt`;
    if (sec < 86400) return `${Math.floor(sec / 3600)} jam`;
    return `${Math.floor(sec / 86400)} hari`;
  };
  const ageOf = (iso) => { const d = toDate(iso); return d ? Math.max(0, (Date.now() - d.getTime()) / 1000) : null; };
  const fmtBytes = (b) => (!isNum(b) ? DASH : b < 1024 ? `${b} B` : b < 1048576 ? `${fmtDec(b / 1024, 1)} KB` : `${fmtDec(b / 1048576, 1)} MB`);
  const unit = (txt) => h('small', { text: txt });
  const dash = () => h('span', { class: 'muted', text: DASH });

  // ------------------------------------------------------------------ status vocabulary
  const WORKER_LABEL = { ok: 'Berjalan', warn: 'Perlu perhatian', error: 'Bermasalah', off: 'Nonaktif' };
  const STATE_LABEL = {
    not_configured: 'Belum dikonfigurasi', unreachable: 'Sumber tidak terjangkau', error: 'Error',
    degraded: 'Terganggu', ok: 'Normal',
  };
  function workerStatus(w) {
    if (!w.enabled || w.status === 'disabled') return ['off', 'Nonaktif'];
    if (w.status === 'crashloop') return ['error', 'Crash berulang'];
    if (w.status === 'crashed') return ['error', 'Crash'];
    if (w.status === 'stopped') return ['off', 'Berhenti'];
    if (w.status === 'starting') return ['warn', 'Memulai'];
    if (w.status === 'stopping') return ['warn', 'Menghentikan'];
    if (w.health === 'error') return ['error', 'Tidak merespons'];
    if (w.state && STATE_LABEL[w.state] && w.state !== 'ok') return ['warn', STATE_LABEL[w.state]];
    return [w.health || 'ok', WORKER_LABEL[w.health] || 'Berjalan'];
  }
  const statusMark = (kind, label) => h('span', { class: `status ${kind}`, text: label });

  const SIGNAL_STATUS = {
    new: ['', 'Baru'], valid: ['pos', 'Valid'], invalid: ['neg', 'Tidak valid'], duplicate: ['', 'Duplikat'],
    conflicting: ['warn', 'Konflik'], expired: ['', 'Kedaluwarsa'], active: ['info', 'Aktif'], closed: ['', 'Selesai'],
  };
  const signalPill = (st) => { const [k, l] = SIGNAL_STATUS[st] || ['', st]; return h('span', { class: `pill ${k}`, text: l }); };
  const PAPER_STATUS = { pending: 'Menunggu entry', open: 'Terbuka', closed: 'Ditutup', cancelled: 'Dibatalkan', expired: 'Kedaluwarsa' };
  const EXIT_REASON = { tp: 'Take profit', sl: 'Stop loss', sl_after_tp: 'SL setelah TP', expired: 'Kedaluwarsa', manual: 'Manual', not_filled: 'Tidak terisi' };
  const DIR = { long: 'Long', short: 'Short' };
  const CHAT_TYPE = { user: 'Pribadi', bot: 'Bot', group: 'Grup', supergroup: 'Supergrup', channel: 'Kanal' };

  // ------------------------------------------------------------------ state + API
  const state = {
    csrf: null, route: 'ringkasan', data: {}, lastOk: {}, loading: false,
    sysTab: 'modul', commTab: 'spam', selectedChats: new Set(),
    sig: { filters: { group: '', pair: '', status: '', date_from: '', date_to: '' }, offset: 0, limit: 100 },
    logFile: null, logLines: null, saved: {},
  };

  async function api(path, { method = 'GET', body } = {}) {
    const opts = { method, credentials: 'same-origin', headers: { Accept: 'application/json' } };
    if (method !== 'GET') {
      opts.headers['Content-Type'] = 'application/json';
      opts.headers['X-Starlight-CSRF'] = state.csrf || '';
      opts.body = JSON.stringify(body ?? {});
    }
    const res = await fetch(path, opts);
    if (res.status === 401) { location.replace('/login'); throw new Error('Sesi berakhir.'); }
    let data = null;
    try { data = await res.json(); } catch (e) { data = null; }
    if (!res.ok) {
      const detail = data && data.detail;
      const err = new Error(typeof detail === 'string' ? detail : Array.isArray(detail) ? 'Data yang dikirim tidak valid.' : `Permintaan gagal (${res.status}).`);
      err.status = res.status;
      throw err;
    }
    return data;
  }

  let toastTimer = null;
  function toast(msg, isErr = false) {
    const t = $('#toast');
    t.textContent = msg;
    t.className = `toast show${isErr ? ' err' : ''}`;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { t.className = 'toast'; }, isErr ? 6000 : 3500);
  }

  // A modal question. Resolves true when the user presses the OK button.
  function ask({ title, text, ok = 'Lanjutkan', danger = false, extra = null }) {
    const dlg = $('#dialog');
    $('#dialog-title').textContent = title;
    $('#dialog-text').textContent = text || '';
    $('#dialog-extra').replaceChildren(...(extra ? [extra] : []));
    const okBtn = $('#dialog-ok');
    okBtn.textContent = ok;
    okBtn.className = danger ? 'btn danger-fill' : 'btn primary';
    dlg.returnValue = '';
    return new Promise((resolve) => {
      dlg.addEventListener('close', () => resolve(dlg.returnValue === 'ok'), { once: true });
      dlg.showModal();
      $('#dialog-cancel').focus();
    });
  }

  // ------------------------------------------------------------------ charts (own SVG, no library)
  function niceTicks(min, max, count = 4) {
    if (!(max > min)) { max = min + (Math.abs(min) || 1); }
    const raw = (max - min) / count;
    const mag = 10 ** Math.floor(Math.log10(raw));
    const step = [1, 2, 2.5, 5, 10].map((m) => m * mag).find((x) => x >= raw) || 10 * mag;
    const lo = Math.floor(min / step) * step;
    let hi = Math.ceil(max / step) * step;
    if (hi <= max) hi += step;
    const out = [];
    for (let v = lo; v <= hi + step / 2; v += step) out.push(+v.toFixed(10));
    return out;
  }
  const xPicks = (n, max = 6) => {
    if (n <= max) return [...Array(n).keys()];
    const k = Math.ceil((n - 1) / (max - 1));
    const out = [];
    for (let i = 0; i < n; i += k) out.push(i);
    return out;
  };
  function tipFor(el) {
    let t = el.querySelector('.chart-tip');
    if (!t) { t = h('div', { class: 'chart-tip' }); el.append(t); }
    return t;
  }

  // One series over time. pts: [{label, v, tip}]
  function lineChart(el, pts, { height = 200, format = fmtInt, ref = null, refLabel = '', aria = '' } = {}) {
    el.replaceChildren();
    const w = Math.max(280, Math.round(el.clientWidth || 600));
    const padL = 64, padR = 12, padT = 12, padB = 26;
    const vals = pts.map((p) => p.v).filter(isNum);
    if (!vals.length) { el.append(h('div', { class: 'empty', text: 'Belum ada data untuk digambar.' })); return; }
    let lo = Math.min(...vals, isNum(ref) ? ref : Infinity);
    let hi = Math.max(...vals, isNum(ref) ? ref : -Infinity);
    if (lo === hi) { const pad = Math.abs(lo) * 0.02 || 1; lo -= pad; hi += pad; }
    const yt = niceTicks(lo, hi, 4);
    const n = pts.length;
    const x = (i) => padL + (n <= 1 ? (w - padL - padR) / 2 : (i * (w - padL - padR)) / (n - 1));
    const y = (v) => padT + (height - padT - padB) * (1 - (v - yt[0]) / (yt[yt.length - 1] - yt[0]));
    const svg = s('svg', { viewBox: `0 0 ${w} ${height}`, width: '100%', height, role: 'img', 'aria-label': aria });
    yt.forEach((t, i) => {
      svg.append(s('line', { class: i === 0 ? 'baseline' : 'gridline', x1: padL, x2: w - padR, y1: y(t), y2: y(t) }));
      svg.append(s('text', { x: padL - 8, y: y(t) + 4, 'text-anchor': 'end', text: format(t) }));
    });
    if (isNum(ref)) {
      svg.append(s('line', { class: 'zero', x1: padL, x2: w - padR, y1: y(ref), y2: y(ref) }));
      if (refLabel) svg.append(s('text', { x: w - padR, y: y(ref) - 6, 'text-anchor': 'end', text: refLabel }));
    }
    const d = pts.map((p, i) => `${i ? 'L' : 'M'}${x(i).toFixed(1)},${y(p.v).toFixed(1)}`).join('');
    svg.append(s('path', { class: 'area', d: `${d}L${x(n - 1).toFixed(1)},${y(yt[0])}L${x(0).toFixed(1)},${y(yt[0])}Z` }));
    svg.append(s('path', { class: 'series', d }));
    if (n === 1) svg.append(s('circle', { class: 'hover-dot', cx: x(0), cy: y(pts[0].v), r: 3 }));
    xPicks(n, Math.max(2, Math.min(6, Math.floor(w / 110)))).forEach((i, k, arr) => {
      const anchor = n === 1 ? 'middle' : i === 0 ? 'start' : (k === arr.length - 1 && i === n - 1) ? 'end' : 'middle';
      svg.append(s('text', { x: x(i), y: height - 6, 'text-anchor': anchor, text: pts[i].label }));
    });
    const rule = s('line', { class: 'hover-rule', y1: padT, y2: height - padB, opacity: 0 });
    const dot = s('circle', { class: 'hover-dot', r: 4, opacity: 0 });
    const hit = s('rect', { x: padL, y: 0, width: w - padL - padR, height, fill: 'transparent' });
    svg.append(rule, dot, hit);
    const tip = tipFor(el);
    hit.addEventListener('pointermove', (ev) => {
      const r = svg.getBoundingClientRect();
      const px = ((ev.clientX - r.left) / r.width) * w;
      const i = Math.max(0, Math.min(n - 1, Math.round(((px - padL) / (w - padL - padR)) * (n - 1))));
      rule.setAttribute('x1', x(i)); rule.setAttribute('x2', x(i)); rule.setAttribute('opacity', 0.5);
      dot.setAttribute('cx', x(i)); dot.setAttribute('cy', y(pts[i].v)); dot.setAttribute('opacity', 1);
      tip.replaceChildren(h('span', { text: pts[i].tip || pts[i].label }), format(pts[i].v));
      tip.classList.add('show');
      tip.style.left = `${Math.max(0, Math.min((x(i) / w) * r.width + 12, r.width - tip.offsetWidth - 4))}px`;
      tip.style.top = '0px';
    });
    hit.addEventListener('pointerleave', () => { tip.classList.remove('show'); rule.setAttribute('opacity', 0); dot.setAttribute('opacity', 0); });
    el.prepend(svg);
  }

  // Counts per period. items: [{label, v, hi, tip}]
  function barChart(el, items, { height = 190, aria = '' } = {}) {
    el.replaceChildren();
    const w = Math.max(280, Math.round(el.clientWidth || 600));
    const padL = 40, padR = 4, padT = 10, padB = 26;
    const max = Math.max(0, ...items.map((i) => i.v));
    const yt = niceTicks(0, Math.max(max, 4), 4);
    const n = items.length;
    const band = (w - padL - padR) / n;
    const bw = Math.max(2, Math.min(36, band * 0.62));
    const y = (v) => padT + (height - padT - padB) * (1 - v / yt[yt.length - 1]);
    const svg = s('svg', { viewBox: `0 0 ${w} ${height}`, width: '100%', height, role: 'img', 'aria-label': aria });
    yt.forEach((t, i) => {
      svg.append(s('line', { class: i === 0 ? 'baseline' : 'gridline', x1: padL, x2: w - padR, y1: y(t), y2: y(t) }));
      svg.append(s('text', { x: padL - 8, y: y(t) + 4, 'text-anchor': 'end', text: fmtInt(t) }));
    });
    const tip = tipFor(el);
    items.forEach((it, i) => {
      const bx = padL + i * band + (band - bw) / 2;
      if (it.v > 0) svg.append(s('rect', { class: `bar${it.hi ? ' hi' : ''}`, x: bx.toFixed(1), y: y(it.v).toFixed(1), width: bw.toFixed(1), height: (y(0) - y(it.v)).toFixed(1) }));
      const hit = s('rect', { x: padL + i * band, y: padT, width: band, height: height - padT - padB, fill: 'transparent' });
      hit.addEventListener('pointerenter', () => {
        tip.replaceChildren(h('span', { text: it.tip || it.label }), `${fmtInt(it.v)} pesan`);
        tip.classList.add('show');
        const r = svg.getBoundingClientRect();
        tip.style.left = `${Math.max(0, Math.min(((bx + bw) / w) * r.width + 6, r.width - tip.offsetWidth - 4))}px`;
        tip.style.top = '0px';
      });
      hit.addEventListener('pointerleave', () => tip.classList.remove('show'));
      svg.append(hit);
    });
    xPicks(n, Math.max(2, Math.min(7, Math.floor(w / 90)))).forEach((i) => {
      svg.append(s('text', { x: padL + i * band + band / 2, y: height - 6, 'text-anchor': 'middle', text: items[i].label }));
    });
    el.prepend(svg);
  }

  // A 60m price line for a market card: no axes, the scale stated underneath (low, high, span).
  function sparkline(el, closes) {
    el.replaceChildren();
    if (closes.length < 2) { el.append(h('div', { class: 'empty', text: 'Belum ada candle 60m.' })); return null; }
    const w = Math.max(200, Math.round(el.clientWidth || 260)), height = 56;
    const vals = closes.map((k) => k.c);
    const lo = Math.min(...vals), hi = Math.max(...vals);
    const span = hi - lo || 1;
    const x = (i) => (i * (w - 2)) / (vals.length - 1) + 1;
    const y = (v) => 4 + (height - 8) * (1 - (v - lo) / span);
    const d = vals.map((v, i) => `${i ? 'L' : 'M'}${x(i).toFixed(1)},${y(v).toFixed(1)}`).join('');
    el.append(s('svg', { viewBox: `0 0 ${w} ${height}`, width: '100%', height, role: 'img', 'aria-label': `Harga penutupan 60 menit, ${vals.length} candle` },
      s('path', { class: 'series', d })));
    return { lo, hi, hours: vals.length };
  }

  // ------------------------------------------------------------------ shared building blocks
  const panel = (cls, title, meta, ...body) => h('section', { class: `panel ${cls || ''}` },
    title || meta ? h('header', null, title ? h('h2', { text: title }) : h('span'), meta || null) : null, ...body);
  const empty = (text) => h('div', { class: 'empty', text });
  const kpi = (label, value, note, lead = false) => h('div', { class: 'kpi' },
    h('div', { class: 'kpi-label', text: label }),
    h('div', { class: `kpi-value${lead ? ' lead' : ''}` }, value),
    note != null ? h('div', { class: 'kpi-note' }, note) : null);
  const td = (label, content, cls) => h('td', { 'data-label': label, class: cls || null }, content);
  const kvList = (pairs) => h('dl', { class: 'kv' }, pairs.flatMap(([k, v]) => [h('dt', { text: k }), h('dd', null, v == null || v === '' ? dash() : v)]));
  function table(headers, rows, { cards = true } = {}) {
    return h('div', { class: 'table-wrap' }, h('table', { class: cards ? 'cards' : null },
      h('thead', null, h('tr', null, headers.map(([label, cls]) => h('th', { class: cls || null, scope: 'col', text: label })))),
      h('tbody', null, rows)));
  }
  const mono = (v) => h('span', { class: 'mono', text: String(v) });
  const signedSpan = (v, d = 2, suffix = '') => h('span', { class: isNum(v) && v < 0 ? 'neg' : null, text: fmtSigned(v, d, suffix) });

  function setTitle(title, sub, extra) {
    const h1 = $('#page-title');
    h1.replaceChildren(title, ...(extra ? [extra] : []));
    const p = $('#page-sub');
    p.replaceChildren(...(Array.isArray(sub) ? sub : [sub || '']));
    document.title = `${title} - STARLIGHT`;
  }

  // ------------------------------------------------------------------ A. overview
  function renderOverview(d) {
    const ws = d.workers || [];
    const enabled = ws.filter((w) => w.enabled);
    const running = enabled.filter((w) => w.status === 'running');
    const trouble = enabled.filter((w) => w.health === 'error' || w.health === 'warn');
    const finding = [];
    if (!ws.length || !running.length) finding.push(h('span', { class: 'warn-text', text: 'Belum ada worker yang melapor. Jalankan supervisor: python -m starlight_agent supervisor.' }));
    else if (!trouble.length) finding.push(`Semua ${running.length} worker aktif berjalan normal.`);
    else {
      const errs = trouble.filter((w) => w.health === 'error');
      const named = trouble.slice(0, 3).map((w) => `${w.name} (${workerStatus(w)[1].toLowerCase()})`).join(', ');
      finding.push(h('span', { class: errs.length ? 'neg-text' : 'warn-text', text: `${trouble.length} worker perlu perhatian: ` }),
        `${named}${trouble.length > 3 ? ` dan ${trouble.length - 3} lainnya` : ''}.`);
    }
    if (d.tasks.awaiting_confirmation) finding.push(` ${d.tasks.awaiting_confirmation} tindakan menunggu konfirmasi.`);
    setTitle('Ringkasan', finding);

    const kpis = h('div', { class: 'kpis' },
      kpi('Worker berjalan', [fmtInt(running.length), unit(`/ ${fmtInt(enabled.length)} aktif`)], trouble.length ? `${trouble.length} perlu perhatian` : 'semua normal', true),
      kpi('Task aktif', fmtInt(d.tasks.active), `${fmtInt(d.tasks.queued)} antri · ${fmtInt(d.tasks.running)} jalan`),
      kpi('Menunggu konfirmasi', fmtInt(d.tasks.awaiting_confirmation), d.tasks.awaiting_confirmation ? h('a', { href: '#/sistem', class: 'link-btn', text: 'Tinjau di Sistem', onclick: () => { state.sysTab = 'konfirmasi'; } }) : 'tidak ada'),
      kpi('Error 24 jam', h('span', { class: d.errors_24h ? 'neg' : null, text: fmtInt(d.errors_24h) }), `${fmtInt(d.tasks.failed_24h)} task gagal`),
      kpi('Sinyal hari ini', fmtInt(d.signals_today), 'sejak 00:00 WIB'));

    // the constellation: every worker, its heartbeat age against the 60 s stale limit
    const workerRows = ws.length ? ws.map((w) => {
      const [kind, label] = workerStatus(w);
      const age = w.heartbeat_age_sec;
      const fill = h('span', { class: `beat-fill${isNum(age) && age > 60 && w.status === 'running' ? ' late' : ''}` });
      fill.style.width = `${isNum(age) && w.status === 'running' ? Math.min(100, (age / 60) * 100) : 0}%`;
      const detail = w.info && (w.info.reason || w.info.error || w.info.url || w.info.username) || w.last_error || '';
      return h('div', { class: 'worker' },
        h('div', { class: 'worker-name' }, w.name, h('span', { class: 'sub', text: w.description || '' })),
        h('div', { class: 'worker-state' }, statusMark(kind, label), detail ? h('span', { class: 'sub', title: detail, text: detail }) : null),
        h('div', { class: 'beat', title: 'Umur heartbeat terhadap batas 60 detik' },
          h('div', { class: 'beat-track' }, fill),
          h('div', { class: 'beat-text' }, h('span', { text: w.status === 'running' ? `detak ${fmtAgo(age)} lalu` : (w.heartbeat_at ? `terakhir ${fmtDayTime(w.heartbeat_at)}` : 'belum pernah') }), h('span', { text: '60 dtk' }))),
        h('div', { class: 'worker-restarts' }, h('b', { text: fmtInt(w.restarts || 0) }), 'restart'));
    }) : [empty('Belum ada worker terdaftar.')];

    const st = d.stats || {};
    const meter = (label, v, { inverse = false, note = '' } = {}) => {
      if (!isNum(v)) return h('div', { class: 'meter' }, h('div', { class: 'meter-head' }, h('span', { text: label }), dash()));
      const crit = inverse ? v <= 20 : v >= 90, high = inverse ? v <= 35 : v >= 75;
      const fill = h('span', { class: `meter-fill${crit ? ' crit' : high ? ' high' : ''}` });
      fill.style.width = `${Math.max(0, Math.min(100, v))}%`;
      return h('div', { class: 'meter' },
        h('div', { class: 'meter-head' }, h('span', null, label, note ? h('span', { class: 'muted', text: ` · ${note}` }) : null), h('b', { text: fmtPct(v, 0) })),
        h('div', { class: 'meter-track' }, fill),
        h('div', { class: 'meter-ends' }, h('span', { text: '0%' }), h('span', { text: '100%' })));
    };
    const machine = panel('', 'Laptop', st.available ? h('span', { class: 'meta', text: `${fmtAgo(st.age_sec)} lalu` }) : null,
      st.available ? h('div', { class: 'meters' },
        meter('CPU', st.cpu), meter('RAM', st.ram), meter('Disk', st.disk),
        meter('Baterai', st.battery, { inverse: true, note: st.plugged === true ? 'mengisi' : st.plugged === false ? 'tanpa charger' : '' }),
      ) : empty('Belum ada data. Statistik ditulis oleh worker monitor.'));

    const tg = d.telegram || {};
    const connRow = (name, info, fallbackOff) => {
      let kind = 'off', label = fallbackOff || 'Berhenti', note = '';
      if (info && info.status === 'running') {
        const stt = info.state;
        if (stt && stt !== 'ok') { kind = stt === 'error' ? 'error' : 'warn'; label = STATE_LABEL[stt] || stt; }
        else if (isNum(info.heartbeat_age_sec) && info.heartbeat_age_sec > 60) { kind = 'error'; label = 'Tidak merespons'; }
        else { kind = 'ok'; label = 'Terhubung'; }
        note = (info.info && (info.info.username || info.info.reason || info.info.error)) || '';
      } else if (info && (info.status === 'crashed' || info.status === 'crashloop')) { kind = 'error'; label = 'Crash'; note = info.last_error || ''; }
      return h('div', { class: 'row' }, h('div', { class: 'grow' }, h('div', { class: 'strong', text: name }), note ? h('span', { class: 'muted truncate', title: note, text: note }) : null), statusMark(kind, label));
    };
    const conns = panel('', 'Koneksi', null, h('div', { class: 'rows' },
      connRow('Telegram bot', tg.bot), connRow('Telegram user-client', tg.user),
      h('div', { class: 'row' }, h('div', { class: 'grow' }, h('div', { class: 'strong', text: 'WhatsApp' }), h('span', { class: 'muted', text: 'Phase terpisah, nomor terpisah' })), statusMark('off', 'Belum diimplementasikan'))));

    const acts = d.activity || [];
    const levelMark = (lv) => lv === 'error' ? statusMark('error', 'Error') : lv === 'warning' ? statusMark('warn', 'Peringatan') : h('span', { class: 'muted', text: 'Info' });
    const activity = panel('s8', 'Aktivitas terbaru', h('a', { class: 'link-btn', href: '#/sistem', text: 'Semua log', onclick: () => { state.sysTab = 'log'; } }),
      acts.length ? table([['Waktu (WIB)'], ['Modul'], ['Pesan'], ['Level', 'n']], acts.slice(0, 6).map((a) => h('tr', null,
        td('Waktu', fmtDayTime(a.ts)), td('Modul', a.module), td('Pesan', h('span', { class: 'truncate', title: a.message, text: a.message }), 'id-cell'), td('Level', levelMark(a.level), 'n'))))
        : empty('Belum ada aktivitas tercatat.'));

    const rb = d.robot || {};
    let robotBody;
    if (!rb.available) robotBody = empty('Belum ada data. Status robot toko dibaca oleh worker monitor (read-only).');
    else {
      const stateTxt = String(rb.state || 'tidak diketahui');
      const low = stateTxt.toLowerCase();
      const kind = /ok|run|jalan|healthy|aktif/.test(low) ? 'ok' : /stale|warn|lambat/.test(low) ? 'warn' : /err|down|mati|crash|fail|stop/.test(low) ? 'error' : 'off';
      const fields = Object.entries(rb.fields || {}).slice(0, 7).map(([k, v]) => [k.replace(/_/g, ' '), typeof v === 'number' ? fmtDec(v, Number.isInteger(v) ? 0 : 2) : typeof v === 'boolean' ? (v ? 'ya' : 'tidak') : String(v ?? DASH)]);
      robotBody = [h('div', { class: 'row' }, h('div', { class: 'grow strong', text: 'Status' }), statusMark(kind, stateTxt)), kvList(fields),
        h('p', { class: 'panel-foot', text: `Dicek ${fmtAgo(rb.age_sec)} lalu oleh worker monitor, tanpa mengubah apa pun.` })];
    }
    const robot = panel('s4 column', 'Robot toko', h('span', { class: 'meta', text: 'read-only' }), robotBody);

    return [kpis,
      h('div', { class: 'grid stretch' },
        panel('s8', 'Worker', h('span', { class: 'meta', text: 'detak jantung tiap 10 dtk' }), h('div', { class: 'workers' }, workerRows)),
        h('div', { class: 'stack fill-last s4' }, machine, conns)),
      h('div', { class: 'grid stretch' }, activity, robot)];
  }

  // ------------------------------------------------------------------ B. communication
  function renderCommunication(d) {
    const st = d.stats || {};
    const enabledGroups = (d.groups || []).filter((g) => g.enabled).length;
    const sub = [`${fmtInt(st.last_7d)} pesan dalam 7 hari dari ${fmtInt(enabledGroups)} grup dipantau.`];
    if (d.spam.rows.length) sub.push(h('span', { class: 'warn-text', text: ` ${d.spam.rows.length} kandidat spam menunggu ditinjau.` }));
    if (d.telegram_user && d.telegram_user.state === 'not_configured') sub.push(h('span', { class: 'warn-text', text: ' Telegram user-client belum dikonfigurasi.' }));
    setTitle('Komunikasi', sub);

    const todayIso = dtfIsoDay.format(new Date());
    const chartEl = h('div', { class: 'chart' });
    const perDay = d.per_day || [];
    requestAnimationFrame(() => barChart(chartEl, perDay.map((p) => ({
      label: dtfDay.format(new Date(`${p.day}T12:00:00+07:00`)), v: p.count, hi: p.day === todayIso,
      tip: p.day === todayIso ? 'Hari ini' : dtfDay.format(new Date(`${p.day}T12:00:00+07:00`)),
    })), { height: 236, aria: `Pesan Telegram per hari selama ${perDay.length} hari` }));
    const total14 = perDay.reduce((a, p) => a + p.count, 0);

    const stats = panel('s4', 'Statistik pesan', null, kvList([
      ['Tersimpan', fmtInt(st.total)], ['24 jam terakhir', fmtInt(st.last_24h)], ['7 hari terakhir', fmtInt(st.last_7d)],
      ['Diedit', fmtInt(st.edited)], ['Dihapus di sumber', fmtInt(st.deleted)], ['Mengandung sinyal', fmtInt(st.with_signal)],
      ['Belum dicek parser', fmtInt(st.unchecked)], ['Chat tersimpan', fmtInt(st.chats)],
    ]), h('div', { class: 'rows' }, h('div', { class: 'row' }, h('div', { class: 'grow strong', text: 'WhatsApp' }), statusMark('off', 'Belum diimplementasikan'))));

    // monitored groups + add from the chat picker
    const picker = h('select', { class: 'input wide', 'aria-label': 'Pilih grup untuk dipantau' },
      h('option', { value: '', text: d.picker.length ? 'Pilih grup atau kanal...' : 'Tidak ada grup baru' }),
      d.picker.map((c) => h('option', { value: String(c.chat_id), text: `${c.title || c.username || c.chat_id} (${CHAT_TYPE[c.type] || c.type})` })));
    const addBtn = h('button', { class: 'btn small', type: 'button', disabled: !d.picker.length, text: 'Pantau' });
    addBtn.addEventListener('click', async () => {
      if (!picker.value) { toast('Pilih grup dulu.', true); return; }
      addBtn.disabled = true;
      try { await api('/api/groups', { method: 'POST', body: { chat_id: Number(picker.value), parse_signals: true } }); toast('Grup mulai dipantau.'); await load(true); }
      catch (e) { toast(e.message, true); } finally { addBtn.disabled = false; }
    });
    const groupSwitch = (g, field, label) => {
      const sw = h('input', { type: 'checkbox', class: 'switch', checked: !!g[field], 'aria-label': `${label} ${g.title || g.chat_id}` });
      sw.addEventListener('change', async () => {
        sw.disabled = true;
        try { await api(`/api/groups/${g.chat_id}`, { method: 'POST', body: { [field]: sw.checked } }); toast('Tersimpan.'); g[field] = sw.checked ? 1 : 0; }
        catch (e) { sw.checked = !sw.checked; toast(e.message, true); } finally { sw.disabled = false; }
      });
      return sw;
    };
    const groups = panel('s8', 'Grup dipantau', h('div', { class: 'title-actions' }, picker, addBtn),
      d.groups.length ? table([['Grup'], ['Pesan 7 hari', 'n'], ['Sinyal', 'n'], ['Dipantau', 'n'], ['Parse sinyal', 'n']],
        d.groups.map((g) => h('tr', null,
          td('Grup', [h('span', { class: 'strong', text: g.title || String(g.chat_id) }), h('span', { class: 'sub' }, mono(g.chat_id), g.type ? ` · ${CHAT_TYPE[g.type] || g.type}` : '')], 'id-cell'),
          td('Pesan 7 hari', fmtInt(g.messages_7d), 'n'), td('Sinyal', fmtInt(g.signals_total), 'n'),
          td('Dipantau', groupSwitch(g, 'enabled', 'Pantau'), 'n'), td('Parse sinyal', groupSwitch(g, 'parse_signals', 'Parse sinyal'), 'n'))))
        : empty('Belum ada grup yang dipantau. Pilih grup dari daftar chat di atas.'));

    const top = d.top_groups || [];
    const maxTop = Math.max(1, ...top.map((t) => t.messages_7d));
    const topList = top.length ? h('ol', { class: 'rows' }, top.map((t, i) => {
      const bar = h('span', { class: 'meter-fill' });
      bar.style.width = `${(t.messages_7d / maxTop) * 100}%`;
      if (i === 0) bar.classList.add('top');
      return h('li', { class: 'row' }, h('div', { class: 'grow' },
        h('div', { class: 'meter-head' }, h('span', { class: 'truncate', title: t.title, text: t.title }), h('b', { text: fmtInt(t.messages_7d) })),
        h('div', { class: 'meter-track' }, bar)));
    })) : empty('Belum ada pesan dari grup dipantau dalam 7 hari.');

    return [
      h('div', { class: 'grid' },
        panel('s8', 'Pesan per hari', h('span', { class: 'meta', text: `14 hari, WIB · ${fmtInt(total14)} pesan` }), chartEl),
        stats),
      h('div', { class: 'grid' }, groups, panel('s4', 'Grup teraktif', h('span', { class: 'meta', text: '7 hari' }), topList)),
      renderChatManagement(d),
    ];
  }

  function renderChatManagement(d) {
    const tab = state.commTab;
    const rows = tab === 'spam' ? d.spam.rows : d.inactive.rows;
    const visible = new Set(rows.map((r) => r.chat_id));
    for (const id of [...state.selectedChats]) if (!visible.has(id)) state.selectedChats.delete(id);
    const tabs = h('div', { class: 'tabs', role: 'tablist' },
      [['spam', 'Kandidat spam', d.spam.rows.length], ['inactive', 'Tidak aktif', d.inactive.rows.length]].map(([k, label, n]) =>
        h('button', { type: 'button', role: 'tab', 'aria-selected': String(tab === k), onclick: () => { state.commTab = k; state.selectedChats.clear(); rerender(); } }, label, h('span', { class: 'count', text: fmtInt(n) }))));
    const allBox = h('input', { type: 'checkbox', class: 'check', 'aria-label': 'Pilih semua', checked: rows.length > 0 && rows.every((r) => state.selectedChats.has(r.chat_id)) });
    const countEl = h('span', { class: 'muted' });
    const reqBtn = h('button', { class: 'btn danger', type: 'button' }, 'Minta hapus');
    const refreshSel = () => {
      const n = state.selectedChats.size;
      countEl.textContent = n ? `${fmtInt(n)} chat dipilih` : 'Belum ada chat dipilih';
      reqBtn.disabled = !n || !d.delete_available;
      reqBtn.textContent = n ? `Minta hapus ${fmtInt(n)} chat` : 'Minta hapus';
    };
    allBox.addEventListener('change', () => { rows.forEach((r) => (allBox.checked ? state.selectedChats.add(r.chat_id) : state.selectedChats.delete(r.chat_id))); rerender(); });
    const head = tab === 'spam'
      ? [[allBox, ''], ['Chat'], ['Jenis'], ['Skor spam', 'n'], ['Alasan'], ['Pesan terakhir (WIB)', 'n']]
      : [[allBox, ''], ['Chat'], ['Jenis'], ['Belum dibaca', 'n'], ['Kategori'], ['Pesan terakhir (WIB)', 'n']];
    const body = rows.map((r) => {
      const box = h('input', { type: 'checkbox', class: 'check', checked: state.selectedChats.has(r.chat_id), 'aria-label': `Pilih ${r.title || r.chat_id}` });
      box.addEventListener('change', () => { box.checked ? state.selectedChats.add(r.chat_id) : state.selectedChats.delete(r.chat_id); refreshSel(); allBox.checked = rows.every((x) => state.selectedChats.has(x.chat_id)); });
      const name = [h('span', { class: 'strong', text: r.title || r.username || String(r.chat_id) }), h('span', { class: 'sub' }, mono(r.chat_id), r.username ? ` · @${r.username}` : '')];
      return h('tr', null,
        td('Pilih', box), td('Chat', name, 'id-cell'), td('Jenis', CHAT_TYPE[r.type] || r.type),
        tab === 'spam' ? td('Skor spam', fmtDec(r.spam_score, 2), 'n') : td('Belum dibaca', fmtInt(r.unread_count), 'n'),
        tab === 'spam' ? td('Alasan', (r.spam_reasons || []).length ? h('span', { class: 'truncate', title: r.spam_reasons.join(', '), text: r.spam_reasons.join(', ') }) : dash())
          : td('Kategori', r.category || DASH),
        td('Pesan terakhir', r.last_message_at ? fmtDayTime(r.last_message_at) : 'tidak pernah', 'n'));
    });
    const headers = head.map(([label, cls]) => (label instanceof Node ? [label, cls] : [label, cls]));
    const thead = h('thead', null, h('tr', null, headers.map(([label, cls]) => h('th', { class: cls || null, scope: 'col' }, label))));
    reqBtn.addEventListener('click', () => requestDelete([...state.selectedChats], rows));
    refreshSel();

    const pend = d.pending_confirmations || [];
    const pendingBlock = pend.length ? h('div', { class: 'notice' }, h('div', { class: 'grow' },
      h('div', { class: 'strong', text: `${pend.length} permintaan hapus menunggu konfirmasi` }),
      h('div', { class: 'rows' }, pend.map((c) => h('div', { class: 'row' },
        h('div', { class: 'grow', text: `${c.summary} (berlaku sampai ${fmtTime(c.expires_at)} WIB)` }),
        h('button', { class: 'btn small danger', type: 'button', text: 'Konfirmasi hapus', onclick: () => confirmToken(c.token, c.summary) }),
        h('button', { class: 'btn small', type: 'button', text: 'Tolak', onclick: () => rejectToken(c.token) })))))) : null;

    const disabledNote = !d.delete_available ? h('div', { class: 'notice info', text: 'Penghapusan chat belum tersedia: perintah telegram.delete_chats belum terdaftar (modul Telegram belum aktif). Daftar tetap bisa ditinjau.' }) : null;
    const threshold = tab === 'spam' ? `skor >= ${fmtDec(d.spam.threshold, 2)}` : `tidak ada pesan > ${fmtInt(d.inactive.days)} hari`;
    return panel('', 'Manajemen chat', h('span', { class: 'meta', text: threshold }),
      disabledNote, pendingBlock, tabs,
      rows.length ? h('div', { class: 'table-wrap' }, h('table', { class: 'cards' }, thead, h('tbody', null, body)))
        : empty(tab === 'spam' ? 'Tidak ada kandidat spam. Bagus.' : 'Tidak ada chat yang tidak aktif.'),
      h('div', { class: 'filters', 'data-pad': '' }, countEl, h('span', { class: 'spacer' }), reqBtn));
  }

  async function requestDelete(ids, rows) {
    if (!ids.length) return;
    const names = rows.filter((r) => ids.includes(r.chat_id)).slice(0, 6).map((r) => r.title || r.username || r.chat_id).join(', ');
    const first = await ask({
      title: `Minta penghapusan ${ids.length} chat?`,
      text: `${names}${ids.length > 6 ? ', ...' : ''}\n\nLangkah ini hanya membuat permintaan. Penghapusan baru berjalan setelah Anda mengonfirmasi di langkah berikutnya.`,
      ok: 'Buat permintaan',
    });
    if (!first) return;
    let res;
    try { res = await api('/api/chats/delete-request', { method: 'POST', body: { chat_ids: ids } }); }
    catch (e) { toast(e.message, true); return; }
    state.selectedChats.clear();
    if (res.status === 'awaiting_confirmation' && res.token) {
      const summary = (res.confirmation && res.confirmation.summary) || `Hapus ${ids.length} chat`;
      await confirmToken(res.token, summary);
    } else {
      toast('Permintaan dikirim.');
      await load(true);
    }
  }

  async function confirmToken(token, summary) {
    const ok = await ask({
      title: 'Konfirmasi: tidak bisa dibatalkan',
      text: summary,
      extra: h('div', { class: 'notice neg', text: 'Chat yang dihapus tidak bisa dikembalikan. Kode konfirmasi berlaku 10 menit; jika ditutup, permintaan tetap menunggu dan bisa ditolak nanti.' }),
      ok: 'Ya, jalankan', danger: true,
    });
    if (!ok) { toast('Belum dikonfirmasi. Permintaan masih menunggu.'); await load(true); return; }
    try { const r = await api(`/api/confirmations/${encodeURIComponent(token)}/confirm`, { method: 'POST' }); toast(r.message || 'Dikonfirmasi.'); }
    catch (e) { toast(e.message, true); }
    await load(true);
  }
  async function rejectToken(token) {
    try { const r = await api(`/api/confirmations/${encodeURIComponent(token)}/reject`, { method: 'POST' }); toast(r.message || 'Dibatalkan.'); }
    catch (e) { toast(e.message, true); }
    await load(true);
  }

  // ------------------------------------------------------------------ C. signals
  function sigQuery() {
    const f = state.sig.filters;
    const p = new URLSearchParams();
    for (const [k, v] of Object.entries(f)) if (v !== '' && v != null) p.set(k, v);
    p.set('limit', state.sig.limit); p.set('offset', state.sig.offset);
    return `/api/signals?${p}`;
  }
  const entryText = (r) => (isNum(r.entry_low) && isNum(r.entry_high) && r.entry_low !== r.entry_high
    ? `${fmtPrice(r.entry_low)} – ${fmtPrice(r.entry_high)}` : fmtPrice(isNum(r.entry_low) ? r.entry_low : r.entry_high));

  function renderSignals(d) {
    const c = d.status_counts || {};
    const f = state.sig.filters;
    const sub = [`${fmtInt(d.total)} sinyal sesuai filter. `, `${fmtInt(c.valid)} valid, ${fmtInt(c.invalid)} tidak valid`];
    if (c.conflicting) sub.push(h('span', { class: 'warn-text', text: `, ${fmtInt(c.conflicting)} konflik` }));
    sub.push('.');
    setTitle('Sinyal', sub);

    const onFilter = (key) => (ev) => { f[key] = ev.target.value.trim(); state.sig.offset = 0; load(true); };
    const groupSel = h('select', { class: 'input wide', id: 'f-group', onchange: onFilter('group') },
      h('option', { value: '', text: 'Semua grup' }),
      (d.groups || []).map((g) => h('option', { value: String(g.chat_id), selected: String(g.chat_id) === f.group, text: `${g.title || g.chat_id} (${fmtInt(g.n)})` })));
    const pairIn = h('input', { class: 'input', id: 'f-pair', placeholder: 'mis. BTC', value: f.pair, maxlength: 20, autocomplete: 'off' });
    let pairTimer = null;
    pairIn.addEventListener('input', () => { clearTimeout(pairTimer); pairTimer = setTimeout(() => { f.pair = pairIn.value.trim(); state.sig.offset = 0; load(true, { keepFocus: 'f-pair' }); }, 350); });
    const from = h('input', { class: 'input', id: 'f-from', type: 'date', value: f.date_from, onchange: onFilter('date_from') });
    const to = h('input', { class: 'input', id: 'f-to', type: 'date', value: f.date_to, onchange: onFilter('date_to') });
    const reset = h('button', { class: 'btn small ghost', type: 'button', text: 'Reset filter', onclick: () => { Object.keys(f).forEach((k) => { f[k] = ''; }); state.sig.offset = 0; load(true); } });
    const filters = h('div', { class: 'filters' },
      h('div', { class: 'field' }, h('label', { for: 'f-group', text: 'Grup' }), groupSel),
      h('div', { class: 'field' }, h('label', { for: 'f-pair', text: 'Pair / aset' }), pairIn),
      h('div', { class: 'field' }, h('label', { for: 'f-from', text: 'Dari (WIB)' }), from),
      h('div', { class: 'field' }, h('label', { for: 'f-to', text: 'Sampai (WIB)' }), to),
      h('span', { class: 'spacer' }), reset);

    const tabs = h('div', { class: 'tabs', role: 'tablist', 'aria-label': 'Status sinyal' },
      [['', 'Semua', d.all_count], ...d.statuses.map((st) => [st, SIGNAL_STATUS[st][1], c[st]])].map(([k, label, n]) =>
        h('button', { type: 'button', role: 'tab', 'aria-selected': String(f.status === k), onclick: () => { f.status = k; state.sig.offset = 0; load(true); } }, label, h('span', { class: 'count', text: fmtInt(n || 0) }))));

    const rows = d.rows.map((r) => {
      const tps = (r.take_profits || []).filter(isNum);
      const paper = r.paper_status ? (isNum(r.paper_net_pnl) ? signedSpan(r.paper_net_pnl, 2) : h('span', { text: PAPER_STATUS[r.paper_status] || r.paper_status })) : dash();
      const tr = h('tr', { class: 'clickable', tabindex: '0', 'aria-label': `Detail sinyal ${r.pair} ${r.direction}` },
        td('Waktu', fmtDayTime(r.received_at), 'n'),
        td('Pair', [h('span', { class: 'strong', text: r.pair }), ' ', h('span', { class: 'soft', text: DIR[r.direction] || r.direction }),
          h('span', { class: 'sub truncate', title: r.source_title || '', text: r.source_title || String(r.source_chat_id) })], 'id-cell'),
        td('Entry', entryText(r), 'n'), td('Stop loss', fmtPrice(r.stop_loss), 'n'),
        td('Take profit', tps.length ? `${fmtPrice(tps[0])}${tps.length > 1 ? ` +${tps.length - 1}` : ''}` : DASH, 'n'),
        td('Leverage', isNum(r.leverage) ? `${fmtDec(r.leverage, 0)}x` : DASH, 'n'),
        td('Keyakinan', fmtRatioPct(r.confidence, 0), 'n'),
        td('Paper (USDT)', paper, 'n'),
        td('Status', signalPill(r.status), 'n'));
      const open = () => openSignal(r.id);
      tr.addEventListener('click', open);
      tr.addEventListener('keydown', (ev) => { if (ev.key === 'Enter' || ev.key === ' ') { ev.preventDefault(); open(); } });
      return tr;
    });
    const start = d.total ? d.offset + 1 : 0, end = d.offset + d.rows.length;
    const pager = h('div', { class: 'filters' },
      h('span', { class: 'muted', text: `${fmtInt(start)}–${fmtInt(end)} dari ${fmtInt(d.total)}` }), h('span', { class: 'spacer' }),
      h('button', { class: 'btn small', type: 'button', text: 'Sebelumnya', disabled: d.offset === 0, onclick: () => { state.sig.offset = Math.max(0, d.offset - d.limit); load(true); } }),
      h('button', { class: 'btn small', type: 'button', text: 'Berikutnya', disabled: end >= d.total, onclick: () => { state.sig.offset = d.offset + d.limit; load(true); } }));
    return [filters, panel('', null, null, tabs,
      rows.length ? table([['Waktu (WIB)', 'n'], ['Pair · grup'], ['Entry', 'n'], ['Stop loss', 'n'], ['Take profit', 'n'], ['Lev.', 'n'], ['Keyakinan', 'n'], ['Paper (USDT)', 'n'], ['Status', 'n']], rows)
        : empty(d.all_count || f.group || f.pair || f.date_from || f.date_to ? 'Tidak ada sinyal yang cocok dengan filter ini.' : 'Belum ada sinyal. Sinyal muncul setelah grup dipantau dan worker signals berjalan.'),
      d.total > d.limit || d.offset ? pager : null)];
  }

  async function openSignal(id) {
    const dlg = $('#drawer');
    const body = $('#drawer-body');
    $('#drawer-title').textContent = `Sinyal #${id}`;
    body.replaceChildren(h('span', { class: 'skeleton' }));
    if (!dlg.open) dlg.showModal();
    let d;
    try { d = await api(`/api/signals/${id}`); }
    catch (e) { body.replaceChildren(h('div', { class: 'block-error', text: `Gagal memuat sinyal: ${e.message}` })); return; }
    $('#drawer-title').replaceChildren(`${d.pair} ${DIR[d.direction] || d.direction} `, h('span', { class: 'muted', text: `#${d.id}` }));
    const tps = (d.take_profits || []);
    const link = (b) => h('button', { class: 'link-btn', type: 'button', onclick: () => openSignal(b.id) },
      `#${b.id} ${b.pair} ${DIR[b.direction] || b.direction} · ${fmtDayTime(b.received_at)} · ${(SIGNAL_STATUS[b.status] || ['', b.status])[1]}`);
    const sm = d.source_message;
    const srcNotes = [];
    if (sm && sm.is_deleted) srcNotes.push(h('div', { class: 'notice', text: `Pesan sumber dihapus ${sm.deleted_at ? fmtDayTime(sm.deleted_at) : ''}. Sinyal tetap disimpan.` }));
    if (sm && sm.edit_date) srcNotes.push(h('div', { class: 'notice info', text: `Pesan sumber diedit ${fmtDayTime(sm.edit_date)}; sinyal diparse ulang.` }));
    const errs = d.validation_errors || [];
    const trades = d.paper_trades || [];
    body.replaceChildren(...[
      h('div', { class: 'row' }, signalPill(d.status), h('span', { class: 'muted', text: `parser ${d.parser} · keyakinan ${fmtRatioPct(d.confidence, 0)}` })),
      srcNotes.length ? h('div', null, srcNotes) : null,
      h('div', null, h('h3', { text: 'Teks asli' }), h('pre', { class: 'raw-text', text: d.raw_text || '' })),
      h('div', null, h('h3', { text: 'Hasil parsing' }), kvList([
        ['Pair', d.pair], ['Arah', DIR[d.direction] || d.direction], ['Entry', entryText(d)], ['Stop loss', fmtPrice(d.stop_loss)],
        ['Take profit', tps.length ? tps.map((t, i) => `TP${i + 1} ${fmtPrice(t)}`).join(' · ') : null],
        ['Leverage', isNum(d.leverage) ? `${fmtDec(d.leverage, 0)}x` : null], ['Grup', d.source_title || String(d.source_chat_id)],
        ['Pengirim', d.sender_name], ['Diterima (WIB)', fmtDayTime(d.received_at)], ['Kedaluwarsa (WIB)', d.expires_at ? fmtDayTime(d.expires_at) : null],
      ])),
      h('div', null, h('h3', { text: 'Validasi' }), errs.length ? h('ul', { class: 'errlist' }, errs.map((e) => h('li', { text: typeof e === 'string' ? e : JSON.stringify(e) }))) : h('p', { class: 'soft', text: 'Tidak ada kesalahan validasi.' })),
      h('div', null, h('h3', { text: 'Duplikat & konflik' }),
        d.duplicate_of_signal || (d.duplicates || []).length || (d.conflicts || []).length ? h('div', { class: 'rows' },
          d.duplicate_of_signal ? h('div', { class: 'row' }, h('span', { class: 'muted', text: 'Duplikat dari' }), link(d.duplicate_of_signal)) : null,
          (d.duplicates || []).map((b) => h('div', { class: 'row' }, h('span', { class: 'muted', text: 'Diduplikasi oleh' }), link(b))),
          (d.conflicts || []).map((b) => h('div', { class: 'row' }, h('span', { class: 'muted', text: 'Konflik dengan' }), link(b))))
          : h('p', { class: 'soft', text: 'Tidak ada duplikat atau konflik.' })),
      h('div', null, h('h3', { text: 'Hasil paper trade (simulasi)' }), trades.length ? h('div', { class: 'rows' }, trades.map((t) => h('div', { class: 'row' },
        h('div', { class: 'grow' }, h('div', { class: 'strong', text: `${PAPER_STATUS[t.status] || t.status}${t.exit_reason ? ` · ${EXIT_REASON[t.exit_reason] || t.exit_reason}` : ''}` }),
          h('span', { class: 'muted', text: `fill ${fmtPrice(t.fill_price)} · exit ${fmtPrice(t.exit_price)}${isNum(t.r_multiple) ? ` · ${fmtSigned(t.r_multiple, 2)}R` : ''}${t.mode === 'backtest' ? ' · backtest' : ''}` })),
        h('span', { class: 'figure' }, signedSpan(isNum(t.net_pnl) ? t.net_pnl : t.unrealized_pnl, 2), h('span', { class: 'muted', text: ' USDT' }))))) : h('p', { class: 'soft', text: 'Belum ada paper trade untuk sinyal ini.' })),
    ].filter(Boolean));
  }

  // ------------------------------------------------------------------ D. research
  function renderResearch(d) {
    const p = d.paper || {};
    const st = p.stats || {};
    const mk = d.market || {};
    const mw = mk.worker || {};
    const unreachable = mw.state === 'unreachable';
    const sub = [];
    if (st.trades_closed) {
      sub.push(`Ekuitas simulasi ${fmtDec(st.equity, 2)} USDT, `, h('span', { class: st.net_pnl < 0 ? 'neg-text' : null, text: `${fmtSigned(st.net_pnl, 2)} USDT` }),
        ` dari modal ${fmtDec(st.start_balance, 0)} setelah ${fmtInt(st.trades_closed)} trade ditutup.`);
    } else sub.push('Belum ada paper trade yang ditutup. ');
    if (unreachable) sub.push(h('span', { class: 'warn-text', text: ' Sumber data pasar tidak terjangkau.' }));
    setTitle('Riset trading', sub, h('span', { class: 'sim-flag', title: 'Simulasi lokal, tanpa dana sungguhan', text: 'SIMULASI' }));

    const marketNotice = unreachable
      ? h('div', { class: 'notice' }, `Sumber data tidak terjangkau${mw.info && mw.info.error ? `: ${mw.info.error}` : ''}. Angka di bawah adalah snapshot terakhir yang tersimpan.`)
      : mw.state === 'not_configured' ? h('div', { class: 'notice' }, 'Worker market belum dikonfigurasi.')
        : (!mw.status || mw.status !== 'running') ? h('div', { class: 'notice info', text: 'Worker market tidak berjalan; data pasar mungkin tidak diperbarui.' }) : null;
    const cards = (mk.cards || []).map((c) => {
      const spark = h('div', { class: 'spark chart' });
      const legend = h('div', { class: 'spark-legend' });
      requestAnimationFrame(() => {
        const r = sparkline(spark, c.klines_60m || []);
        legend.replaceChildren(...(r ? [h('span', { text: `R ${fmtPrice(r.lo)}` }), h('span', { text: `${r.hours} jam, 60m` }), h('span', { text: `T ${fmtPrice(r.hi)}` })] : []));
      });
      const stale = isNum(c.age_sec) && c.age_sec > 600;
      const trend = { up: 'Naik', down: 'Turun', sideways: 'Datar' }[c.trend] || c.trend;
      return h('section', { class: 'panel market' },
        h('div', { class: 'market-head' }, h('span', { class: 'market-sym', text: c.symbol }),
          c.has_data ? h('span', { class: `meta ${stale ? 'warn' : ''}`, text: stale ? `basi · ${fmtAgo(c.age_sec)}` : `${fmtAgo(c.age_sec)} lalu` }) : h('span', { class: 'meta', text: 'belum ada data' })),
        h('div', null, h('span', { class: 'market-price', text: fmtPrice(c.last_price) }), h('span', { class: `market-change ${isNum(c.change_24h_pct) && c.change_24h_pct < 0 ? 'neg' : ''}`, text: `${fmtSigned(c.change_24h_pct, 2, '%')} 24j` })),
        spark, legend,
        kvList([['Funding', isNum(c.funding_rate) ? fmtSigned(c.funding_rate * 100, 4, '%') : null], ['Open interest', fmtCompact(c.open_interest)], ['Tren', trend || null]]));
    });

    const kpis = h('div', { class: 'kpis' },
      kpi('Ekuitas simulasi', [fmtDec(st.equity, 2), unit('USDT')], `modal ${fmtDec(st.start_balance, 0)} USDT`, true),
      kpi('PnL bersih', h('span', { class: st.net_pnl < 0 ? 'neg' : null, text: fmtSigned(st.net_pnl, 2) }), `belum terealisasi ${fmtSigned(st.unrealized_pnl, 2)}`),
      kpi('Win rate', fmtRatioPct(st.win_rate, 1), `${fmtInt(st.wins)} menang · ${fmtInt(st.losses)} kalah`),
      kpi('Profit factor', isNum(st.profit_factor) ? fmtDec(st.profit_factor, 2) : DASH, st.losses ? 'laba kotor / rugi kotor' : 'butuh trade rugi'),
      kpi('Max drawdown', h('span', { class: st.max_drawdown > 0 ? 'neg' : null, text: st.max_drawdown > 0 ? `${MINUS}${fmtDec(st.max_drawdown, 2)}` : fmtDec(0, 2) }), `${fmtPct(st.max_drawdown_pct, 1)} dari puncak`),
      kpi('Posisi terbuka', fmtInt(st.open_positions), `${fmtInt(st.pending_orders)} menunggu entry`));

    const curve = st.curve || [];
    const chartEl = h('div', { class: 'chart' });
    if (curve.length > 1) {
      requestAnimationFrame(() => lineChart(chartEl, curve.map((pt, i) => ({ label: i === 0 ? 'Awal' : fmtDayTime(pt.t).replace('Hari ini ', ''), tip: i === 0 ? 'Modal awal' : `Trade ${i} · ${fmtDayTime(pt.t)}`, v: pt.equity })),
        { height: 250, format: (v) => fmtDec(v, 0), ref: st.start_balance, refLabel: 'modal awal', aria: 'Kurva ekuitas paper trading (simulasi)' }));
    }
    const equity = panel('s8', 'Kurva ekuitas', h('span', { class: 'meta', text: 'USDT · per trade ditutup · simulasi' }),
      curve.length > 1 ? chartEl : empty('Kurva muncul setelah paper trade pertama ditutup.'));

    const breakdownTable = (rows, firstLabel) => rows.length ? table([[firstLabel], ['Trade', 'n'], ['Win rate', 'n'], ['PnL (USDT)', 'n']],
      rows.map((b) => h('tr', null, td(firstLabel, h('span', { class: 'truncate', title: b.label, text: b.label }), 'id-cell'), td('Trade', fmtInt(b.trades), 'n'), td('Win rate', fmtRatioPct(b.win_rate, 0), 'n'), td('PnL', signedSpan(b.net_pnl, 2), 'n'))))
      : empty('Belum ada trade yang ditutup.');
    const byGroup = panel('', 'Per grup', null, breakdownTable(p.by_group || [], 'Grup'));

    const open = p.open || [];
    const openPanel = panel('s8 column', 'Posisi terbuka', h('span', { class: 'meta', text: p.auto_open ? 'buka otomatis: aktif' : 'buka otomatis: mati' }),
      open.length ? table([['Pair · grup'], ['Status'], ['Entry', 'n'], ['Harga kini', 'n'], ['Nilai (USDT)', 'n'], ['PnL (USDT)', 'n'], ['Dibuka (WIB)', 'n']],
        open.map((o) => h('tr', null,
          td('Pair', [h('span', { class: 'strong', text: o.symbol }), ' ', h('span', { class: 'soft', text: DIR[o.direction] || o.direction }), isNum(o.leverage) && o.leverage !== 1 ? h('span', { class: 'muted', text: ` ${fmtDec(o.leverage, 0)}x` }) : null, h('span', { class: 'sub truncate', text: o.group || DASH })], 'id-cell'),
          td('Status', PAPER_STATUS[o.status] || o.status),
          td('Entry', isNum(o.fill_price) ? fmtPrice(o.fill_price) : entryText(o), 'n'),
          td('Harga kini', fmtPrice(o.last_price), 'n'), td('Nilai', fmtDec(o.notional, 2), 'n'),
          td('PnL', o.status === 'open' ? signedSpan(o.unrealized_pnl, 2) : dash(), 'n'),
          td('Dibuka', fmtDayTime(o.opened_at || o.created_at), 'n'))))
        : empty('Tidak ada posisi simulasi yang terbuka.'),
      h('p', { class: 'panel-foot', text: 'Harga kini dari snapshot pasar terakhir. Semua posisi adalah simulasi lokal: tidak ada order ke exchange.' }));

    const recent = p.recent_closed || [];
    const breakdowns = h('div', { class: 'stack fill-last s4' }, byGroup, panel('', 'Per jenis sinyal', null, breakdownTable(p.by_type || [], 'Arah')));
    const side = h('div', { class: 'stack s4' },
      panel('', 'Terakhir ditutup', null, recent.length ? h('div', { class: 'rows' }, recent.slice(0, 5).map((t) => h('div', { class: 'row' },
        h('div', { class: 'grow' }, h('span', { class: 'strong', text: `${t.symbol} ${DIR[t.direction] || t.direction}` }), h('span', { class: 'muted truncate', text: `${EXIT_REASON[t.exit_reason] || t.exit_reason} · ${fmtDayTime(t.closed_at)}` })),
        signedSpan(t.net_pnl, 2)))) : empty('Belum ada.')));

    return [
      marketNotice,
      cards.length ? h('div', { class: 'markets' }, cards) : empty('Belum ada simbol pasar.'),
      h('h2', { class: 'section-title', text: 'Paper trading (simulasi, tanpa dana sungguhan)' }),
      kpis,
      h('div', { class: 'grid stretch' }, equity, breakdowns),
      h('div', { class: 'grid stretch' }, openPanel, side),
    ];
  }

  // ------------------------------------------------------------------ E. system
  const SYS_TABS = [['modul', 'Modul'], ['konfirmasi', 'Konfirmasi'], ['konfigurasi', 'Konfigurasi'], ['akses', 'Akses'], ['log', 'Log & error'], ['perintah', 'Perintah']];

  function renderSystem(d) {
    const mods = d.modules || [];
    const on = mods.filter((m) => m.enabled).length;
    const sub = [`${fmtInt(on)} dari ${fmtInt(mods.length)} modul aktif.`];
    if (d.confirmations.length) sub.push(h('span', { class: 'warn-text', text: ` ${d.confirmations.length} konfirmasi menunggu.` }));
    const errCount = (d.errors || []).filter((e) => e.level === 'error').length;
    if (errCount) sub.push(` ${errCount} error tercatat terakhir.`);
    setTitle('Sistem', sub);
    const tabs = h('div', { class: 'tabs', role: 'tablist', 'aria-label': 'Bagian sistem' }, SYS_TABS.map(([k, label]) =>
      h('button', { type: 'button', role: 'tab', 'aria-selected': String(state.sysTab === k), onclick: () => { state.sysTab = k; rerender(); } }, label,
        k === 'konfirmasi' && d.confirmations.length ? h('span', { class: 'count', text: fmtInt(d.confirmations.length) }) : null)));
    const views = { modul: sysModules, konfirmasi: sysConfirmations, konfigurasi: sysSettings, akses: sysAccess, log: sysLogs, perintah: sysCommands };
    return [tabs, ...[].concat(views[state.sysTab] ? views[state.sysTab](d) : [])];
  }

  function sysModules(d) {
    const rows = d.modules.map((m) => {
      const sw = h('input', { type: 'checkbox', class: 'switch', checked: m.enabled, 'aria-label': `Aktifkan modul ${m.name}`, disabled: m.name === 'whatsapp', title: m.name === 'whatsapp' ? 'WhatsApp belum diimplementasikan' : null });
      sw.addEventListener('change', async () => {
        const enabled = sw.checked;
        let confirm = false;
        if (!enabled && m.critical) {
          const consequence = { core: 'Antrian task, jadwal, backup dan konfirmasi berhenti diproses.', dashboard: 'Dashboard ini akan berhenti melayani dan Anda harus mengaktifkannya lagi lewat Telegram atau CLI.', telegram_bot: 'Bot Telegram berhenti menerima perintah dan mengirim laporan.' }[m.name];
          confirm = await ask({ title: `Nonaktifkan ${m.name}?`, text: consequence, ok: `Nonaktifkan ${m.name}`, danger: true });
          if (!confirm) { sw.checked = true; return; }
        }
        sw.disabled = true;
        try { await api(`/api/modules/${encodeURIComponent(m.name)}`, { method: 'POST', body: { enabled, confirm } }); toast(`Modul ${m.name} ${enabled ? 'diaktifkan' : 'dinonaktifkan'}.`); await load(true); }
        catch (e) { sw.checked = !enabled; toast(e.message, true); } finally { sw.disabled = false; }
      });
      const health = m.health ? workerStatus({ enabled: m.enabled, status: m.worker_status || 'stopped', health: m.health, state: m.state }) : ['off', m.name === 'whatsapp' ? 'Belum diimplementasikan' : 'Tanpa worker'];
      return h('tr', null,
        td('Modul', [h('span', { class: 'strong', text: m.name }), m.critical ? h('span', { class: 'muted', text: ' · inti' }) : null, h('span', { class: 'sub', text: m.description })], 'id-cell'),
        td('Worker', statusMark(health[0], health[1])),
        td('Diubah', m.updated_by ? `${fmtDayTime(m.updated_at)} · ${m.updated_by}` : fmtDayTime(m.updated_at), 'n'),
        td('Aktif', sw, 'n'));
    });
    return panel('', 'Modul', h('span', { class: 'meta', text: 'worker berhenti sendiri saat modulnya dinonaktifkan' }),
      table([['Modul'], ['Worker'], ['Diubah (WIB)', 'n'], ['Aktif', 'n']], rows));
  }

  function sysConfirmations(d) {
    const pend = d.confirmations || [];
    const list = pend.length ? table([['Tindakan'], ['Diminta oleh'], ['Berlaku sampai (WIB)', 'n'], ['', 'n']], pend.map((c) => h('tr', null,
      td('Tindakan', [h('span', { class: 'strong', text: c.summary }), h('span', { class: 'sub' }, mono(c.kind), ` · task #${c.task_id}`)], 'id-cell'),
      td('Diminta oleh', c.requested_by || DASH),
      td('Berlaku sampai', c.expired ? h('span', { class: 'warn', text: 'kedaluwarsa' }) : fmtTime(c.expires_at), 'n'),
      td('Aksi', h('span', { class: 'title-actions' },
        h('button', { class: 'btn small danger', type: 'button', disabled: c.expired, text: 'Konfirmasi', onclick: () => confirmToken(c.token, c.summary) }),
        h('button', { class: 'btn small', type: 'button', text: 'Tolak', onclick: () => rejectToken(c.token) })), 'n'))))
      : empty('Tidak ada tindakan yang menunggu konfirmasi.');
    const TASK = { queued: ['', 'Antri'], running: ['info', 'Berjalan'], done: ['pos', 'Selesai'], failed: ['neg', 'Gagal'], cancelled: ['', 'Dibatalkan'], awaiting_confirmation: ['warn', 'Menunggu konfirmasi'] };
    const tasks = (d.tasks || []).map((t) => h('tr', null,
      td('Task', [h('span', { class: 'strong' }, mono(t.kind)), h('span', { class: 'sub', text: `#${t.id} · ${t.module}${t.error ? ` · ${t.error}` : ''}` })], 'id-cell'),
      td('Percobaan', `${fmtInt(t.attempts)} / ${fmtInt(t.max_attempts)}`, 'n'),
      td('Diperbarui', fmtDayTime(t.updated_at), 'n'),
      td('Status', h('span', { class: `pill ${(TASK[t.status] || [''])[0]}`, text: (TASK[t.status] || ['', t.status])[1] }), 'n')));
    return h('div', { class: 'grid' },
      panel('s12', 'Menunggu konfirmasi', h('span', { class: 'meta', text: 'tindakan destruktif hanya berjalan setelah dikonfirmasi' }), list),
      panel('s12', 'Task terbaru', null, tasks.length ? table([['Task'], ['Percobaan', 'n'], ['Diperbarui (WIB)', 'n'], ['Status', 'n']], tasks) : empty('Belum ada task.')));
  }

  function settingControl(item) {
    const stamp = h('div', { class: 'saved', 'aria-live': 'polite' });
    const savedAt = state.saved[item.key];
    stamp.textContent = savedAt ? `Tersimpan ${savedAt}` : item.is_default ? 'bawaan' : (item.updated_by ? `diubah ${item.updated_by}` : '');
    const save = async (value, revert) => {
      stamp.className = 'saved'; stamp.textContent = 'Menyimpan...';
      try {
        const r = await api('/api/settings', { method: 'POST', body: { key: item.key, value } });
        item.value = r.value; item.is_default = false;
        state.saved[item.key] = dtfTime.format(new Date());
        stamp.textContent = `Tersimpan ${state.saved[item.key]}`;
      } catch (e) { stamp.className = 'saved err'; stamp.textContent = e.message; revert(); }
    };
    let control;
    if (item.type === 'bool') {
      control = h('input', { type: 'checkbox', class: 'switch', checked: !!item.value, 'aria-label': item.label });
      control.addEventListener('change', () => save(control.checked, () => { control.checked = !control.checked; }));
    } else if (item.type === 'int' || item.type === 'float') {
      control = h('input', { class: 'input', type: 'number', inputmode: item.type === 'int' ? 'numeric' : 'decimal', step: item.type === 'int' ? '1' : 'any', min: item.min ?? null, max: item.max ?? null, value: String(item.value), 'aria-label': item.label });
      const commit = () => {
        const raw = control.value.trim();
        const v = item.type === 'int' ? Number.parseInt(raw, 10) : Number.parseFloat(raw);
        if (raw === '' || !Number.isFinite(v) || (item.type === 'int' && String(v) !== raw.replace(/^\+/, ''))) { stamp.className = 'saved err'; stamp.textContent = item.type === 'int' ? 'Harus bilangan bulat.' : 'Harus angka.'; control.value = String(item.value); return; }
        if (v === item.value) return;
        save(v, () => { control.value = String(item.value); });
      };
      control.addEventListener('change', commit);
      control.addEventListener('keydown', (ev) => { if (ev.key === 'Enter') { ev.preventDefault(); control.blur(); } });
    } else {
      control = h('input', { class: 'input', value: String(item.value ?? ''), 'aria-label': item.label });
      control.addEventListener('change', () => save(control.value, () => { control.value = String(item.value ?? ''); }));
    }
    return h('div', { class: 'setting' },
      h('div', { class: 'label' }, item.label, h('span', { class: 'sub' }, mono(item.key), ` · bawaan ${typeof item.default === 'boolean' ? (item.default ? 'ya' : 'tidak') : item.default}`)),
      h('div', { class: 'control' }, control), stamp);
  }

  function sysSettings(d) {
    const groups = new Map();
    for (const it of d.settings || []) { if (!groups.has(it.group)) groups.set(it.group, []); groups.get(it.group).push(it); }
    const order = ['Jadwal', 'Telegram', 'Sinyal', 'Paper trading', 'Robot toko', 'Batas', 'Lainnya'];
    const panels = order.filter((g) => groups.has(g)).map((g) => panel('settings-group', g, g === 'Jadwal' ? h('span', { class: 'meta', text: 'dijalankan oleh worker core' }) : null, groups.get(g).map(settingControl)));
    const left = panels.slice(0, 2), right = panels.slice(2);
    return h('div', { class: 'grid' }, h('div', { class: 'stack s6' }, left), h('div', { class: 'stack s6' }, right));
  }

  function sysAccess(d) {
    const a = d.access || { users: [], role_permissions: {}, roles: [] };
    const ROLE = { owner: 'Owner', admin: 'Admin', viewer: 'Viewer' };
    const rows = a.users.map((u) => {
      const lastOwner = u.role === 'owner' && u.is_active && a.active_owners <= 1;
      const sel = h('select', { class: 'input', 'aria-label': `Peran ${u.display_name || u.username || u.id}`, disabled: lastOwner },
        a.roles.map((r) => h('option', { value: r, selected: r === u.role, text: ROLE[r] || r })));
      const sw = h('input', { type: 'checkbox', class: 'switch', checked: !!u.is_active, disabled: lastOwner, 'aria-label': `Akun aktif ${u.display_name || u.id}` });
      const send = async (body, revert) => {
        try { await api(`/api/users/${u.id}`, { method: 'POST', body }); toast('Akses diperbarui.'); await load(true); }
        catch (e) { revert(); toast(e.message, true); }
      };
      sel.addEventListener('change', () => send({ role: sel.value }, () => { sel.value = u.role; }));
      sw.addEventListener('change', () => send({ is_active: sw.checked }, () => { sw.checked = !sw.checked; }));
      return h('tr', null,
        td('Pengguna', [h('span', { class: 'strong', text: u.display_name || (u.username ? `@${u.username}` : `Pengguna ${u.id}`) }), h('span', { class: 'sub' }, 'Telegram ', mono(u.telegram_user_id ?? DASH), lastOwner ? ' · owner terakhir' : '')], 'id-cell'),
        td('Peran', sel), td('Terdaftar', fmtDayTime(u.created_at), 'n'), td('Aktif', sw, 'n'));
    });
    const perms = Object.entries(a.role_permissions || {}).map(([role, list]) => h('div', { class: 'row' },
      h('div', { class: 'strong', text: ROLE[role] || role }), h('div', { class: 'grow' }, h('div', { class: 'title-actions', 'data-wrap': '' }, list.length ? list.map((p) => h('span', { class: 'pill', text: p === '*' ? 'semua izin' : p })) : dash()))));
    return h('div', { class: 'grid' },
      panel('s8', 'Pengguna Telegram', h('span', { class: 'meta', text: 'owner dari TELEGRAM_OWNER_IDS dibuat otomatis' }),
        rows.length ? table([['Pengguna'], ['Peran'], ['Terdaftar (WIB)', 'n'], ['Aktif', 'n']], rows) : empty('Belum ada pengguna. Owner terdaftar saat pertama kali mengirim pesan ke bot.')),
      panel('s4', 'Izin per peran', h('span', { class: 'meta', text: 'baca saja' }), h('div', { class: 'rows' }, perms)));
  }

  function sysLogs(d) {
    const errs = (d.errors || []).slice(0, 25);
    const errPanel = panel('s5', 'Error & peringatan', h('span', { class: 'meta', text: 'activity log' }),
      errs.length ? h('div', { class: 'rows' }, errs.map((e) => h('div', { class: 'row' },
        h('div', { class: 'grow' }, h('div', null, e.level === 'error' ? statusMark('error', 'Error') : statusMark('warn', 'Peringatan'), h('span', { class: 'muted', text: ` · ${e.module} · ${fmtDayTime(e.ts)}` })),
          h('span', { class: 'soft truncate', title: e.message, text: e.message })))))
        : empty('Tidak ada error atau peringatan.'));
    const files = d.log_files || [];
    if (!state.logFile && files.length) state.logFile = (files.find((f) => f.name === 'supervisor.log') || files[0]).name;
    const sel = h('select', { class: 'input', 'aria-label': 'File log' }, files.map((f) => h('option', { value: f.name, selected: f.name === state.logFile, text: `${f.name} (${fmtBytes(f.size)})` })));
    const pre = h('pre', { class: 'log', tabindex: '0', 'aria-label': 'Isi log' });
    const loadTail = async () => {
      if (!state.logFile) return;
      try {
        const r = await api(`/api/logs?file=${encodeURIComponent(state.logFile)}`);
        pre.textContent = r.lines.length ? r.lines.join('\n') : '(file kosong)';
        pre.scrollTop = pre.scrollHeight;
      } catch (e) { pre.textContent = `Gagal membaca log: ${e.message}`; }
    };
    sel.addEventListener('change', () => { state.logFile = sel.value; loadTail(); });
    if (files.length) loadTail();
    const logPanel = panel('s7', 'File log', files.length ? h('div', { class: 'title-actions' }, sel, h('button', { class: 'btn small', type: 'button', text: 'Muat', onclick: loadTail })) : null,
      files.length ? [pre, h('p', { class: 'panel-note', text: '200 baris terakhir; token, hash dan kunci disensor.' })] : empty('Belum ada file log di folder logs.'));
    const OUT = { allowed: ['', 'diizinkan'], denied: ['neg', 'ditolak'], success: ['pos', 'berhasil'], failure: ['neg', 'gagal'], requested: ['warn', 'diminta'] };
    const audits = (d.audit || []).slice(0, 15);
    const auditPanel = panel('s12', 'Audit terbaru', null, audits.length ? table([['Waktu (WIB)', 'n'], ['Pelaku'], ['Tindakan'], ['Target'], ['Hasil', 'n']], audits.map((a) => h('tr', null,
      td('Waktu', fmtDayTime(a.ts), 'n'), td('Pelaku', mono(a.actor)), td('Tindakan', a.action, 'id-cell'), td('Target', a.target ? h('span', { class: 'truncate', title: a.target, text: a.target }) : dash()),
      td('Hasil', h('span', { class: `pill ${(OUT[a.outcome] || [''])[0]}`, text: (OUT[a.outcome] || ['', a.outcome])[1] }), 'n')))) : empty('Belum ada catatan audit.'));
    return [h('div', { class: 'grid' }, errPanel, logPanel), h('div', { class: 'grid' }, auditPanel)];
  }

  function sysCommands(d) {
    const cmds = d.commands || [];
    const rows = cmds.map((c) => {
      const btn = h('button', { class: `btn small${c.destructive ? ' danger' : ''}`, type: 'button', disabled: c.needs_params, title: c.needs_params ? 'Perlu parameter: jalankan lewat Telegram' : null, text: c.destructive ? 'Minta' : 'Jalankan' });
      btn.addEventListener('click', async () => {
        if (!c.destructive && !(await ask({ title: `Jalankan ${c.name}?`, text: c.summary, ok: 'Jalankan' }))) return;
        btn.disabled = true;
        try {
          const r = await api('/api/commands', { method: 'POST', body: { command: c.name, params: {} } });
          if (r.status === 'awaiting_confirmation' && r.token) await confirmToken(r.token, c.summary);
          else toast(`Task #${r.task_id} masuk antrian. Hasilnya dikirim lewat Telegram.`);
        } catch (e) { toast(e.message, true); } finally { btn.disabled = c.needs_params; }
      });
      return h('tr', null,
        td('Perintah', [h('span', { class: 'strong' }, mono(c.name)), h('span', { class: 'sub', text: c.summary })], 'id-cell'),
        td('Worker', c.module), td('Jenis', c.destructive ? h('span', { class: 'pill warn', text: 'perlu konfirmasi' }) : h('span', { class: 'muted', text: 'langsung' })),
        td('', btn, 'n'));
    });
    return panel('', 'Perintah terdaftar', h('span', { class: 'meta', text: 'dijalankan sebagai sistem; hasil dikirim ke owner lewat Telegram' }),
      rows.length ? table([['Perintah'], ['Worker'], ['Jenis'], ['', 'n']], rows) : empty('Registry perintah kosong atau belum bisa dimuat.'));
  }

  // ------------------------------------------------------------------ router + refresh loop
  const ROUTES = {
    ringkasan: { path: () => '/api/overview', render: renderOverview, title: 'Ringkasan' },
    komunikasi: { path: () => '/api/communication', render: renderCommunication, title: 'Komunikasi' },
    sinyal: { path: sigQuery, render: renderSignals, title: 'Sinyal' },
    riset: { path: () => '/api/research', render: renderResearch, title: 'Riset trading' },
    sistem: { path: () => '/api/system', render: renderSystem, title: 'Sistem' },
  };
  const routeFromHash = () => { const r = (location.hash.replace(/^#\/?/, '').split(/[/?]/)[0] || 'ringkasan'); return ROUTES[r] ? r : 'ringkasan'; };

  function loadingView() {
    const sk = (hgt) => { const e = h('span', { class: 'skeleton' }); e.style.height = `${hgt}px`; return e; };
    return h('div', { class: 'loading-view' }, h('div', { class: 'grid' },
      panel('s8', null, null, sk(20), h('div', { class: 'panel-note' }), sk(140)), panel('s4', null, null, sk(20), h('div', { class: 'panel-note' }), sk(140))));
  }

  function rerender() {
    const route = state.route;
    const data = state.data[route];
    if (!data) return;
    const view = $('#view');
    const y = window.scrollY;
    try { view.replaceChildren(...[].concat(ROUTES[route].render(data)).filter(Boolean)); }
    catch (e) { console.error(e); view.replaceChildren(h('div', { class: 'block-error', text: `Tampilan gagal dibuat: ${e.message}` })); }
    window.scrollTo(0, y);
  }

  function updateStamp(ok, err) {
    const el = $('#stamp');
    const last = state.lastOk[state.route];
    if (ok) el.textContent = `Diperbarui ${dtfTimeSec.format(new Date())} WIB`;
    else el.textContent = `Gagal memuat${last ? ` · data terakhir ${dtfTime.format(last)}` : ''}`;
    el.classList.toggle('neg', !ok);
    if (err) el.title = err;
  }

  let loadSeq = 0;
  async function load(force = false, { keepFocus = null } = {}) {
    const route = state.route;
    const seq = ++loadSeq;
    if (!state.data[route]) $('#view').replaceChildren(loadingView());
    try {
      const data = await api(ROUTES[route].path());
      if (seq !== loadSeq || route !== state.route) return;
      state.data[route] = data;
      state.lastOk[route] = new Date();
      rerender();
      updateStamp(true);
      if (keepFocus) { const el = document.getElementById(keepFocus); if (el) { el.focus(); if (el.setSelectionRange) el.setSelectionRange(el.value.length, el.value.length); } }
    } catch (e) {
      if (seq !== loadSeq) return;
      updateStamp(false, e.message);
      if (!state.data[route]) {
        setTitle(ROUTES[route].title, 'Data tidak bisa dimuat.');
        $('#view').replaceChildren(h('div', { class: 'block-error' }, h('span', { text: `Gagal memuat data: ${e.message}` }), h('button', { class: 'btn small', type: 'button', text: 'Coba lagi', onclick: () => load(true) })));
      } else if (force) toast(`Gagal memuat: ${e.message}`, true);
    }
  }

  function userIsBusy() {
    if ($('#dialog').open || $('#drawer').open) return true;
    const a = document.activeElement;
    return !!(a && $('#view').contains(a) && /^(INPUT|SELECT|TEXTAREA)$/.test(a.tagName) && a.type !== 'checkbox');
  }

  function navigate() {
    state.route = routeFromHash();
    document.querySelectorAll('.rail-item').forEach((a) => {
      if (a.dataset.route === state.route) a.setAttribute('aria-current', 'page'); else a.removeAttribute('aria-current');
    });
    setTitle(ROUTES[state.route].title, state.data[state.route] ? '' : 'Memuat data...');
    if (state.data[state.route]) rerender();
    load(true);
    $('#main').focus({ preventScroll: true });
  }

  async function init() {
    try { const sess = await api('/api/session'); state.csrf = sess.csrf; }
    catch (e) { return; }
    window.addEventListener('hashchange', navigate);
    $('#btn-refresh').addEventListener('click', () => load(true));
    $('#btn-logout').addEventListener('click', async () => {
      try { await api('/api/logout', { method: 'POST' }); } catch (e) { /* cookie may already be gone */ }
      location.replace('/login');
    });
    $('#drawer-close').addEventListener('click', () => $('#drawer').close());
    $('#drawer').addEventListener('click', (ev) => { if (ev.target === $('#drawer')) $('#drawer').close(); });
    document.addEventListener('visibilitychange', () => { if (!document.hidden) load(); });
    let resizeTimer = null;
    window.addEventListener('resize', () => { clearTimeout(resizeTimer); resizeTimer = setTimeout(rerender, 200); });
    // auto-refresh every 10 s; paused while the tab is hidden or the user is typing / in a dialog
    setInterval(() => { if (!document.hidden && !userIsBusy()) load(); }, 10000);
    navigate();
  }

  init();
})();
