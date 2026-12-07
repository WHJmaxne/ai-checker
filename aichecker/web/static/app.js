/* aichecker SPA — vanilla JS, no build step */
'use strict';

/* ---------------------------------------------------------------- utils */
const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));
const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({
  '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
}[c]));
const fmtTs = (t) => {
  if (!t) return '-';
  const d = new Date(t * 1000);
  return d.toLocaleString('zh-CN', { hour12: false });
};
const short = (s, n = 90) => {
  s = String(s ?? '');
  return s.length > n ? s.slice(0, n) + '…' : s;
};

/* ------------------------------------------------------------- pagination */
// Keep the pagination primitives pure so they can be exercised by the small
// Node contract test without a browser or a DOM implementation.
/* PAGINATION_HELPERS_BEGIN */
const PAGE_SIZES = [10, 20, 50, 100];
const DEFAULT_PAGE_SIZE = 20;
function clampPaginationSize(value, fallback = DEFAULT_PAGE_SIZE) {
  const n = Number(value);
  return PAGE_SIZES.includes(n) ? n : fallback;
}
function clampPaginationPage(value, pages = 1) {
  const max = Math.max(1, Number(pages) || 1);
  const n = Number(value);
  return Number.isInteger(n) && n >= 1 ? Math.min(n, max) : 1;
}
function paginateItems(items, page = 1, pageSize = DEFAULT_PAGE_SIZE) {
  const source = Array.isArray(items) ? items : [];
  const size = Math.max(1, Number(pageSize) || DEFAULT_PAGE_SIZE);
  const pages = Math.max(1, Math.ceil(source.length / size));
  const current = clampPaginationPage(page, pages);
  return { items: source.slice((current - 1) * size, current * size), total: source.length,
    page: current, page_size: size, pages, server: false };
}
function normalizePagedResponse(data, key, requestedPage = 1, requestedSize = DEFAULT_PAGE_SIZE) {
  const raw = Array.isArray(data) ? data : (Array.isArray(data?.[key]) ? data[key] : []);
  const hasMeta = !!data && typeof data === 'object' &&
    ['total', 'page', 'page_size', 'pages'].some((name) => Object.prototype.hasOwnProperty.call(data, name));
  if (!hasMeta) return paginateItems(raw, requestedPage, requestedSize);
  const size = Math.max(1, Number(data.page_size) || clampPaginationSize(requestedSize));
  const total = Math.max(0, Number(data.total) || 0);
  const pages = Math.max(1, Number(data.pages) || Math.ceil(total / size) || 1);
  const page = clampPaginationPage(data.page ?? requestedPage, pages);
  return { items: raw, total, page, page_size: size, pages, server: true };
}
function visiblePageNumbers(page, pages, max = 7) {
  const current = clampPaginationPage(page, pages);
  const total = Math.max(1, Number(pages) || 1);
  if (total <= max) return Array.from({ length: total }, (_, i) => i + 1);
  const middle = Math.max(3, max - 2);
  let start = Math.max(2, current - Math.floor(middle / 2));
  let end = Math.min(total - 1, start + middle - 1);
  start = Math.max(2, end - middle + 1);
  const result = [1];
  if (start > 2) result.push('…');
  for (let n = start; n <= end; n += 1) result.push(n);
  if (end < total - 1) result.push('…');
  result.push(total);
  return result;
}
/* PAGINATION_HELPERS_END */

function currentHashQuery() {
  return parseHash(location.hash).query;
}
function pageState(scope, query = currentHashQuery()) {
  const page = Number(query?.get(`${scope}_page`) || 1);
  const size = clampPaginationSize(query?.get(`${scope}_size`), DEFAULT_PAGE_SIZE);
  return { page: Number.isInteger(page) && page > 0 ? page : 1, size };
}
function updatePageUrl(scope, page, size) {
  const parsed = parseHash(location.hash);
  const query = parsed.query;
  query.set(`${scope}_page`, String(Math.max(1, Number(page) || 1)));
  query.set(`${scope}_size`, String(clampPaginationSize(size)));
  const path = parsed.arg == null ? parsed.name : `${parsed.name}/${parsed.arg}`;
  history.replaceState(null, '', `#/${path}${query.toString() ? `?${query.toString()}` : ''}`);
}
function deletePageUrl(scope, path = null) {
  const parsed = parseHash(location.hash);
  const query = parsed.query;
  query.delete(`${scope}_page`); query.delete(`${scope}_size`);
  const nextPath = path || (parsed.arg == null ? parsed.name : `${parsed.name}/${parsed.arg}`);
  history.replaceState(null, '', `#/${nextPath}${query.toString() ? `?${query.toString()}` : ''}`);
}
function pagedUrl(path, scope, state, extra = {}) {
  const query = new URLSearchParams();
  if (path.includes('?')) {
    const [base, existing] = path.split('?');
    path = base;
    new URLSearchParams(existing).forEach((value, key) => query.set(key, value));
  }
  Object.entries(extra || {}).forEach(([key, value]) => {
    if (value !== undefined && value !== null && value !== '') query.set(key, value);
  });
  query.set('page', String(Math.max(1, Number(state?.page) || 1)));
  query.set('page_size', String(clampPaginationSize(state?.size)));
  return `${path}?${query.toString()}`;
}
function renderPagination(meta, scope, label = '条') {
  const page = clampPaginationPage(meta?.page, meta?.pages);
  const pages = Math.max(1, Number(meta?.pages) || 1);
  const size = clampPaginationSize(meta?.page_size, DEFAULT_PAGE_SIZE);
  const total = Math.max(0, Number(meta?.total) || 0);
  const nums = visiblePageNumbers(page, pages);
  return `<nav class="pagination" data-page-scope="${esc(scope)}" aria-label="${esc(label)}分页">
    <span class="pagination-summary">共 <b>${total}</b> ${esc(label)} · 第 <b>${page}</b> / ${pages} 页</span>
    <div class="pagination-controls">
      <button type="button" data-page-action="prev" ${page <= 1 ? 'disabled' : ''}>上一页</button>
      ${nums.map((n) => n === '…' ? '<span class="pagination-ellipsis">…</span>' : `<button type="button" data-page-number="${n}" class="${n === page ? 'current' : ''}" aria-current="${n === page ? 'page' : 'false'}">${n}</button>`).join('')}
      <button type="button" data-page-action="next" ${page >= pages ? 'disabled' : ''}>下一页</button>
      <label class="pagination-jump">跳到 <input type="number" data-page-jump min="1" max="${pages}" value="${page}" aria-label="跳转页码" /> <button type="button" data-page-action="jump">确定</button></label>
      <label class="pagination-size">每页 <select data-page-size aria-label="每页条数">${PAGE_SIZES.map((n) => `<option value="${n}" ${n === size ? 'selected' : ''}>${n}</option>`).join('')}</select></label>
    </div>
  </nav>`;
}
function bindPagination(root, scope, onPage) {
  const box = (root || document).querySelector(`[data-page-scope="${scope}"]`);
  if (!box) return;
  const readSize = () => clampPaginationSize(box.querySelector('[data-page-size]')?.value);
  box.addEventListener('click', (event) => {
    const button = event.target.closest('button');
    if (!button || button.disabled) return;
    let page = Number(button.dataset.pageNumber);
    if (button.dataset.pageAction === 'prev') page = Number(box.querySelector('[aria-current="page"]')?.textContent || 1) - 1;
    if (button.dataset.pageAction === 'next') page = Number(box.querySelector('[aria-current="page"]')?.textContent || 1) + 1;
    if (button.dataset.pageAction === 'jump') page = Number(box.querySelector('[data-page-jump]')?.value || 1);
    if (!Number.isFinite(page)) page = 1;
    if (button.dataset.pageAction === 'jump') page = Math.max(1, Math.floor(page));
    if (button.dataset.pageNumber || button.dataset.pageAction) { event.preventDefault(); onPage(page, readSize()); }
  });
  const select = box.querySelector('[data-page-size]');
  if (select) select.onchange = () => onPage(1, clampPaginationSize(select.value));
  const jump = box.querySelector('[data-page-jump]');
  if (jump) jump.onkeydown = (event) => { if (event.key === 'Enter') { event.preventDefault(); onPage(Math.max(1, Math.floor(Number(jump.value) || 1)), readSize()); } };
}
async function fetchAllPages(path, key, params = {}) {
  const all = [];
  let page = 1;
  let first = null;
  let lastMeta = null;
  while (true) {
    const query = new URLSearchParams(params || {});
    query.set('page', String(page)); query.set('page_size', '100');
    const data = await api(`${path}${path.includes('?') ? '&' : '?'}${query.toString()}`);
    if (!first) first = data;
    const meta = normalizePagedResponse(data, key, page, 100);
    all.push(...meta.items);
    lastMeta = meta;
    if (!meta.server || meta.page >= meta.pages || !meta.items.length) break;
    page = meta.page + 1;
  }
  return { ...(first || {}), [key]: all, total: all.length, page: 1, page_size: 100,
    pages: Math.max(1, Math.ceil(all.length / 100)), _all_pages: true, _last_meta: lastMeta };
}
/* -------------------------------------------------------- end pagination */

function requestHeaders(extra = {}) {
  const headers = { 'Content-Type': 'application/json', ...extra };
  let token = new URLSearchParams(location.search).get('token') || '';
  const hashQuery = String(location.hash || '').split('?')[1] || '';
  if (!token) token = new URLSearchParams(hashQuery).get('token') || '';
  if (token) headers.Authorization = `Bearer ${token}`;
  return headers;
}

// 反代可能把服务挂在子路径下（如 /checker/），而下面所有接口路径都是根绝对路径。
// 从脚本自身的 URL 推导部署前缀：根路径部署得到空串，与改造前行为完全一致。
//
// 同时把请求拼成绝对 URL（origin 来自脚本 URL）：URL 规范里 origin 不含 userinfo，
// 所以即使有人用 https://用户:密码@域名/checker/ 这种带凭据的地址打开页面，fetch
// 也不会因为"请求 URL 含凭据"被浏览器直接拒绝（相对路径解析会带上凭据）。
let apiBasePath = null;
function apiUrl(path) {
  if (apiBasePath === null) {
    apiBasePath = '';
    let origin = '';
    try {
      const src = typeof document !== 'undefined' && document.currentScript && document.currentScript.src;
      if (src) {
        const url = new URL(src, location.href);
        apiBasePath = String(url.pathname).replace(/\/static\/app\.js$/, '');
        origin = url.origin;
      } else if (typeof location !== 'undefined' && typeof location.pathname === 'string') {
        apiBasePath = location.pathname.replace(/\/index\.html$/, '').replace(/\/+$/, '');
      }
    } catch (e) { apiBasePath = ''; origin = ''; }
    apiBasePath = origin + apiBasePath;
  }
  return apiBasePath + path;
}

let pendingApiCalls = 0;
async function api(path, opts = {}) {
  pendingApiCalls++;
  try {
    const { headers: extraHeaders = {}, ...requestOpts } = opts;
    const res = await fetch(apiUrl(path), {
      ...requestOpts,
      credentials: 'same-origin',
      headers: requestHeaders(extraHeaders),
      body: opts.body && typeof opts.body !== 'string' ? JSON.stringify(opts.body) : opts.body,
    });
    const text = await res.text();
    let data = null;
    try { data = text ? JSON.parse(text) : null; } catch (e) { data = { raw: text }; }
    if (!res.ok) throw new Error((data && (data.detail || data.error)) || `HTTP ${res.status}`);
    return data;
  } finally { pendingApiCalls = Math.max(0, pendingApiCalls - 1); }
}

document.addEventListener('click', (event) => {
  const button = event.target.closest('button');
  if (!button || button.disabled || button.dataset.noLock === 'true' || button.closest('.pagination')) return;
  button.disabled = true;
  button.setAttribute('aria-busy', 'true');
  let idleSince = 0;
  const release = () => {
    if (!button.isConnected) return;
    if (pendingApiCalls) idleSince = 0;
    else if (!idleSince) idleSince = Date.now();
    if (pendingApiCalls || Date.now() - idleSince < 450) { setTimeout(release, 120); return; }
    button.disabled = false;
    button.removeAttribute('aria-busy');
  };
  setTimeout(release, 120);
}, true);

let labelSerial = 0;
const labelFallbacks = { 'tg-all': '全选当前页', 'f-account-pick': '按账号快速筛选' };
function associateLabels(root = document) {
  root.querySelectorAll('label:not([for])').forEach((label) => {
    const childControl = label.querySelector('input,select,textarea');
    const next = childControl || label.nextElementSibling;
    if (next && /^(INPUT|SELECT|TEXTAREA)$/.test(next.tagName)) {
      if (!next.id) { do { labelSerial++; next.id = `field-${labelSerial}`; } while (document.getElementById(next.id) !== next); }
      label.htmlFor = next.id;
    }
  });
  root.querySelectorAll('input:not([type=hidden]),select,textarea').forEach((control) => {
    if (!control.id) {
      do { labelSerial++; control.id = `field-${labelSerial}`; } while (document.getElementById(control.id) !== control);
    }
    const hasLabel = Array.from(root.querySelectorAll('label[for]')).some((label) => label.htmlFor === control.id) || control.closest('label') || control.hasAttribute('aria-label');
    if (!hasLabel) {
      const text = labelFallbacks[control.id] || control.placeholder || control.getAttribute('title') || control.name ||
        (control.type === 'checkbox' ? '选择检测项' : control.tagName === 'SELECT' ? '选择筛选条件' : '输入内容');
      const label = document.createElement('label');
      label.className = 'sr-only'; label.htmlFor = control.id; label.textContent = text;
      control.insertAdjacentElement('beforebegin', label);
    }
  });
}
const labelObserver = new MutationObserver(() => associateLabels(document.body));
labelObserver.observe($('#main'), { childList: true, subtree: true });
labelObserver.observe($('#modal-body'), { childList: true, subtree: true });
associateLabels(document.body);

function maskSecrets(value) {
  return String(value ?? '')
    .replace(/\bsk-[A-Za-z0-9_-]{8,}\b/g, 'sk-…（已隐藏）')
    .replace(/\bBearer\s+[^\s"'<>]+/gi, 'Bearer [已隐藏]')
    .replace(/((?:api[_ -]?key|access[_ -]?token|password|secret|authorization)\s*[:=]\s*)["']?[^\s,"'<>}]+["']?/gi, '$1[已隐藏]')
    .replace(/(https?:\/\/)[^/@\s]+:[^/@\s]+@/gi, '$1[已隐藏]@')
    .replace(/([?&](?:key|token|api_key|access_token)=)[^&#\s]+/gi, '$1[已隐藏]');
}
function redactSecrets(value, depth = 0) {
  if (depth > 12) return '[深度已限制]';
  if (typeof value === 'string') return maskSecrets(value);
  if (Array.isArray(value)) return value.map((x) => redactSecrets(x, depth + 1));
  if (value && typeof value === 'object') {
    const out = {};
    Object.entries(value).forEach(([key, child]) => {
      out[key] = /(?:api.?key|access.?token|password|secret|authorization|credential)/i.test(key)
        ? '[已隐藏]' : redactSecrets(child, depth + 1);
    });
    return out;
  }
  return value;
}
const safeStringify = (value, space = 2) => JSON.stringify(redactSecrets(value), null, space);

let toastTimer = null;
function toast(msg, ms = 4200) {
  const el = $('#toast');
  el.textContent = maskSecrets(msg);
  el.classList.remove('hidden');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.add('hidden'), ms);
}

let modalReturnFocus = null;
function modal(title, bodyHtml) {
  modalReturnFocus = document.activeElement;
  $('#modal-title').textContent = title;
  $('#modal-body').innerHTML = bodyHtml;
  associateLabels($('#modal-body'));
  $('#modal').classList.remove('hidden');
  document.body.classList.add('modal-open');
  requestAnimationFrame(() => ($('#modal-body').querySelector('input,select,textarea,button,[tabindex="0"]') || $('#modal-close')).focus());
}
const closeModal = () => {
  $('#modal').classList.add('hidden');
  document.body.classList.remove('modal-open');
  if (modalReturnFocus && modalReturnFocus.isConnected) modalReturnFocus.focus();
};
$('#modal-close').onclick = closeModal;
$('#modal').onclick = (e) => { if (e.target.id === 'modal') closeModal(); };
document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape' && !$('#modal').classList.contains('hidden')) { closeModal(); return; }
  if (e.key !== 'Tab' || $('#modal').classList.contains('hidden')) return;
  const focusables = $$('button:not(:disabled),a[href],input:not(:disabled),select:not(:disabled),textarea:not(:disabled),[tabindex="0"]', $('#modal'));
  if (!focusables.length) return;
  const first = focusables[0], last = focusables[focusables.length - 1];
  if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
  else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
});
const pageHeader = (title, description = '', actions = '') => `<header class="page-header"><div><div class="row"><button class="mobile-menu" id="mobile-menu" aria-label="打开导航">☰</button><h1>${esc(title)}</h1></div>${description ? `<p>${esc(description)}</p>` : ''}</div>${actions ? `<div class="page-actions">${actions}</div>` : ''}</header>`;
$('#nav-close').onclick = () => setMobileNav(false);
$('#nav-scrim').onclick = () => setMobileNav(false);
function setMobileNav(open) {
  $('#sidebar').classList.toggle('open', open);
  $('#nav-scrim').classList.toggle('open', open);
}
document.addEventListener('click', (e) => {
  if (e.target.closest('#mobile-menu')) setMobileNav(true);
  if (e.target.closest('#nav a')) setMobileNav(false);
});
const statusPill = (s) => {
  const key = String(s || '').toLowerCase();
  const cls = { pass: 'pass', clear: 'pass', fail: 'fail', detected: 'fail', warn: 'warnstatus', review: 'warnstatus', error: 'error', inconclusive: 'inconclusive', insufficient: 'inconclusive', skipped: 'inconclusive', partial: 'warnstatus', queued: 'info', running: 'info', completed: 'info', finished: 'info', done: 'info', failed: 'error', canceled: 'info', cancelled: 'info' }[key] || 'inconclusive';
  const label = { pass: '未见异常', clear: '未见异常', fail: '发现异常', detected: '发现异常', warn: '检测到差异', review: '检测到差异', error: '未完成', inconclusive: '证据不足', insufficient: '证据不足', skipped: '未完成', partial: '部分完成', queued: '排队中', running: '检测中', completed: '已结束', finished: '已结束', done: '已结束', failed: '未完成', canceled: '已取消', cancelled: '已取消' }[key] || '证据不足';
  return `<span class="pill ${cls}">${esc(label)}</span>`;
};
const itemStatusPill = (status) => ['warn', 'review'].includes(String(status || '').toLowerCase()) ? '' : statusPill(status);
const conclusionText = (summary, status) => {
  const value = String((summary && (summary.overall_status || summary.conclusion)) || status || '').toLowerCase();
  const aliases = { pass: 'pass', passed: 'pass', clean: 'pass', no_anomaly: 'pass', no_anomalies: 'pass', fail: 'fail', failed: 'fail', anomaly: 'fail', anomaly_found: 'fail', found_anomaly: 'fail', detected: 'fail', warn: 'warn', review: 'warn', needs_review: 'warn', partial: 'warn', inconclusive: 'inconclusive', insufficient_evidence: 'inconclusive', evidence_insufficient: 'inconclusive', insufficient: 'inconclusive', not_completed: 'error', incomplete: 'error', error: 'error', canceled: 'canceled', cancelled: 'canceled', running: 'running', queued: 'queued' };
  return aliases[value] || 'inconclusive';
};
const sevPill = (s) => {
  const cls = { info: 'info', low: 'info', medium: 'warn', high: 'bad', critical: 'crit' }[s] || 'info';
  return `<span class="pill ${cls}">${esc(s)}</span>`;
};

/* --------------------------------------------------------------- router */
const routes = {};
// 参数化路由：#/<name>/<arg> 形式 → 实际注册的视图名。
// 只有“hash 名与注册名不一致”的才需要写进这张表；其余视图按 hash 名直接分发。
//   #/runs        → routes.runs（列表，无参数）
//   #/runs/<id>   → routes.runsDetail（详情）
const PARAM_ROUTES = { runs: 'runsDetail' };
let currentRunId = null;
let activeRouteToken = 0;
let pollTimer = null;
let runRefreshBusy = false;

window.addEventListener('hashchange', route);
window.addEventListener('load', route);

// 拆 hash：
//   #/targets?instance_id=3&enabled=false → {name:'targets', arg:undefined, query}
//   #/runs/61                             → {name:'runs',    arg:'61',      query}
function parseHash(hash) {
  const raw = String(hash || '').replace(/^#\/?/, '') || 'dashboard';
  const [path, query] = raw.split('?');
  const parts = path.split('/').filter(Boolean);
  return { name: parts[0] || 'dashboard', arg: parts[1], query: new URLSearchParams(query || '') };
}

// hash 名 → 注册视图名：带参数的路由查 PARAM_ROUTES（runs/3 → runsDetail），
// 其余原样返回；未注册的名字由 route() 兜底到 dashboard。
function resolveView(name, arg) {
  if (arg != null && PARAM_ROUTES[name]) return PARAM_ROUTES[name];
  return name;
}

function route() {
  // 视图名与查询串分开：筛选条件放在 hash 查询串里（#/targets?instance_id=3），
  // 刷新 / 复制链接后仍然保持。
  const { name, arg, query } = parseHash(location.hash);
  const routeToken = ++activeRouteToken;
  stopArtifactPreviews();
  $$('#nav a').forEach((a) => a.classList.toggle('active', a.dataset.view === name));
  if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
  const view = resolveView(name, arg);
  if (view !== 'runsDetail') currentRunId = null;
  const fn = routes[view] || routes.dashboard;
  fn(arg, query, routeToken);
}

/* --------------------------------------------------------------- dashboard */
const CORE_SUITE = ['fingerprint', 'injection', 'token_audit', 'cache', 'iq'];
const CORE_PRESET = { id: 'core', title: '核心检测（5 项）', description: '指纹、提示/system prompt 注入、token 注入（输入/输出膨胀与隐藏开销）、缓存注入与基础能力。默认 80 次请求上限。', suite: CORE_SUITE, options: { max_requests: 80 } };
let presetCatalogPromise = null;
function loadPresets() {
  if (!presetCatalogPromise) presetCatalogPromise = api('/api/presets').then((d) => (d.presets || d || []).filter((p) => p && p.id))
    .catch(() => [CORE_PRESET]);
  return presetCatalogPromise;
}
function corePreset(presets) {
  const matchesCore = (preset) => Array.isArray(preset?.suite) && CORE_SUITE.every((id) => preset.suite.includes(id));
  const selected = (presets || []).find((preset) => preset.id === 'core' && matchesCore(preset))
    || (presets || []).find(matchesCore);
  if (!selected) return CORE_PRESET;
  const staleLabel = (value) => /隐藏计费|billing|6\s*项|六项/i.test(String(value || ''));
  return { ...selected, suite: CORE_SUITE,
    title: !selected.title || staleLabel(selected.title) ? CORE_PRESET.title : selected.title,
    description: !selected.description || staleLabel(selected.description) ? CORE_PRESET.description : selected.description,
    options: { ...(selected.options || {}), max_requests: 80 } };
}

let dashboardRequestSerial = 0;
routes.dashboard = async (_arg, query, routeToken = activeRouteToken) => {
  const main = $('#main');
  main.innerHTML = `${pageHeader('总览', '按核心检测套件检查模型指纹、注入特征与基础能力。')}
    <section class="card hero-card">
      <div class="eyebrow">默认方案 · 核心检测</div><h2>执行 5 类上游检测</h2>
      <p class="hero-copy">覆盖行为指纹、提示与 system prompt 注入、token 注入（输入/输出膨胀与隐藏开销）、缓存注入与基础能力。不适用的检查会标记跳过；上游不可用时报「未完成」而不是伪装成证据不足，计量缺失时不会用 0 分冒充通过。</p>
      <div class="core-list"><span class="core-chip">指纹</span><span class="core-chip">提示 / system prompt 注入</span><span class="core-chip">token 注入</span><span class="core-chip">缓存注入</span><span class="core-chip">基础能力</span><span class="tag">请求上限 80</span></div>
      <div class="split"><div><label for="quick-target">选择检测目标</label><select id="quick-target"><option value="">正在加载目标…</option></select></div>
        <div class="bar" style="align-self:end"><button class="primary" id="quick-run">一键核心检测</button><button id="quick-create">新建目标</button></div></div>
      <p class="field-hint">只对你选择的目标发送检测请求。可在检测设置中查看高级选项。</p>
    </section>
    <div class="grid cols4" id="kpis" style="margin-top:14px"><div class="card loading-state">正在读取概况…</div></div>
    <h2>最近结果</h2><div class="card" id="recent-runs"><div class="loading-state">正在加载运行记录…</div></div>
    <h2>近期发现</h2><div class="card" id="recent-findings"><div class="loading-state">正在加载发现…</div></div>`;
  $('#quick-create').onclick = () => newTargetModal();
  await renderDashboard(routeToken, query);
};

async function renderDashboard(routeToken = activeRouteToken, originalQuery = currentHashQuery()) {
  const requestSerial = ++dashboardRequestSerial;
  const runState = pageState('dash_runs', originalQuery);
  const findingState = pageState('dash_findings', originalQuery);
  try {
    const [instances, targetData, runs, findings, catalog, presets] = await Promise.all([
      api(pagedUrl('/api/instances', 'dash_instances', { page: 1, size: 100 })),
      api(pagedUrl('/api/targets', 'dash_targets', { page: 1, size: 100 })),
      api(pagedUrl('/api/runs', 'dash_runs', runState)),
      api(pagedUrl('/api/findings', 'dash_findings', findingState)),
      loadCheckCatalog(), loadPresets(),
    ]);
    if (requestSerial !== dashboardRequestSerial || routeToken !== activeRouteToken) return;
    const targetMeta = normalizePagedResponse(targetData, 'targets', 1, 100);
    const instanceMeta = normalizePagedResponse(instances, 'instances', 1, 100);
    const runsMeta = normalizePagedResponse(runs, 'runs', runState.page, runState.size);
    const findingsMeta = normalizePagedResponse(findings, 'findings', findingState.page, findingState.size);
    const select = $('#quick-target');
    if (select) select.innerHTML = '<option value="">选择一个目标…</option>' + targetMeta.items.map((t) => `<option value="${t.id}">${esc(t.name)} · ${esc(t.model)}</option>`).join('');
    const activeRuns = runsMeta.items.filter((r) => ['running', 'queued'].includes(r.status)).length;
    $('#kpis').innerHTML = [
      ['检测目标', targetData.total ?? targetMeta.total, `${targetData.enabled_count ?? 0} 个已启用`],
      ['已发现实例', instances.total ?? instanceMeta.total, '可从实例同步渠道'],
      ['近期运行', runsMeta.total, activeRuns ? `${activeRuns} 个正在运行（本页）` : '暂无进行中的检测（本页）'],
      ['近期发现', findingsMeta.total, '查看运行详情了解证据'],
    ].map(([k, v, note]) => `<div class="card"><div class="kpi-label">${esc(k)}</div><div class="kpi">${esc(v)}</div><div class="kpi-note">${esc(note)}</div></div>`).join('');
    $('#recent-runs').innerHTML = runsTable(runsMeta.items, catalog, { scope: 'dash_runs', query: currentHashQuery() }) + renderPagination(runsMeta, 'dash_runs', '条运行');
    $('#recent-findings').innerHTML = findingsTable(findingsMeta.items, { scope: 'dash_findings', query: currentHashQuery() }) + renderPagination(findingsMeta, 'dash_findings', '条发现');
    bindPagination($('#recent-runs'), 'dash_runs', (page, size) => { updatePageUrl('dash_runs', page, size); renderDashboard(activeRouteToken); });
    bindPagination($('#recent-findings'), 'dash_findings', (page, size) => { updatePageUrl('dash_findings', page, size); renderDashboard(activeRouteToken); });
    const runBtn = $('#quick-run');
    runBtn.onclick = async () => {
      const id = select.value;
      if (!id) { toast('请先选择检测目标'); select.focus(); return; }
      await runCoreForTarget(id, corePreset(presets));
    };
  } catch (e) {
    if (routeToken !== activeRouteToken) return;
    $('#kpis').innerHTML = `<div class="card">加载概况失败：${esc(e.message)}</div>`;
    $('#recent-runs').innerHTML = '<div class="empty-state">无法加载运行记录，请稍后重试。</div>';
    $('#recent-findings').innerHTML = '<div class="empty-state">无法加载发现，请稍后重试。</div>';
    toast('总览加载失败：' + e.message);
  }
}

function runTargetId(query = currentHashQuery()) {
  // Keep unknown/deleted IDs intact: an unresolved selection must never mean all targets.
  return query?.get('target_id') || '';
}
function targetHistoryHref(targetId, query = currentHashQuery()) {
  const next = new URLSearchParams();
  next.set('target_id', String(targetId));
  next.set('runs_page', '1');
  for (const key of ['runs_size', 'token']) {
    if (query?.has(key)) next.set(key, query.get(key));
  }
  return `#/runs?${next.toString()}`;
}
function detailHref(id, context = {}) {
  const scope = context.scope || 'runs';
  const query = new URLSearchParams();
  query.set('from', scope.startsWith('dash_') ? 'dashboard' : 'runs');
  const pageKey = scope === 'runs' ? 'runs' : scope;
  for (const key of [`${pageKey}_page`, `${pageKey}_size`, 'target_id', 'token']) {
    if (context.query?.has(key)) query.set(key, context.query.get(key));
  }
  return `#/runs/${encodeURIComponent(id)}?${query.toString()}`;
}

const runsTable = (runs, catalog, context = {}) => runs.length ? `<div class="table-wrap"><table><thead><tr>
  <th>运行</th><th>目标</th><th>运行状态</th><th>结论</th><th>开始时间</th><th></th></tr></thead><tbody>
  ${runs.map((r) => {
    const s = typeof r.summary === 'string' ? safeJson(r.summary) : (r.summary || {});
    const conclusion = conclusionText(s, r.status);
    const href = detailHref(r.id, context);
    return `<tr><td><a href="${href}">#${esc(r.id)}</a></td><td>${r.target_id != null ? `<a class="mono" href="${esc(targetHistoryHref(r.target_id, context.query))}" title="查看该目标的历史记录">#${esc(r.target_id)}</a> ` : ''}${esc(maskSecrets(r.target_name || (r.target_id != null ? '目标' : '目标未记录')))}
      <div class="small muted">${esc(suiteLabel(r.suite, catalog, 4))}</div>
      ${compactRunMetrics(s) ? `<div class="small run-metric-summary">${esc(compactRunMetrics(s))}</div>` : ''}</td>
      <td>${statusPill(r.status)}</td><td>${statusPill(conclusion)}</td>
      <td class="small muted">${fmtTs(r.started_at || r.created_at)}</td>
      <td><a href="${href}">查看详情</a></td></tr>`;
  }).join('')}</tbody></table></div>` : '<div class="empty-state">还没有运行记录。选择一个目标，即可开始核心检测。</div>';

const findingsTable = (findings, context = {}) => findings.length ? `<div class="table-wrap"><table><thead><tr>
  <th>严重程度</th><th>类别</th><th>发现内容</th><th>运行</th><th>时间</th></tr></thead><tbody>
  ${findings.map((f) => `<tr><td>${sevPill(f.severity)}</td><td><span class="tag">${esc(f.category)}</span></td>
    <td>${esc(f.title)}<div class="small muted">${esc(short(f.detail, 130))}</div></td>
    <td>${f.run_id ? `<a href="${detailHref(f.run_id, context)}">#${f.run_id}</a>` : '-'}</td>
    <td class="small muted">${fmtTs(f.created_at)}</td></tr>`).join('')}</tbody></table></div>`
  : '<div class="empty-state">暂无发现。没有发现不等于完整通过，请结合检测覆盖情况查看结果。</div>';


const safeJson = (t) => { try { return JSON.parse(t); } catch (e) { return {}; } };

const REPORT_CARD_IDS = ['fingerprint', 'injection', 'token_audit', 'cache', 'iq'];
const OPTIONAL_REPORT_CARD_IDS = ['pelican'];
const REPORT_CARD_LABELS = {
  fingerprint: '行为指纹匹配率', injection: '注入规模',
  token_audit: '输入 / 输出膨胀', cache: '缓存注入', iq: '基础能力', pelican: '鹈鹕骑自行车',
};
const REPORT_CHECK_TITLES = {
  fingerprint: '行为指纹检测', injection: '提示与 system prompt 注入检测',
  token_audit: 'Token 注入检测', cache: '缓存注入检测',
  iq: '基础能力检测', pelican: '鹈鹕骑自行车',
};
const reportRows = (display, checkId) => {
  const rows = Array.isArray(display?.rows) ? display.rows.filter((row) => row && typeof row === 'object') : [];
  if (checkId !== 'iq') return rows;
  return rows.filter((row) => ['fail', 'failed', 'error', 'incorrect', 'not_passed'].includes(String(row.status || '').toLowerCase()));
};
function cancelledCheckIds(summary) {
  const items = Array.isArray(summary?.cancelled_checks) ? summary.cancelled_checks : [];
  return new Set(items.map((item) => String(item?.check_id || '')).filter(Boolean));
}
function reportCardItems(summary, results = []) {
  const cards = Array.isArray(summary?.cards) ? summary.cards : [];
  const summaryResults = Array.isArray(summary?.checks) ? summary.checks : [];
  // Checks with no data source must not leave an empty card in the overview.
  const cancelled = cancelledCheckIds(summary);
  const checkIds = REPORT_CARD_IDS.filter((checkId) => !cancelled.has(checkId));
  checkIds.push(...OPTIONAL_REPORT_CARD_IDS.filter((checkId) => !cancelled.has(checkId)
    && [...cards, ...results, ...summaryResults].some((item) => item?.check_id === checkId)));
  return checkIds.map((checkId) => {
    const result = results.find((item) => item && item.check_id === checkId)
      || summaryResults.find((item) => item && item.check_id === checkId);
    const summaryCard = cards.find((item) => item && item.check_id === checkId);
    const display = summaryCard?.display || summaryCard || result?.display || null;
    return { checkId, display, result };
  });
}
function displayNumber(value) {
  const number = Number(value);
  if (!Number.isFinite(number)) return String(value);
  return Number.isInteger(number) ? String(number) : String(Number(number.toFixed(2)));
}
function reportValue(display, { signedPercent = false, approximateToken = false } = {}) {
  if (!display || display.value == null || display.value === '') {
    // Explain unavailable measurements rather than implying a numeric zero.
    if (display?.placeholder) return display.placeholder;
    if (display && !display.unit && display.label && !['inconclusive', 'error', 'skipped'].includes(display.status)) return display.label;
    return display?.estimated ? '无法估算' : '未测';
  }
  const value = displayNumber(display.value);
  const number = Number(display.value);
  const unit = String(display.unit || '');
  const signed = unit === '%' && signedPercent && Number.isFinite(number) && number >= 0 ? `+${value}` : value;
  if (unit === '%') return `${signed}%`;
  if (unit === 'token') return `${(display.estimated || approximateToken) ? '≈' : ''}${value} token`;
  if (unit === '/100') return `${value}/100`;
  return `${value}${unit}`;
}
function reportRowLabel(label) {
  const value = String(label || '数值');
  const normalized = value.toLowerCase().replace(/[ _-]+/g, ' ').trim();
  const labels = {
    input: '输入', prompt: '输入', 'input tokens': '输入', 'prompt tokens': '输入',
    'input inflation': '输入膨胀', 'input expansion': '输入膨胀', 'prompt inflation': '输入膨胀',
    output: '输出', completion: '输出', 'output tokens': '输出', 'completion tokens': '输出',
    'output inflation': '输出膨胀', 'output expansion': '输出膨胀', 'completion inflation': '输出膨胀',
    question: '问题', answer: '回答', capability: '能力',
  };
  return labels[normalized] || value;
}
function rowValueIsNumeric(row) {
  const value = row?.value;
  if (typeof value === 'number') return Number.isFinite(value);
  return typeof value === 'string' && value.trim() !== '' && Number.isFinite(Number(value));
}
function rowUnitForDisplay(row, display) {
  // Text rows such as "claude%" are labels, not percentages. Only numeric
  // values inherit the card unit when the row has no explicit unit.
  if (!rowValueIsNumeric(row)) return '';
  if (row.unit !== undefined && row.unit !== null) return row.unit;
  return display?.unit || '';
}
function reportRowsHtml(display, checkId) {
  const rows = reportRows(display, checkId);
  if (!rows.length) return '';
  return `<div class="report-rows">${rows.map((row) => {
    const unit = rowUnitForDisplay(row, display);
    const rowDisplay = { ...row, unit };
    const approximateToken = unit === 'token' && (display?.estimated || row.estimated || row.status === 'estimated');
    return `<div class="report-row"><span>${esc(reportRowLabel(row.label))}</span><b>${esc(reportValue(rowDisplay, { signedPercent: checkId === 'token_audit', approximateToken }))}</b></div>`;
  }).join('')}</div>`;
}
function overviewCardValue(display, checkId) {
  const rows = checkId === 'token_audit' ? reportRows(display, checkId).filter((row) => rowUnitForDisplay(row, display) === '%') : [];
  if (rows.length) {
    return `<div class="report-pairs">${rows.map((row) => {
      const unit = rowUnitForDisplay(row, display) || '%';
      return `<div><span>${esc(reportRowLabel(row.label))}</span><b>${esc(reportValue({ ...row, unit }, { signedPercent: true, approximateToken: unit === 'token' }))}</b></div>`;
    }).join('')}</div>`;
  }
  return `<div class="report-value">${esc(reportValue(display, { signedPercent: checkId === 'token_audit', approximateToken: checkId === 'injection' }))}</div>`;
}
function overviewCard(item) {
  const { checkId, display, result } = item;
  if (checkId === 'pelican') return pelicanOverviewCard(result, display);
  const title = REPORT_CARD_LABELS[checkId];
  const label = checkId === 'fingerprint' ? REPORT_CARD_LABELS.fingerprint : display?.label;
  const status = display?.status || result?.status || 'inconclusive';
  const detail = display?.detail || '';
  return `<article class="card report-overview-card"><div class="kpi-label">${esc(title)}</div>
    ${label && label !== title ? `<div class="small report-label">${esc(label)}</div>` : ''}
    ${overviewCardValue(display, checkId)}<div class="report-card-foot">${itemStatusPill(status)}${display?.estimated ? '<span class="small muted">估算值</span>' : ''}</div>
    ${detail ? `<div class="kpi-note">${esc(short(maskSecrets(detail), 110))}</div>` : ''}</article>`;
}
function compactRunMetrics(summary) {
  return reportCardItems(summary).filter(({ display }) => display).map(({ checkId, display }) => {
    if (checkId === 'pelican') return '鹈鹕骑自行车 · 生成与结构检查';
    if (checkId === 'token_audit' && reportRows(display, checkId).length) {
      const rows = reportRows(display, checkId).map((row) => {
        const unit = rowUnitForDisplay(row, display);
        return `${reportRowLabel(row.label)} ${reportValue({ ...row, unit }, { signedPercent: checkId === 'token_audit', approximateToken: unit === 'token' })}`;
      });
      return rows.join(' / ');
    }
    return `${REPORT_CARD_LABELS[checkId]} ${reportValue(display, { signedPercent: checkId === 'token_audit', approximateToken: checkId === 'injection' })}`;
  }).slice(0, 4).join(' · ');
}

/* ------------------------------------------------------------ discovery */
let instanceRequestSerial = 0;
let lastScanReport = null;
function scanCollectionHtml(key, title, values, formatter = (value) => value) {
  const items = Array.isArray(values) ? values : [];
  if (!items.length) return '';
  const scope = `scan_${key}`;
  const state = pageState(scope);
  const meta = paginateItems(items, state.page, state.size);
  return `<details open class="scan-collection"><summary>${esc(title)}（${items.length} 条）</summary>
    <pre>${esc(safeStringify(meta.items.map(formatter), 2))}</pre>${renderPagination(meta, scope, '条')}</details>`;
}
function renderScanReport(report) {
  const box = $('#scan-report');
  if (!box || !report) return;
  const lists = {
    instances: Array.isArray(report.instances) ? report.instances : [],
    files: Array.isArray(report.files) ? report.files : [],
    databases: Array.isArray(report.databases) ? report.databases : [],
    docker: Array.isArray(report.docker) ? report.docker : [],
    errors: Array.isArray(report.errors) ? report.errors : [],
  };
  box.innerHTML = `<h3>扫描结果</h3>
    <div class="small">HTTP 命中 ${lists.instances.length} · 本地文件 ${lists.files.length} · 数据库 ${lists.databases.length} · 容器 ${lists.docker.length}</div>
    ${scanCollectionHtml('instances', 'HTTP 命中', lists.instances)}
    ${scanCollectionHtml('files', '配置文件 / compose', lists.files)}
    ${scanCollectionHtml('databases', '发现的数据库', lists.databases, (d) => ({ path: d.path, panel: d.panel_kind, channels: (d.channels || []).length, tables: (d.tables || []).slice(0, 10) }))}
    ${scanCollectionHtml('docker', '容器', lists.docker)}
    ${lists.errors.length ? scanCollectionHtml('errors', '扫描错误', lists.errors, (error) => String(error)) : ''}`;
  Object.keys(lists).forEach((key) => bindPagination(box, `scan_${key}`, (page, size) => {
    updatePageUrl(`scan_${key}`, page, size);
    renderScanReport(report);
  }));
}

routes.discovery = async (_arg, query, routeToken = activeRouteToken) => {
  const main = $('#main');
  lastScanReport = null;
  main.innerHTML = `${pageHeader('实例发现', '在本机发现 new-api、one-api 与 sub2api 面板，并同步已识别的渠道。', '<a class="button-link" href="#/targets">查看检测目标</a>')}
    <div class="card"><div class="row"><button class="primary" id="scan-btn">开始扫描</button>
      <span class="small muted">端口与扫描范围可在设置中调整</span></div>
      <div class="card" id="scan-report" style="margin-top:14px"><div class="muted">尚未扫描</div></div></div>
    <h2>已发现实例</h2><div class="card" id="instances"><div class="loading-state">正在加载实例…</div></div>`;
  $('#scan-btn').onclick = async () => {
    const btn = $('#scan-btn');
    btn.disabled = true; btn.textContent = '扫描中…';
    try {
      const report = await api('/api/discovery/scan', { method: 'POST', body: {} });
      if (routeToken !== activeRouteToken) return;
      lastScanReport = report;
      renderScanReport(report);
      renderInstances(routeToken);
    } catch (e) { if (routeToken === activeRouteToken) toast('扫描失败：' + e.message); }
    btn.disabled = false; btn.textContent = '开始扫描';
  };
  await renderInstances(routeToken, query);
};

async function renderInstances(routeToken = activeRouteToken, query = currentHashQuery()) {
  const box = $('#instances');
  if (!box) return;
  const serial = ++instanceRequestSerial;
  const state = pageState('instances', query);
  try {
    const data = await api(pagedUrl('/api/instances', 'instances', state));
    if (serial !== instanceRequestSerial || routeToken !== activeRouteToken) return;
    const meta = normalizePagedResponse(data, 'instances', state.page, state.size);
    const instances = meta.items;
    if (meta.server && (meta.page !== state.page || meta.page_size !== state.size)) updatePageUrl('instances', meta.page, meta.page_size);
    if (!instances.length) {
      box.innerHTML = `<div class="empty-state">未发现实例。可点击「开始扫描」，或直接在检测目标中手工创建。</div>${renderPagination(meta, 'instances', '个实例')}`;
      bindPagination(box, 'instances', (page, size) => { updatePageUrl('instances', page, size); renderInstances(activeRouteToken); });
      return;
    }
    box.innerHTML = `<div class="table-wrap"><table><thead><tr><th>类型</th><th>地址</th><th>标题 / 版本</th><th>渠道数</th><th>来源</th><th>操作</th></tr></thead><tbody>
      ${instances.map((i) => `<tr>
        <td><span class="tag">${esc(i.kind)}</span></td>
        <td class="mono">${esc(maskSecrets(i.base_url))}</td>
        <td>${esc(i.title || '-')} <span class="small muted">${esc(i.version || '')}</span></td>
        <td>${i.channel_count ?? 0}</td>
        <td class="small muted">${esc(i.source)}</td>
        <td><div class="row-actions">
          <button data-act="sync" data-id="${i.id}">同步渠道</button>
          <button data-act="accounts" data-id="${i.id}">账户直连</button>
          <button data-act="targets" data-id="${i.id}">批量建目标</button>
          <button data-act="proto" data-id="${i.id}">协议诊断</button>
          <button class="danger" data-act="del" data-id="${i.id}">删除</button>
        </div></td></tr>`).join('')}</tbody></table></div>${renderPagination(meta, 'instances', '个实例')}`;
    $$('#instances button[data-act]').forEach((b) => b.onclick = () => instanceAction(b.dataset.act, b.dataset.id));
    bindPagination(box, 'instances', (page, size) => { updatePageUrl('instances', page, size); renderInstances(activeRouteToken); });
  } catch (e) {
    if (serial === instanceRequestSerial && routeToken === activeRouteToken) box.innerHTML = `<div class="muted">加载失败：${esc(e.message)}</div>`;
  }
}

async function instanceAction(act, id) {
  if (act === 'del') {
    if (!confirm('删除该实例及其渠道记录？')) return;
    await api(`/api/instances/${id}`, { method: 'DELETE' });
    renderInstances(); return;
  }
  if (act === 'sync') {
    modal('同步渠道', `<p class="small muted">如面板需要登录，请填写管理员账号（仅保存在本机数据库中）。</p>
      <label>用户名</label><input id="s-user" placeholder="root" />
      <label>密码</label><input id="s-pass" type="password" />
      <label>或 访问令牌</label><input id="s-token" placeholder="admin access token" />
      <div class="bar"><button class="primary" id="s-go">开始同步</button></div>
      <pre id="s-out"></pre>`);
    $('#s-go').onclick = async () => {
      $('#s-out').textContent = '同步中…';
      try {
        const res = await api(`/api/instances/${id}/sync`, { method: 'POST', body: {
          username: $('#s-user').value, password: $('#s-pass').value, access_token: $('#s-token').value } });
        $('#s-out').textContent = safeStringify(res, 2);
        renderInstances();
      } catch (e) { $('#s-out').textContent = '失败：' + e.message; }
    };
    return;
  }
  if (act === 'proto') {
    let logSnapshot = [];
    let logWindowLimit = 20;
    modal('协议诊断', `<div class="row">
      <button data-a="pricing">价格表</button><button data-a="balance">余额</button>
      <button data-a="logs">最近日志</button>
      <label class="small">日志窗口上限 <select id="p-log-limit"><option>20</option><option>50</option><option>100</option></select></label>
    </div><div id="p-window-note" class="field-hint">日志只读取适配器返回的最近窗口，不代表全量日志。</div>
    <pre id="p-out">选择上面的按钮…</pre><div id="p-log-list"></div>`);
    const renderLogs = () => {
      const box = $('#p-log-list');
      if (!box) return;
      if (!logSnapshot.length) { box.innerHTML = '<div class="muted">该窗口没有日志。</div>'; return; }
      const meta = paginateItems(logSnapshot, pageState('logs').page, pageState('logs').size);
      box.innerHTML = `<div class="small muted">已加载适配器最近窗口：最多 ${logWindowLimit} 条；当前快照 ${logSnapshot.length} 条。窗口之外的日志未读取，不称为全量。</div>
        <pre>${esc(safeStringify(meta.items, 2))}</pre>${renderPagination(meta, 'logs', '条日志')}`;
      bindPagination(box, 'logs', (page, size) => { updatePageUrl('logs', page, size); renderLogs(); });
    };
    const loadAction = async (action) => {
      $('#p-out').textContent = '请求中…';
      $('#p-log-list').innerHTML = '';
      try {
        const limit = Number($('#p-log-limit')?.value) || 20;
        const res = await api(`/api/instances/${id}/adapter_call`, { method: 'POST', body: { action, limit } });
        if (action !== 'logs') { $('#p-out').textContent = safeStringify(res, 2).slice(0, 20000); return; }
        const data = res.data;
        logSnapshot = Array.isArray(data) ? data : (Array.isArray(data?.logs) ? data.logs : (Array.isArray(data?.items) ? data.items : []));
        logWindowLimit = limit;
        $('#p-out').textContent = '';
        renderLogs();
      } catch (e) { $('#p-out').textContent = '失败：' + e.message; }
    };
    $$('#modal-body button[data-a]').forEach((b) => b.onclick = () => loadAction(b.dataset.a));
    return;
  }
  if (act === 'accounts') {
    // Read base_url + key from the panel's own accounts and probe the UPSTREAM
    // directly — no panel-issued key needed. The account list itself is paged.
    let accountLoadSerial = 0;
    modal('账户直连检测（读取账户内 base_url + key）', `<div class="muted small">
      从面板账户池读取上游地址与凭据，直接对上游端点检测（不经过中转、不需要面板 Key）。
      凭据只在本地使用，列表里一律打码。</div>
      <label>限定模型（留空=用账户声明的第一个模型）</label><input id="a-model" placeholder="gpt-4o-mini" />
      <label>最多处理账户数</label><input id="a-limit" type="number" value="20" />
      <label>面板凭据（可选：管理员密钥 / 账号密码，仅用于本次读取）</label>
      <input id="a-key" placeholder="admin-… 或 sk-（留空则用已保存的凭据/数据库通道）" />
      <input id="a-user" placeholder="用户名（可选）" /><input id="a-pass" type="password" placeholder="密码（可选）" />
      <label class="small"><input type="checkbox" id="a-run" /> 建好目标后立即运行完整套件</label>
      <div class="bar"><button class="primary" id="a-load">① 查看账户</button>
        <button id="a-go">② 建目标 / 运行</button></div>
      <div id="a-out" class="small muted">先点「查看账户」…</div><div id="a-list"></div>`);
    const credsBody = () => ({ admin_key: $('#a-key').value,
                              username: $('#a-user').value, password: $('#a-pass').value });
    const renderAccounts = (data, state) => {
      const list = $('#a-list');
      if (!list) return;
      const meta = normalizePagedResponse(data, 'accounts', state.page, state.size);
      const accounts = meta.items;
      const rows = accounts.map((account) => `<tr>
        <td class="mono">${esc(account.id || '-')}</td><td>${esc(account.name || '-')}<div class="small muted">${esc(account.platform || account.type || '')}</div></td>
        <td>${esc(account.status || '-')}</td><td class="mono small">${esc(maskSecrets(account.base_url || '-'))}</td>
        <td class="mono small">${esc(maskSecrets(account.api_key_masked || '-'))}</td>
        <td>${account.probeable ? '<span class="pill pass">可检测</span>' : '<span class="pill inconclusive">不可检测</span>'}<div class="small muted">${esc(account.reason || '')}</div></td>
        <td class="small">${esc((account.models || []).join(', ') || '-')}</td></tr>`).join('');
      list.innerHTML = accounts.length ? `<div class="table-wrap"><table><thead><tr><th>ID</th><th>账户</th><th>状态</th><th>上游地址</th><th>Key</th><th>直连</th><th>模型</th></tr></thead><tbody>${rows}</tbody></table></div>${renderPagination(meta, 'accounts', '个账户')}`
        : `<div class="empty-state">当前窗口没有账户。</div>${renderPagination(meta, 'accounts', '个账户')}`;
      bindPagination(list, 'accounts', (page, size) => { updatePageUrl('accounts', page, size); loadAccounts({ page, size }); });
      $('#a-out').textContent = `适配器：${data.adapter || '未知'} · 当前 ${accounts.length} 个 · 共 ${meta.total} 个`;
    };
    const loadAccounts = async (override) => {
      const state = override || pageState('accounts');
      const serial = ++accountLoadSerial;
      $('#a-out').textContent = '读取中…';
      try {
        const res = await api(pagedUrl(`/api/instances/${id}/accounts`, 'accounts', state),
                              { method: 'POST', body: credsBody() });
        if (serial !== accountLoadSerial || !$('#a-list')) return;
        renderAccounts(res, state);
      } catch (e) { if (serial === accountLoadSerial && $('#a-out')) $('#a-out').textContent = '失败：' + e.message; }
    };
    $('#a-load').onclick = () => loadAccounts();
    $('#a-go').onclick = async () => {
      $('#a-out').textContent = '处理中…';
      try {
        const res = await api(`/api/instances/${id}/accounts_targets`, { method: 'POST', body: {
          ...credsBody(),
          model: $('#a-model').value, limit: Number($('#a-limit').value) || 20,
          run: $('#a-run').checked } });
        $('#a-out').textContent = safeStringify(res, 2).slice(0, 20000);
        if (res.run_ids && res.run_ids.length) toast(`已启动 ${res.run_ids.length} 个运行`);
      } catch (e) { $('#a-out').textContent = '失败：' + e.message; }
    };
    return;
  }
  if (act === 'targets') {
    let channelLoadSerial = 0;
    let channelModels = [];
    modal('批量创建检测目标', `<div id="b-channels" class="small muted">正在加载渠道…</div>
      <label>数据面地址（通常与面板同地址）</label><input id="b-url" placeholder="http://127.0.0.1:3000" />
      <label>用于检测的 API Key</label><input id="b-key" placeholder="sk-... （在面板创建，或留空仅测连通）" />
      <label>协议</label><select id="b-proto"><option value="openai_chat">openai_chat</option><option value="anthropic_messages">anthropic_messages</option></select>
      <label>每个渠道最多取几个模型</label><input id="b-max" type="number" value="2" />
      <label>选择模型（可多选，留空=全部）</label>
      <select id="b-models" multiple size="8" style="height:auto"></select>
      <div class="bar"><button class="primary" id="b-go">创建</button></div><pre id="b-out"></pre>`);
    const renderChannels = (data, state) => {
      const box = $('#b-channels');
      if (!box) return;
      const meta = normalizePagedResponse(data, 'channels', state.page, state.size);
      const channels = meta.items;
      const rows = channels.map((channel) => `<tr><td>${esc(channel.id ?? '-')}</td><td>${esc(channel.name || channel.remote_id || '-')}</td>
        <td class="small">${esc(channel.type || channel.platform || '-')}</td><td class="small">${esc((channel.models || []).join(', ') || '-')}</td>
        <td class="small">${channel.enabled === false ? '停用' : '启用'}</td></tr>`).join('');
      box.innerHTML = channels.length ? `<div class="small muted">渠道 ${meta.total} 个，当前页 ${channels.length} 个</div><div class="table-wrap"><table><thead><tr><th>ID</th><th>名称</th><th>类型</th><th>模型</th><th>状态</th></tr></thead><tbody>${rows}</tbody></table></div>${renderPagination(meta, 'channels', '个渠道')}`
        : `<div class="empty-state">没有渠道。</div>${renderPagination(meta, 'channels', '个渠道')}`;
      bindPagination(box, 'channels', (page, size) => { updatePageUrl('channels', page, size); loadChannels({ page, size }); });
    };
    const loadChannels = async (override) => {
      const state = override || pageState('channels');
      const serial = ++channelLoadSerial;
      try {
        const res = await api(pagedUrl(`/api/instances/${id}/channels`, 'channels', state));
        if (serial !== channelLoadSerial || !$('#b-channels')) return;
        const meta = normalizePagedResponse(res, 'channels', state.page, state.size);
        renderChannels(res, state);
        if (meta.server && (meta.page !== state.page || meta.page_size !== state.size)) updatePageUrl('channels', meta.page, meta.page_size);
      } catch (e) { if (serial === channelLoadSerial && $('#b-channels')) $('#b-channels').innerHTML = `<div class="field-error">渠道加载失败：${esc(e.message)}</div>`; }
    };
    try {
      const [instData, allChannels] = await Promise.all([
        api(pagedUrl('/api/instances', 'modal_instances', { page: 1, size: 100 })),
        fetchAllPages(`/api/instances/${id}/channels`, 'channels'),
      ]);
      const inst = (instData.instances || []).find((x) => String(x.id) === String(id));
      if (inst && $('#b-url')) $('#b-url').value = inst.base_url || '';
      channelModels = [...new Set((allChannels.channels || []).flatMap((channel) => channel.models || []))];
      if ($('#b-models')) $('#b-models').innerHTML = channelModels.map((model) => `<option>${esc(model)}</option>`).join('');
    } catch (e) { if ($('#b-out')) $('#b-out').textContent = '渠道/实例读取失败：' + e.message; }
    await loadChannels();
    $('#b-go').onclick = async () => {
      const modelsSel = Array.from($('#b-models').selectedOptions).map((o) => o.value);
      try {
        const res = await api('/api/targets/bulk_from_instance', { method: 'POST', body: {
          instance_id: Number(id), base_url: $('#b-url').value, api_key: $('#b-key').value,
          protocol: $('#b-proto').value, models: modelsSel,
          max_models_per_channel: Number($('#b-max').value) || 2 } });
        $('#b-out').textContent = `已创建 ${res.count} 个目标\n` + safeStringify((res.created || []).slice(0, 20), 2);
        toast(`已创建 ${res.count} 个目标`);
      } catch (e) { $('#b-out').textContent = '失败：' + e.message; }
    };
  }
}

/* -------------------------------------------------------------- targets */
// 视图状态：筛选条件与 URL hash 保持同步（#/targets?instance_id=3&enabled=false），
// 勾选集合只活在内存里，重新筛选时自动收敛到可见目标。
const TARGET_FILTER_FIELDS = ['instance_id', 'account_type', 'account', 'enabled', 'source', 'q'];
let targetFilters = {};
let targetFacets = { instances: [], account_types: [], accounts: [], sources: [] };
let targetSelection = new Set();
let targetVisibleIds = [];
let targetTotal = 0;
let targetInputTimer = null;
let targetRequestSerial = 0;

function targetQueryString(filters) {
  const q = new URLSearchParams();
  TARGET_FILTER_FIELDS.forEach((k) => {
    const v = filters[k];
    if (v !== undefined && v !== null && v !== '') q.set(k, v);
  });
  return q.toString();
}

function readTargetFilters() {
  const raw = location.hash.replace(/^#\/?/, '');
  const q = new URLSearchParams(raw.split('?')[1] || '');
  const out = {};
  TARGET_FILTER_FIELDS.forEach((k) => { const v = q.get(k); if (v) out[k] = v; });
  return out;
}

// 筛选变化：只重渲染结果表（不动筛选栏），URL 用 replaceState 同步，
// 因此输入框不会被打断、刷新后条件仍在。
function applyTargetFilters(filters) {
  if (targetQueryString(targetFilters) !== targetQueryString(filters)) targetSelection = new Set();
  targetFilters = { ...filters };
  // 先同步控件再异步取数：否则"重置筛选"后紧接着改另一个下拉框时，
  // 会从还留着旧值的输入框里把已清掉的条件读回来。
  syncTargetFilterControls();
  const parsed = parseHash(location.hash);
  const query = parsed.query;
  TARGET_FILTER_FIELDS.forEach((key) => query.delete(key));
  Object.entries(targetFilters).forEach(([key, value]) => {
    if (value !== undefined && value !== null && value !== '') query.set(key, value);
  });
  query.delete('targets_page'); query.delete('targets_size');
  const targetHash = '#/targets' + (query.toString() ? '?' + query.toString() : '');
  history.replaceState(null, '', targetHash);
  renderTargets(activeRouteToken);
}

function ensureOption(sel, value, label) {
  if (!value || !sel) return;
  if (Array.from(sel.options).some((o) => o.value === value)) return;
  sel.insertAdjacentHTML('beforeend', `<option value="${esc(value)}">${esc(label || value)}</option>`);
}

// 用后端返回的 facets 填充下拉框（只列实际出现过的值）；文本输入框在聚焦时不动。
function syncTargetFilterControls() {
  const cur = targetFilters;
  const inst = $('#f-instance');
  if (inst) {
    inst.innerHTML = '<option value="">全部实例</option>' + (targetFacets.instances || []).map((i) =>
      `<option value="${esc(String(i.id))}">${esc(`#${i.id} ${i.kind || ''} ${i.base_url || ''}`.trim())}</option>`).join('');
    ensureOption(inst, cur.instance_id, `#${cur.instance_id}`);
    inst.value = cur.instance_id || '';
  }
  const type = $('#f-account-type');
  if (type) {
    type.innerHTML = '<option value="">全部类型</option>' + (targetFacets.account_types || []).map((v) =>
      `<option value="${esc(v)}">${esc(v)}</option>`).join('');
    ensureOption(type, cur.account_type);
    type.value = cur.account_type || '';
  }
  const pick = $('#f-account-pick');
  if (pick) {
    pick.innerHTML = '<option value="">全部账号</option>' + (targetFacets.accounts || []).map((v) =>
      `<option value="${esc(v)}">${esc(short(v, 60))}</option>`).join('');
    ensureOption(pick, cur.account);
    pick.value = cur.account || '';
  }
  const en = $('#f-enabled');
  if (en) en.value = cur.enabled || '';
  const src = $('#f-source');
  if (src) {
    src.innerHTML = '<option value="">全部来源</option>' + (targetFacets.sources || []).map((v) =>
      `<option value="${esc(v)}">${esc(v === 'manual' ? '手工' : v)}</option>`).join('');
    ensureOption(src, cur.source);
    src.value = cur.source || '';
  }
  const q = $('#f-q');
  if (q && document.activeElement !== q) q.value = cur.q || '';
  const acc = $('#f-account');
  if (acc && document.activeElement !== acc) acc.value = cur.account || '';
}

function updateTargetSelectionUi() {
  const boxes = $$('#targets input[data-sel]');
  boxes.forEach((cb) => { cb.checked = targetSelection.has(String(cb.dataset.sel)); });
  const head = $('#tg-all');
  if (head) head.checked = boxes.length > 0 && boxes.every((cb) => cb.checked);
  const label = $('#t-selected');
  if (label) label.textContent = `已选 ${targetSelection.size} 个`;
}

routes.targets = async (_arg, query, routeToken = activeRouteToken) => {
  const main = $('#main');
  main.innerHTML = `${pageHeader('检测目标', '管理端点、API Key 与模型；支持目标筛选、批量启停、手动检测和定时任务。', '<button class="primary" id="new-target">新建目标</button>')}
    <div class="card">
      <div class="filters">
        <div><label>实例</label><select id="f-instance"></select></div>
        <div><label>账号类型</label><select id="f-account-type"></select></div>
        <div><label>账号</label><div class="rowpick">
          <select id="f-account-pick" aria-label="按账号快速筛选"></select>
          <input id="f-account" placeholder="输入账号关键字" />
        </div></div>
        <div><label>状态</label><select id="f-enabled">
          <option value="">全部</option><option value="true">已启用</option><option value="false">未启用</option></select></div>
        <div><label>来源</label><select id="f-source"></select></div>
        <div><label>关键字</label><input id="f-q" placeholder="名称 / 地址 / 模型" /></div>
        <div><label>&nbsp;</label><button id="f-reset">重置筛选</button></div>
      </div>
      <div class="bar">
        <button class="primary" id="run-all">对已启用目标运行核心检测</button>
        <span class="small muted">运行核心 5 项：指纹、提示注入、token 注入、缓存注入与基础能力；停用目标不会加入批量任务</span>
      </div>
      <div class="bar">
        <button id="sel-all">全选本页</button>
        <button id="sel-filtered">全选筛选结果</button>
        <button id="sel-none">清空选择</button>
        <button id="bulk-on">批量启用</button>
        <button id="bulk-off">批量停用</button>
        <span class="small muted" id="t-selected">已选 0 个</span>
        <span class="small" id="t-summary">加载中…</span>
      </div>
    </div>
    <div class="card" id="targets">加载中…</div>`;

  targetFilters = readTargetFilters();
  const fromControls = () => {
    const next = {};
    const put = (key, value) => { if (value) next[key] = value; };
    put('instance_id', $('#f-instance').value);
    put('account_type', $('#f-account-type').value);
    put('account', $('#f-account').value.trim());
    put('enabled', $('#f-enabled').value);
    put('source', $('#f-source').value);
    put('q', $('#f-q').value.trim());
    applyTargetFilters(next);
  };
  const debounced = () => { clearTimeout(targetInputTimer); targetInputTimer = setTimeout(fromControls, 350); };

  $('#new-target').onclick = () => newTargetModal();
  $('#run-all').onclick = runFilteredTargets;
  $('#f-reset').onclick = () => {
    // 明确清空控件（含仍处于聚焦状态的输入框），再按空条件重取。
    ['#f-instance', '#f-account-type', '#f-enabled', '#f-source', '#f-account-pick',
      '#f-account', '#f-q'].forEach((sel) => { if ($(sel)) $(sel).value = ''; });
    targetSelection = new Set();
    applyTargetFilters({});
  };
  $('#sel-all').onclick = () => { targetSelection = new Set([...targetSelection, ...targetVisibleIds]); updateTargetSelectionUi(); };
  $('#sel-filtered').onclick = () => selectAllFilteredTargets(routeToken);
  $('#sel-none').onclick = () => { targetSelection = new Set(); updateTargetSelectionUi(); };
  $('#bulk-on').onclick = () => bulkToggleTargets(true);
  $('#bulk-off').onclick = () => bulkToggleTargets(false);
  ['#f-instance', '#f-account-type', '#f-enabled', '#f-source'].forEach((sel) => { $(sel).onchange = fromControls; });
  $('#f-account-pick').onchange = () => { $('#f-account').value = $('#f-account-pick').value; fromControls(); };
  $('#f-account').oninput = debounced;
  $('#f-account').onchange = fromControls;
  $('#f-q').oninput = debounced;
  $('#f-q').onchange = fromControls;
  await renderTargets(routeToken, query);
};

async function selectAllFilteredTargets(routeToken = activeRouteToken) {
  try {
    const filters = { ...targetFilters };
    const data = await fetchAllPages('/api/targets', 'targets', filters);
    if (routeToken !== activeRouteToken || targetQueryString(filters) !== targetQueryString(targetFilters)) return;
    const ids = (data.targets || []).map((target) => String(target.id));
    targetSelection = new Set([...targetSelection, ...ids]);
    updateTargetSelectionUi();
    toast(`已选中当前筛选的 ${ids.length} 个目标，可跨页批量操作`);
  } catch (e) { toast('读取筛选结果失败：' + e.message); }
}

async function renderTargets(routeToken = activeRouteToken, query = currentHashQuery()) {
  const box = $('#targets');
  if (!box) return;
  const serial = ++targetRequestSerial;
  const state = pageState('targets', query);
  try {
    const data = await api(pagedUrl('/api/targets', 'targets', state, targetFilters));
    if (serial !== targetRequestSerial || routeToken !== activeRouteToken) return;
    const meta = normalizePagedResponse(data, 'targets', state.page, state.size);
    const targets = meta.items;
    if (meta.server && (meta.page !== state.page || meta.page_size !== state.size)) updatePageUrl('targets', meta.page, meta.page_size);
    targetFacets = data.facets || targetFacets;
    targetTotal = data.total ?? meta.total;
    targetVisibleIds = targets.map((t) => String(t.id));
    const summary = $('#t-summary');
    if (summary) {
      summary.innerHTML = `当前筛选：<b>${targetTotal}</b> 个目标，其中启用 <b>${data.enabled_count ?? 0}</b> 个 · 本页 ${targets.length} 个`;
    }
    syncTargetFilterControls();
    if (!targets.length) {
      box.innerHTML = `<div class="muted">${Object.keys(targetFilters).length
        ? '没有符合筛选条件的目标。可点「重置筛选」查看全部。'
        : '还没有目标。可从「实例发现」批量创建，或点“新建目标”。'}</div>${renderPagination(meta, 'targets', '个目标')}`;
      bindPagination(box, 'targets', (page, size) => { updatePageUrl('targets', page, size); renderTargets(activeRouteToken); });
      updateTargetSelectionUi();
      return;
    }
    const rows = targets.map((t) => {
      const x = (t.extra && typeof t.extra === 'object') ? t.extra : {};
      const accountType = x.account_type || '';
      const account = x.account_name || x.account || x.account_id || '';
      const source = x.source || 'manual';
      return `<tr class="${t.enabled ? '' : 'disabled-row'}">
        <td><input type="checkbox" data-sel="${t.id}" aria-label="选择目标 ${esc(t.name)}" /></td>
        <td>${t.id}</td>
        <td>${esc(t.name)}<div class="small muted">实例 ${t.instance_id ?? '-'} / 渠道 ${t.channel_id ?? '-'} / 来源 ${esc(source)}</div></td>
        <td class="mono">${esc(t.model)}</td><td class="small">${esc(t.protocol)}</td>
        <td class="small">${accountType ? esc(accountType) : '<span class="muted">-</span>'}</td>
        <td class="small">${account ? esc(account) : '<span class="muted">-</span>'}</td>
        <td class="mono small">${esc(maskSecrets(t.base_url))}</td>
        <td class="small">${t.has_api_key ? esc(maskSecrets(t.api_key_masked)) : '<span class="muted">无</span>'}</td>
        <td><button class="toggle ${t.enabled ? 'on' : 'off'}" data-act="toggle" data-id="${t.id}"
          title="点击${t.enabled ? '停用' : '启用'}该目标的自动检测">${t.enabled ? '已启用' : '未启用'}</button></td>
        <td class="row"><button data-act="run" data-id="${t.id}">检测</button>
          <a class="button-link" href="${esc(targetHistoryHref(t.id))}">历史记录</a>
          <button data-act="edit" data-id="${t.id}">编辑</button>
          <button data-act="sched" data-id="${t.id}">定时</button>
          <button class="danger" data-act="del" data-id="${t.id}">删除</button></td></tr>`;
    }).join('');
    box.innerHTML = `<div class="table-wrap"><table><thead><tr>
      <th><input type="checkbox" id="tg-all" title="全选当前页" aria-label="全选当前页" /></th>
      <th>#</th><th>名称</th><th>模型</th><th>协议</th><th>账号类型</th><th>账号</th>
      <th>地址</th><th>Key</th><th>启用</th><th>操作</th></tr></thead><tbody>${rows}</tbody></table></div>${renderPagination(meta, 'targets', '个目标')}`;
    $$('#targets button[data-act]').forEach((b) => b.onclick = () => targetAction(b.dataset.act, b.dataset.id, targets));
    $$('#targets input[data-sel]').forEach((cb) => cb.onchange = () => {
      if (cb.checked) targetSelection.add(cb.dataset.sel); else targetSelection.delete(cb.dataset.sel);
      updateTargetSelectionUi();
    });
    const head = $('#tg-all');
    if (head) head.onchange = () => {
      targetVisibleIds.forEach((id) => { if (head.checked) targetSelection.add(id); else targetSelection.delete(id); });
      updateTargetSelectionUi();
    };
    bindPagination(box, 'targets', (page, size) => { updatePageUrl('targets', page, size); renderTargets(activeRouteToken); });
    updateTargetSelectionUi();
  } catch (e) {
    if (serial === targetRequestSerial && routeToken === activeRouteToken) box.innerHTML = `<div class="muted">加载失败：${esc(e.message)}</div>`;
  }
}

async function runCoreForTarget(targetId, preset = CORE_PRESET) {
  const suite = Array.isArray(preset.suite) && preset.suite.length ? preset.suite : CORE_SUITE;
  try {
    const res = await api(`/api/targets/${targetId}/run`, { method: 'POST', body: {
      suite, overrides: { max_requests: Number(preset.options?.max_requests) || 80 },
    } });
    toast(`核心检测已启动 · 运行 #${res.run_id}`);
    location.hash = `#/runs/${res.run_id}`;
  } catch (e) { toast('启动失败：' + e.message); }
}

// 批量运行：只排队已启用的目标（未启用的仍可单行手动「检测」）。
async function runFilteredTargets() {
  try {
    const data = await fetchAllPages('/api/targets', 'targets', { ...targetFilters, enabled: 'true' });
    const targets = data.targets || [];
    if (!targets.length) { toast('当前筛选没有已启用的目标'); return; }
    for (const t of targets) {
      await api(`/api/targets/${t.id}/run`, { method: 'POST', body: {
        suite: CORE_SUITE, overrides: { max_requests: 80 },
      } });
    }
    toast(`已排队 ${targets.length} 个核心检测`); location.hash = '#/runs';
  } catch (e) { toast('启动失败：' + e.message); }
}

// 批量启停：优先用勾选的目标；没勾选时按当前筛选条件作用于全部命中目标。
async function bulkToggleTargets(enabled) {
  const selected = [...targetSelection].map(Number);
  let body;
  let affected;
  if (selected.length) {
    body = { target_ids: selected, enabled };
    affected = selected.length;
  } else if (Object.keys(targetFilters).length) {
    if (!targetTotal) { toast('当前筛选没有目标'); return; }
    body = { filters: { ...targetFilters }, enabled };
    affected = targetTotal;
  } else {
    toast('请先勾选目标，或用筛选条件缩小范围'); return;
  }
  if (!confirm(`确认${enabled ? '启用' : '停用'} ${affected} 个目标的自动检测？`)) return;
  try {
    const res = await api('/api/targets/bulk_toggle', { method: 'POST', body });
    toast(`已${enabled ? '启用' : '停用'} ${res.updated} 个目标（其中 ${res.changed} 个状态发生变化）`);
    targetSelection = new Set();
    renderTargets();
  } catch (e) { toast('批量操作失败：' + e.message); }
}

function newTargetModal(target) {
  const t = target || {};
  modal(target ? `编辑目标 #${t.id}` : '新建检测目标', `
    <div class="split">
      <div><label for="t-name">目标名称</label><input id="t-name" value="${esc(t.name || '')}" required /></div>
      <div><label for="t-model">上游模型名</label><input id="t-model" value="${esc(t.model || '')}" placeholder="gpt-4o-mini" required /></div>
      <div><label for="t-proto">协议</label><select id="t-proto">
        <option value="openai_chat" ${t.protocol === 'openai_chat' || !t.protocol ? 'selected' : ''}>OpenAI Chat</option>
        <option value="anthropic_messages" ${t.protocol === 'anthropic_messages' ? 'selected' : ''}>Anthropic Messages</option></select></div>
      <div><label for="t-url">数据面地址</label><input id="t-url" type="url" value="${esc(t.base_url || '')}" placeholder="http://127.0.0.1:3000/v1" required /></div>
      <div><label for="t-key">API Key</label><input id="t-key" type="password" autocomplete="new-password" value="" placeholder="${t.has_api_key ? '已保存；留空保持不变' : '输入 API Key'}" /><div class="field-hint">保存后列表只显示脱敏值。</div></div>
    </div>
    <details><summary>高级设置（兼容旧版高级检查）</summary><div class="split" style="margin-top:8px">
      <div><label for="t-family">声明家族（仅供旧版高级检查使用）</label><input id="t-family" value="${esc(t.declared_family || '')}" placeholder="openai / anthropic / google" /></div>
      <div><label for="t-tier">声明档位（仅旧版高级检查兼容，不代表检测评级）</label><select id="t-tier">
        <option value="">未设置</option>${['frontier', 'large', 'mid', 'small'].map((x) => `<option ${t.declared_tier === x ? 'selected' : ''}>${x}</option>`).join('')}</select></div>
      <div><label for="t-headers">附加请求头 JSON（可选）</label><input id="t-headers" value="${esc(JSON.stringify(t.headers || {}))}" placeholder="{}" /></div>
    </div></details>
    <div class="bar"><button class="primary" id="t-save">保存目标</button></div>`);
  $('#t-save').onclick = async () => {
    const name = $('#t-name').value.trim(), model = $('#t-model').value.trim(), url = $('#t-url').value.trim();
    if (!name || !model || !url) { toast('请填写目标名称、模型名和数据面地址'); return; }
    let parsedUrl, headers;
    try { parsedUrl = new URL(url); } catch (e) { toast('数据面地址格式不正确'); return; }
    if (!['http:', 'https:'].includes(parsedUrl.protocol)) { toast('数据面地址必须使用 HTTP 或 HTTPS'); return; }
    try { headers = JSON.parse($('#t-headers').value || '{}'); }
    catch (e) { toast('附加请求头必须是合法 JSON'); return; }
    if (!headers || Array.isArray(headers) || typeof headers !== 'object') { toast('附加请求头必须是 JSON 对象'); return; }
    const body = {
      name, model, protocol: $('#t-proto').value,
      declared_family: $('#t-family').value.trim(), declared_tier: $('#t-tier').value,
      base_url: url, headers,
    };
    const key = $('#t-key').value;
    if (key || !t.id) body.api_key = key;
    try {
      if (t.id) { await api(`/api/targets/${t.id}`, { method: 'PATCH', body }); }
      else { await api('/api/targets', { method: 'POST', body }); }
      closeModal(); renderTargets(); toast('目标已保存');
    } catch (e) { toast('保存失败：' + e.message); }
  };
}

async function targetAction(act, id, targets) {
  const t = targets.find((x) => String(x.id) === String(id));
  if (act === 'del') {
    if (!confirm(`删除目标 #${id}？`)) return;
    await api(`/api/targets/${id}`, { method: 'DELETE' }); renderTargets(); return;
  }
  if (act === 'edit') { newTargetModal(t); return; }
  if (act === 'toggle') {
    // 人工启停：只改 enabled，成功后重渲染（计数与筛选下拉一起刷新）。
    const next = !(t && t.enabled);
    try {
      await api(`/api/targets/${id}`, { method: 'PATCH', body: { enabled: next } });
      toast(`目标 #${id} 已${next ? '启用' : '停用'}`);
      renderTargets();
    } catch (e) { toast('切换失败：' + e.message); }
    return;
  }
  if (act === 'sched') {
    modal(`定时检测：${t.name}`, `<label for="sch-int">运行间隔（分钟）</label><input id="sch-int" type="number" min="1" max="525600" value="60" required />
      <p class="field-hint">默认运行核心 5 项检测：指纹、提示注入、token 注入、缓存注入与基础能力；可展开自定义。</p>
      <div id="sch-suite" class="small loading-state">正在加载检测项…</div>
      <div class="bar"><button class="primary" id="sch-go">创建定时任务</button></div><pre id="sch-out" aria-live="polite"></pre>`);
    try {
      const { checks } = await fetchAllPages('/api/checks', 'checks');
      const core = checks.filter((c) => CORE_SUITE.includes(c.check_id));
      const advanced = checks.filter((c) => !CORE_SUITE.includes(c.check_id) && !SUITE_SENTINELS.has(c.check_id));
      $('#sch-suite').innerHTML = `<div class="grid cols3">${core.map((c) => `<label class="check-option"><input type="checkbox" value="${esc(c.check_id)}" checked /> ${esc(c.title)}</label>`).join('')}</div>
        <details><summary>进阶自定义检测</summary><div class="grid cols3" style="margin-top:8px">${advanced.map((c) => `<label class="check-option"><input type="checkbox" value="${esc(c.check_id)}" /> ${esc(c.title)}</label>`).join('')}</div></details>`;
      associateLabels($('#sch-suite'));
    } catch (e) { $('#sch-suite').innerHTML = `<div class="field-error">检测项加载失败：${esc(maskSecrets(e.message))}</div>`; }
    $('#sch-go').onclick = async () => {
      const suite = $$('#sch-suite input:checked').map((i) => i.value);
      const interval = Number($('#sch-int').value);
      if (!Number.isInteger(interval) || interval < 1 || interval > 525600 || !suite.length) { toast('请检查运行间隔并至少选择一个检测项'); return; }
      try {
        await api('/api/schedules', { method: 'POST', body: { target_ids: [Number(id)], suite, interval_minutes: interval } });
        $('#sch-out').textContent = '已创建定时任务'; toast('定时任务已创建');
      } catch (e) { $('#sch-out').textContent = '创建失败：' + e.message; }
    };
    return;
  }
  if (act === 'run') {
    const [{ checks }, presets] = await Promise.all([fetchAllPages('/api/checks', 'checks'), loadPresets()]);
    const preset = corePreset(presets);
    const coreIds = new Set(preset.suite || CORE_SUITE);
    const coreChecks = checks.filter((c) => coreIds.has(c.check_id));
    const advancedChecks = checks.filter((c) => !coreIds.has(c.check_id) && !SUITE_SENTINELS.has(c.check_id));
    modal(`检测目标：${t.name}`, `<div class="card hero-card">
      <div class="eyebrow">默认方案</div><h3>${esc(preset.title || '核心检测')}</h3>
      <p class="small">${esc(preset.description || CORE_PRESET.description)}</p>
      <div class="small muted">${esc(coreChecks.map((c) => c.title).join(' · ') || 'fingerprint · injection · token_audit · cache · iq')}</div></div>
      <div class="grid cols3" style="margin-top:12px">${coreChecks.map((c) => `<label class="check-option"><input type="checkbox" value="${esc(c.check_id)}" checked />
        <span><b>${esc(c.title)}</b><span class="field-hint">${esc(c.description)}</span></span></label>`).join('')}</div>
      <details><summary>进阶自定义检测（可额外选择检测项）</summary><div class="grid cols3" style="margin-top:10px">${advancedChecks.map((c) => `<label class="check-option"><input type="checkbox" value="${esc(c.check_id)}" />
        <span><b>${esc(c.title)}</b><span class="field-hint">${esc(c.description)}</span></span></label>`).join('')}</div></details>
      <details><summary>请求预算与高级参数</summary><div class="split">
        <div><label for="r-maxreq">每目标最大请求数</label><input id="r-maxreq" type="number" min="1" max="10000" value="${Number(preset.options?.max_requests) || 80}" /></div>
        <div><label for="r-maxtok">最大 token 预算</label><input id="r-maxtok" type="number" min="1" value="400000" /></div>
      </div><p class="field-hint">后端字段保持兼容，预算只限制此次运行。</p></details>
      <div class="bar"><button class="primary" id="r-go">开始核心检测</button><span class="small muted">不会自动向外部服务运行测试以外的请求</span></div>`);
    $('#r-go').onclick = async () => {
      const suite = $$('#modal-body input[type=checkbox]:checked').map((i) => i.value);
      const maxRequests = Number($('#r-maxreq').value);
      const maxTokens = Number($('#r-maxtok').value);
      if (!suite.length) { toast('至少选择一个检测项'); return; }
      if (!Number.isInteger(maxRequests) || maxRequests < 1 || maxRequests > 10000 || !Number.isInteger(maxTokens) || maxTokens < 1) {
        toast('请检查请求数与 token 预算'); return;
      }
      try {
        const res = await api(`/api/targets/${id}/run`, { method: 'POST', body: {
          suite, overrides: { max_requests: maxRequests, max_tokens: maxTokens },
        } });
        closeModal(); toast(`已开始运行 #${res.run_id}`); location.hash = `#/runs/${res.run_id}`;
      } catch (e) { toast('启动失败：' + e.message); }
    };
  }
}

/* ----------------------------------------------------------------- runs */
// 套件展示：suite 里可能混入面板同步工具写在首位的哨兵项 panel_sync（不是检测项，
// 引擎会跳过）。展示层按 /api/checks 的已注册检测项 id 过滤；接口不可用时退化为
// 只屏蔽哨兵字面量。findings / results 自带 check_id，不依赖 suite。
const SUITE_SENTINELS = new Set(['panel_sync', 'billing']); // Internal marker and retired standalone check.
let checkCatalogPromise = null;

function loadCheckCatalog() {
  if (!checkCatalogPromise) {
    checkCatalogPromise = fetchAllPages('/api/checks', 'checks').then((data) => {
      const checks = (data && data.checks) || [];
      return {
        ids: new Set(checks.map((c) => c.check_id)),
        titles: new Map(checks.map((c) => [c.check_id, c.title || c.check_id])),
      };
    }).catch(() => null); // 拉不到就退化为“只过滤哨兵”
  }
  return checkCatalogPromise;
}

const parseSuite = (suite) => {
  const v = typeof suite === 'string' ? safeJson(suite) : suite;
  return Array.isArray(v) ? v.filter((x) => typeof x === 'string' && x) : [];
};

// suite → 真实检测项 id 列表（去掉哨兵 + 未注册的 id）
function suiteItems(suite, catalog) {
  const ids = parseSuite(suite).filter((id) => !SUITE_SENTINELS.has(id));
  if (catalog && catalog.ids && catalog.ids.size) return ids.filter((id) => catalog.ids.has(id));
  return ids;
}

function suiteLabel(suite, catalog, max = 6) {
  const ids = suiteItems(suite, catalog);
  if (!ids.length) return '未记录';
  const label = (id) => (catalog && catalog.titles && catalog.titles.get(id)) || id;
  return ids.slice(0, max).map(label).join(' · ') + (ids.length > max ? ` …(+${ids.length - max})` : '');
}

const fmtDuration = (sec) => {
  const s = Math.max(0, Math.round(Number(sec) || 0));
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}m${s % 60 ? ` ${s % 60}s` : ''}`;
  return `${Math.floor(m / 60)}h ${m % 60}m`;
};

let runListRequestSerial = 0;
let runLoadSerial = 0;

function detailBackHref(query = currentHashQuery()) {
  const from = query?.get('from') === 'dashboard' ? 'dashboard' : 'runs';
  const scope = from === 'dashboard'
    ? (query?.has('dash_findings_page') || query?.has('dash_findings_size') ? 'dash_findings' : 'dash_runs')
    : 'runs';
  const next = new URLSearchParams();
  for (const key of [`${scope}_page`, `${scope}_size`, 'target_id', 'token']) {
    if (query?.has(key)) next.set(key, query.get(key));
  }
  return `#/${from}${next.toString() ? `?${next.toString()}` : ''}`;
}

function runTargetOptions(targets, selected = '') {
  const options = new Map((targets || []).filter((target) => target.id != null).map((target) => [String(target.id),
    `#${target.id} ${maskSecrets(target.name || '未命名目标')}${target.model ? ` / ${maskSecrets(target.model)}` : ''}`]));
  if (selected && !options.has(selected)) options.set(selected, `#${selected}（目标已删除或不可用）`);
  return '<option value="">全部目标</option>' + [...options].map(([id, label]) =>
    `<option value="${esc(id)}"${id === selected ? ' selected' : ''}>${esc(label)}</option>`).join('');
}
function applyRunTargetFilter(targetId) {
  const query = currentHashQuery();
  if (targetId) query.set('target_id', String(targetId)); else query.delete('target_id');
  query.set('runs_page', '1');
  history.replaceState(null, '', `#/runs?${query.toString()}`);
  return renderRunsList(activeRouteToken, query);
}

routes.runs = async (_arg, query, routeToken = activeRouteToken) => {
  const main = $('#main');
  main.innerHTML = `${pageHeader('运行记录', '按稳定目标 ID 查看历史、检测进度与结果。缺失数值不会当作 0；生成检查仅展示生成与结构状态。', '<button id="runs-refresh">刷新记录</button>')}
    <div class="card run-filter"><label for="runs-target">检测目标</label><select id="runs-target">${runTargetOptions([], runTargetId(query))}</select>
      <p class="field-hint" id="runs-target-note">按目标 ID 筛选；重名目标和已删除目标的记录分别保留。</p></div>
    <div class="card" id="runs"><div class="loading-state">正在加载运行记录…</div></div>`;
  $('#runs-target').onchange = (event) => applyRunTargetFilter(event.target.value);
  $('#runs-refresh').onclick = () => renderRunsList(routeToken);
  await renderRunsList(routeToken, query);
};

async function renderRunsList(routeToken = activeRouteToken, query = currentHashQuery()) {
  const box = $('#runs');
  if (!box) return;
  const serial = ++runListRequestSerial;
  const state = pageState('runs', query);
  const targetId = runTargetId(query);
  box.innerHTML = '<div class="loading-state">正在加载运行记录…</div>';
  try {
    const [data, catalog, targets] = await Promise.all([
      api(pagedUrl('/api/runs', 'runs', state, { target_id: targetId })).catch((error) => ({ _error: error })),
      loadCheckCatalog(), fetchAllPages('/api/targets', 'targets').catch((error) => ({ _error: error })),
    ]);
    if (serial !== runListRequestSerial || routeToken !== activeRouteToken) return;
    const select = $('#runs-target');
    if (select) select.innerHTML = runTargetOptions(targets.targets || [], targetId);
    const note = $('#runs-target-note');
    if (note) note.textContent = targets._error
      ? '目标目录暂时无法读取；仍按所选目标 ID 查询历史，不会切回全部目标。'
      : '按目标 ID 筛选；重名目标和已删除目标的记录分别保留。';
    if (data._error) throw data._error;
    const meta = normalizePagedResponse(data, 'runs', state.page, state.size);
    if (meta.server && (meta.page !== state.page || meta.page_size !== state.size)) updatePageUrl('runs', meta.page, meta.page_size);
    box.innerHTML = runsTable(meta.items, catalog, { scope: 'runs', query: currentHashQuery() }) + renderPagination(meta, 'runs', '条运行');
    bindPagination(box, 'runs', (page, size) => { updatePageUrl('runs', page, size); renderRunsList(activeRouteToken); });
  } catch (e) {
    if (serial === runListRequestSerial && routeToken === activeRouteToken) box.innerHTML = `<div class="empty-state">加载失败：${esc(maskSecrets(e.message))}</div>`;
  }
}

routes.runsDetail = async (id, query, routeToken = activeRouteToken) => {
  currentRunId = id;
  const main = $('#main');
  const backHref = detailBackHref(query);
  main.innerHTML = `${pageHeader(`运行 #${id}`, '', `<a href="${backHref}">← 返回运行记录</a>`)}<div id="run-body"><div class="card loading-state">正在加载运行详情…</div></div>`;
  await loadRun(id, routeToken);
};

function coverageSummary(coverage) {
  if (coverage == null || coverage === '') return '覆盖情况未记录';
  if (typeof coverage === 'string') return coverage;
  if (typeof coverage === 'number') return `已记录 ${coverage} 项覆盖信息`;
  if (typeof coverage !== 'object') return '覆盖情况已记录';
  const complete = coverage.completed ?? coverage.covered ?? coverage.executed ?? coverage.done;
  const total = coverage.requested ?? coverage.total ?? coverage.planned ?? coverage.expected;
  if (complete != null && total != null) return `已完成 ${complete} / ${total} 项`;
  if (complete != null) return `已完成 ${complete} 项`;
  if (Array.isArray(coverage.checks)) return `已记录 ${coverage.checks.length} 项检测覆盖`;
  return '覆盖情况已记录';
}
function conclusionDescription(summary) {
  const text = typeof summary?.conclusion === 'string' ? summary.conclusion : '';
  if (!text || /(?:\b[0-9]+(?:\.[0-9]+)?\s*(?:分|%|％)|\b[ABCD]\s*级|等级)/i.test(text)) return '';
  return text;
}

async function downloadRunExport(id) {
  try {
    const response = await fetch(apiUrl(`/api/runs/${encodeURIComponent(id)}/export`), {
      method: 'GET', credentials: 'same-origin', headers: requestHeaders(),
    });
    if (!response.ok) {
      const text = await response.text();
      let detail = text;
      try { const data = JSON.parse(text); detail = data.detail || data.error || text; } catch (e) { /* plain error response */ }
      throw new Error(detail || `HTTP ${response.status}`);
    }
    const blob = await response.blob();
    const objectUrl = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = objectUrl; link.download = `aichecker-run-${id}.json`;
    document.body.appendChild(link); link.click(); link.remove();
    setTimeout(() => URL.revokeObjectURL(objectUrl), 1000);
    toast('运行报告已导出');
  } catch (e) { toast('导出失败：' + e.message); }
}

async function loadRun(id, routeToken = activeRouteToken) {
  if (routeToken !== activeRouteToken || currentRunId !== id) return;
  if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
  const serial = ++runLoadSerial;
  const body = $('#run-body');
  if (!body) return;
  const detailOpen = Array.from(body.querySelectorAll('details')).map((details) => details.open);
  if (!/^\d+$/.test(String(id ?? ''))) {
    body.innerHTML = `<div class="card">无效的运行 id：${esc(id)}。 <a href="#/runs">返回运行列表</a></div>`;
    return;
  }
  let data;
  let findingsResponse;
  let probesResponse;
  try {
    data = await api(`/api/runs/${id}?include_records=false`);
    [findingsResponse, probesResponse] = await Promise.all([
      api(pagedUrl(`/api/runs/${id}/findings`, 'run_findings', pageState('run_findings'))).catch((error) => ({ _error: error })),
      api(pagedUrl(`/api/runs/${id}/probes`, 'run_probes', pageState('run_probes'))).catch((error) => ({ _error: error })),
    ]);
  } catch (e) {
    if (serial === runLoadSerial && routeToken === activeRouteToken) body.innerHTML = `<div class="card">加载失败：${esc(maskSecrets(e.message))} <a href="${detailBackHref()}">返回运行列表</a></div>`;
    return;
  }
  if (serial !== runLoadSerial || routeToken !== activeRouteToken || currentRunId !== id) return;
  const { run, target } = data;
  const results = Array.isArray(data.results) ? data.results : [];
  const fallbackFindings = Array.isArray(data.findings) ? data.findings : [];
  const fallbackProbes = Array.isArray(data.probes) ? data.probes : [];
  const findingState = pageState('run_findings');
  const probeState = pageState('run_probes');
  const fallbackMeta = (items, total, state) => {
    const meta = paginateItems(items, state.page, state.size);
    if (total !== undefined && total !== null && Number.isFinite(Number(total))) {
      meta.total = Math.max(meta.total, Number(total));
      meta.pages = Math.max(1, Math.ceil(meta.total / meta.page_size));
    }
    return meta;
  };
  const findingsMeta = findingsResponse && !findingsResponse._error
    ? normalizePagedResponse(findingsResponse, 'findings', findingState.page, findingState.size)
    : fallbackMeta(fallbackFindings, data.findings_total, findingState);
  const probesMeta = probesResponse && !probesResponse._error
    ? normalizePagedResponse(probesResponse, 'probes', probeState.page, probeState.size)
    : fallbackMeta(fallbackProbes, data.probes_total, probeState);
  const visibleResults = results.filter((result) => !SUITE_SENTINELS.has(result.check_id) && !cancelledCheckIds(typeof data.run?.summary === 'string' ? safeJson(data.run.summary) : (data.run?.summary || {})).has(String(result.check_id || '')));
  const visibleResultMeta = paginateItems(visibleResults, pageState('run_results').page, pageState('run_results').size);
  const catalog = await loadCheckCatalog();
  if (serial !== runLoadSerial || routeToken !== activeRouteToken || currentRunId !== id) return;
  const s = typeof run.summary === 'string' ? safeJson(run.summary) : (run.summary || {});
  const running = ['running', 'queued'].includes(run.status);
  const conclusion = conclusionText(s, running ? run.status : (run.status === 'canceled' ? 'canceled' : 'inconclusive'));
  const pct = Math.max(0, Math.min(1, Number(run.progress ?? (data.progress && data.progress.percent) ?? 0)) || 0) * 100;
  const duration = run.started_at ? Math.max(0, (run.finished_at || Date.now() / 1000) - run.started_at) : 0;
  const current = (data.progress && data.progress.current) || '';
  body.innerHTML = `
    <section class="card conclusion-card">
      <div class="row" style="justify-content:space-between">
        <div><div class="eyebrow">检测结论</div><div class="status-summary" style="margin:6px 0 10px">${statusPill(conclusion)}${running ? statusPill(run.status) : ''}</div>
          ${conclusionDescription(s) ? `<p>${esc(maskSecrets(conclusionDescription(s)))}</p>` : ''}
          <div class="small muted">目标：${esc(maskSecrets(target ? `${target.name} · ${target.model} · ${target.base_url}` : run.target_id))}</div>
          <div class="small muted" style="margin-top:5px">覆盖情况：${esc(maskSecrets(coverageSummary(s.coverage)))} · ${esc(suiteLabel((run.suite || []).filter((checkId) => !cancelledCheckIds(s).has(checkId)), catalog, 8))}</div>
        </div>
        <div class="row">${running ? '<button class="danger" id="cancel-run">取消运行</button>' : ''}
          <button class="pill info" id="export-run" type="button">导出 JSON</button></div>
      </div>
      ${running ? `<div class="bar"><div class="progress" role="progressbar" aria-label="检测进度" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${pct.toFixed(0)}" style="flex:1"><div id="prog" style="width:${pct.toFixed(1)}%"></div></div>
        <span class="small muted" id="prog-txt">${pct.toFixed(0)}%${current ? ' · ' + esc(maskSecrets(current)) : ''}</span></div>` : ''}
      <div class="small muted">运行 #${esc(run.id)} · ${fmtTs(run.started_at || run.created_at)} · 耗时 ${fmtDuration(duration)} · ${run.requests_used || 0} 次请求 · ${run.tokens_used || 0} tokens</div>
      ${run.error ? `<pre>${esc(maskSecrets(run.error))}</pre>` : ''}
    </section>
    <h2>报告概览</h2><div class="grid cols4 report-overview">${reportCardItems(s, visibleResults).map(overviewCard).join('')}</div>
    <h2>各项检测结论 <span class="muted small">${visibleResults.length} 项</span></h2>
    <div id="run-results">${visibleResultMeta.items.map((r) => checkCard(r)).join('') || '<div class="card empty-state">暂无结果。检测仍在运行时，结果会持续更新。</div>'}${renderPagination(visibleResultMeta, 'run_results', '项检测')}</div>
    <h2>发现 <span class="muted small">${findingsMeta.total} 条</span></h2><div class="card" id="run-findings">${findingsResponse?._error ? `<p class="field-error">本页发现加载失败：${esc(maskSecrets(findingsResponse._error.message))}</p><button data-record-retry>重试加载发现</button>` : findingsTable(findingsMeta.items)}${renderPagination(findingsMeta, 'run_findings', '条发现')}</div>
    <h2>请求记录 <span class="muted small">${probesMeta.total} 条</span></h2>
    <details id="run-probes-details" class="card"><summary>按需展开请求明细（不含请求内容与凭据）</summary>
      <div id="run-probes-list">${probesResponse?._error ? `<p class="field-error">本页请求记录加载失败：${esc(maskSecrets(probesResponse._error.message))}</p><button data-record-retry>重试加载请求记录</button>` : probesTable(probesMeta.items)}${renderPagination(probesMeta, 'run_probes', '条请求')}</div></details>`;

  bindArtifactControls(body, id, routeToken);
  body.querySelectorAll('[data-record-retry]').forEach((button) => { button.onclick = () => loadRun(id, routeToken); });

  const restoredDetails = Array.from(body.querySelectorAll('details'));
  detailOpen.forEach((open, index) => { if (restoredDetails[index]) restoredDetails[index].open = open; });
  const resultState = pageState('run_results');
  if (visibleResultMeta.page !== resultState.page || visibleResultMeta.page_size !== resultState.size) updatePageUrl('run_results', visibleResultMeta.page, visibleResultMeta.page_size);
  if (findingsMeta.server && (findingsMeta.page !== findingState.page || findingsMeta.page_size !== findingState.size)) updatePageUrl('run_findings', findingsMeta.page, findingsMeta.page_size);
  if (probesMeta.server && (probesMeta.page !== probeState.page || probesMeta.page_size !== probeState.size)) updatePageUrl('run_probes', probesMeta.page, probesMeta.page_size);
  bindPagination(body, 'run_results', (page, size) => { updatePageUrl('run_results', page, size); loadRun(id, routeToken); });
  bindPagination(body, 'run_findings', (page, size) => { updatePageUrl('run_findings', page, size); loadRun(id, routeToken); });
  bindPagination(body, 'run_probes', (page, size) => { updatePageUrl('run_probes', page, size); loadRun(id, routeToken); });

  $('#export-run').onclick = () => downloadRunExport(id);
  if (running) {
    if ($('#cancel-run')) $('#cancel-run').onclick = async () => {
      const button = $('#cancel-run');
      button.disabled = true;
      try { await api(`/api/runs/${id}/cancel`, { method: 'POST' }); toast('已发送取消请求'); await loadRun(id, routeToken); }
      catch (e) { toast('取消失败：' + e.message); button.disabled = false; }
    };
    pollTimer = setInterval(async () => {
      if (runRefreshBusy) return;
      runRefreshBusy = true;
      try {
        const p = await api(`/api/runs/${id}/progress`);
        if (routeToken !== activeRouteToken || currentRunId !== id) return;
        const pp = Math.max(0, Math.min(1, Number(p.progress) || 0)) * 100;
        if ($('#prog')) $('#prog').style.width = pp.toFixed(1) + '%';
        if ($('#prog-txt')) $('#prog-txt').textContent = `${pp.toFixed(0)}%${p.current ? ' · ' + maskSecrets(p.current) : ''}`;
        const progressBar = $('.progress[role=progressbar]');
        if (progressBar) progressBar.setAttribute('aria-valuenow', pp.toFixed(0));
        // Refresh item summaries and evidence as the run progresses, while loadRun replaces this timer.
        await loadRun(id, routeToken);
      } catch (e) { if (routeToken === activeRouteToken && currentRunId === id && $('#prog-txt')) $('#prog-txt').textContent = '进度暂时无法读取，正在重试…'; }
      finally { runRefreshBusy = false; }
    }, 2500);
  }
}

function checkCard(r) {
  if (r.check_id === 'pelican') return pelicanResultCard(r);
  const display = r.display && typeof r.display === 'object' ? r.display : null;
  const conclusion = conclusionText({}, display?.status || r.status);
  const title = display?.title || r.title || REPORT_CHECK_TITLES[r.check_id] || '检测结果';
  const detail = display?.detail || r.summary || '本项尚无可用结论说明。';
  const valueHtml = display && !(r.check_id === 'token_audit' && reportRows(display, r.check_id).length)
    ? `<div class="report-result-value">${esc(reportValue(display, { signedPercent: r.check_id === 'token_audit', approximateToken: r.check_id === 'injection' }))}</div>` : '';
  const label = r.check_id === 'fingerprint' ? REPORT_CARD_LABELS.fingerprint : display?.label;
  return `<article class="card result-card">
    <div class="row">${statusPill(conclusion)}<b>${esc(title)}</b>
      <span class="muted small mono">${esc(r.check_id)}</span></div>
    ${label ? `<div class="small report-label">${esc(label)}</div>` : ''}
    ${valueHtml}
    <p class="small" style="margin:9px 0 5px">${esc(maskSecrets(short(detail, 260)))}</p>
    ${r.error ? `<div class="field-error">${esc(maskSecrets(r.error))}</div>` : ''}
    ${reportRowsHtml(display, r.check_id)}
  </article>`;
}


/* ------------------------------------------------------ pelican artifacts */
function pelicanMetrics(result) {
  return result?.metrics && typeof result.metrics === 'object' ? result.metrics : {};
}
function pelicanGeneration(metrics) {
  return metrics.generated === true ? '已生成' : metrics.generated === false ? '未生成' : '生成状态未记录';
}
function pelicanStructureHtml(metrics) {
  const structure = metrics.structure || {};
  const fields = [['html', 'HTML 文档'], ['svg', '内联 SVG'], ['no_code_fences', '无代码围栏'],
    ['no_external_resources', '无外部资源'], ['complete', '结构完整']];
  return `<div class="report-rows">${fields.map(([key, label]) => `<div class="report-row"><span>${label}</span><b>${structure[key] === true ? '是' : structure[key] === false ? '否' : '未记录'}</b></div>`).join('')}</div>`;
}
function pelicanStatusHtml(result, display = result?.display) {
  const metrics = pelicanMetrics(result);
  const status = result?.status || display?.status;
  const detail = result?.summary || display?.detail;
  const stream = typeof metrics.stream_complete === 'boolean' ? `输出完整：${metrics.stream_complete ? '是' : '否'}` : '';
  const finish = metrics.finish_reason ? `结束原因：${metrics.finish_reason}` : '';
  return `${status ? statusPill(conclusionText({}, status)) : ''}
    ${detail ? `<p class="small">${esc(maskSecrets(detail))}</p>` : ''}
    ${stream || finish ? `<p class="field-hint">${esc(maskSecrets([stream, finish].filter(Boolean).join(' · ')))}</p>` : ''}`;
}
function pelicanOverviewCard(result, display) {
  const metrics = pelicanMetrics(result);
  return `<article class="card report-overview-card"><div class="kpi-label">鹈鹕骑自行车</div><div class="small report-label">生成与结构检查</div>
    <div class="report-result-value">${pelicanGeneration(metrics)}</div>${pelicanStatusHtml(result, display)}${pelicanStructureHtml(metrics)}
    <p class="kpi-note">不评定画面质量；需人工查看生成结果。</p></article>`;
}
function pelicanResultCard(result) {
  const metrics = pelicanMetrics(result);
  const artifact = metrics.artifact || {};
  const available = artifact.available === true && /^[1-9]\d*$/.test(String(artifact.id));
  const bytes = Number.isFinite(Number(artifact.bytes)) && Number(artifact.bytes) >= 0 ? `${Number(artifact.bytes)} B` : '大小未记录';
  const hash = /^[a-f\d]{64}$/i.test(String(artifact.sha256 || '')) ? ` · SHA-256 ${artifact.sha256}` : '';
  return `<article class="card result-card pelican-card"><div class="row"><span class="pill info">${pelicanGeneration(metrics)}</span><b>鹈鹕骑自行车</b><span class="muted small mono">pelican</span></div>
    <div class="small report-label">生成与结构检查</div>${pelicanStatusHtml(result)}${pelicanStructureHtml(metrics)}
    <p class="small">仅检查生成与静态结构，不评定画面质量。需人工视觉检查；结构通过不代表画面正确。</p>
    ${result.error ? `<p class="field-error">${esc(maskSecrets(result.error))}</p>` : ''}
    <p class="field-hint">安全预览仅展示清理后的被动 HTML / SVG 与 CSS 动画，不执行 JavaScript，不加载外部资源。${metrics.requires_scripts ? '该产物包含 JavaScript，预览可能不完整。' : ''}原始源码与下载内容保持不变。</p>
    ${available ? `<section class="artifact-view" data-artifact-id="${esc(artifact.id)}" aria-label="生成的 HTML 产物">
      <div class="small mono muted artifact-meta">HTML · ${esc(bytes + hash)}</div>
      <div class="bar"><button type="button" data-artifact-source data-no-lock="true">查看源码</button><button type="button" data-artifact-show data-no-lock="true">安全预览</button>
        <button type="button" data-artifact-stop data-no-lock="true" hidden>停止预览</button><button type="button" data-artifact-download data-no-lock="true">下载原始 HTML</button></div>
      <p class="field-hint" data-artifact-status aria-live="polite"></p><pre class="artifact-source" data-artifact-code hidden aria-label="原始 HTML 源码"></pre><div data-artifact-preview></div></section>`
    : '<p class="field-hint">原始 HTML 产物不可用，无法查看源码、预览或下载。</p>'}</article>`;
}

/* PASSIVE_HTML_BEGIN */
const PASSIVE_HTML_CSP = "default-src 'none'; style-src 'unsafe-inline'; img-src data:; font-src data:; base-uri 'none'; form-action 'none'; frame-src 'none'; object-src 'none'; script-src 'none'; connect-src 'none'; media-src 'none'; navigate-to 'none'";
function passiveCss(value) {
  const css = String(value || '');
  // Fail closed for CSS escapes and resource-loading syntax, including comments
  // between tokens. Keep local SVG paint references such as url(#gradient).
  if (/[\\<>\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f]/.test(css)) return '';
  const clean = css.replace(/\/\*[\s\S]*?\*\//g, '');
  if (/@(?:import|namespace|document|-moz-document)\b|(?:image-set|image|expression)\s*\(|(?:behavior|-moz-binding)\s*:/i.test(clean)) return '';
  const withoutLocalUrls = clean.replace(/url\(\s*(['"]?)#[a-z_][\w:.-]*\1\s*\)/gi, '');
  return /url\s*\(/i.test(withoutLocalUrls) ? '' : clean;
}
function passiveImage(value) {
  const src = String(value || '').trim();
  return /^data:image\/(?:png|gif|jpeg|webp|avif);base64,[a-z\d+/=\s]+$/i.test(src) ? src : '';
}
function sanitizePassiveHtml(source) {
  // Template contents in a detached document are inert: no script, custom
  // elements or resource loads. Never parse model output into the parent UI.
  const inert = document.implementation.createHTMLDocument('');
  const template = inert.createElement('template');
  template.innerHTML = String(source);
  const clean = document.implementation.createHTMLDocument('安全预览');
  const csp = clean.createElement('meta');
  csp.setAttribute('http-equiv', 'Content-Security-Policy');
  csp.setAttribute('content', PASSIVE_HTML_CSP);
  clean.head.prepend(csp);
  const htmlTags = new Set('div span p section article main header footer aside h1 h2 h3 h4 h5 h6 br hr strong em b i u s small sub sup pre code blockquote ul ol li dl dt dd figure figcaption table thead tbody tfoot tr th td colgroup col img style a'.split(' '));
  const svgTags = new Set('svg g defs symbol use path rect circle ellipse line polyline polygon text tspan textPath linearGradient radialGradient stop pattern clipPath mask filter feGaussianBlur feOffset feBlend feColorMatrix feComposite feFlood feMerge feMergeNode animate animateTransform animateMotion mpath set title desc image style'.toLowerCase().split(' '));
  const forbidden = new Set('script noscript iframe frame frameset object embed base meta link form input button select textarea template foreignobject math audio video source track'.split(' '));
  const commonAttrs = new Set('id class title role aria-label aria-hidden dir lang'.split(' '));
  const svgAttrs = new Set('viewbox preserveaspectratio x y x1 y1 x2 y2 cx cy r rx ry d points width height fill fill-opacity fill-rule stroke stroke-width stroke-opacity stroke-linecap stroke-linejoin stroke-dasharray stroke-dashoffset opacity transform transform-origin offset stop-color stop-opacity gradientunits gradienttransform spreadmethod patternunits patterncontentunits patterntransform clippathunits maskunits maskcontentunits clip-path mask filter filterunits primitiveunits in in2 result stddeviation dx dy mode type values operator k1 k2 k3 k4 color-interpolation-filters font-family font-size font-weight text-anchor dominant-baseline attributeName from to by begin dur end repeatCount repeatDur keyTimes keySplines calcMode additive accumulate path rotate orient'.toLowerCase().split(' '));
  const animatedAttrs = new Set('x y x1 x2 y1 y2 cx cy r rx ry width height opacity fill fill-opacity stroke stroke-width stroke-opacity stroke-dashoffset d points transform'.split(' '));
  const append = (node, parent) => {
    if (node.nodeType === 3) { parent.appendChild(clean.createTextNode(node.textContent)); return; }
    if (node.nodeType !== 1) return;
    const tag = node.localName.toLowerCase();
    if (forbidden.has(tag)) return;
    const svg = node.namespaceURI === 'http://www.w3.org/2000/svg';
    if (node.namespaceURI !== 'http://www.w3.org/1999/xhtml' && !svg) return;
    if (!(svg ? svgTags : htmlTags).has(tag)) {
      Array.from(node.childNodes).forEach((child) => append(child, parent)); return;
    }
    if (['animate', 'animatetransform', 'set'].includes(tag) && !animatedAttrs.has(String(node.getAttribute('attributeName')).toLowerCase())) return;
    const element = svg ? clean.createElementNS(node.namespaceURI, node.localName) : clean.createElement(tag);
    Array.from(node.attributes).forEach((attr) => {
      const name = attr.name.toLowerCase(), value = attr.value;
      if (name === 'style') { const css = passiveCss(value); if (css) element.setAttribute('style', css); return; }
      if (name === 'src' && tag === 'img') { const src = passiveImage(value); if (src) element.setAttribute('src', src); return; }
      if (svg && ['href', 'xlink:href'].includes(name)) {
        const ref = ['use', 'textpath', 'mpath'].includes(tag) && /^#[a-z_][\w:.-]*$/i.test(value) ? value : tag === 'image' ? passiveImage(value) : '';
        if (ref) element.setAttribute('href', ref);
        return;
      }
      if (commonAttrs.has(name) || (!svg && ['alt', 'width', 'height', 'colspan', 'rowspan'].includes(name))) element.setAttribute(name, value);
      else if (svg && svgAttrs.has(name) && passiveCss(value) === value) element.setAttribute(attr.name, value);
    });
    if (tag === 'style') element.textContent = passiveCss(node.textContent);
    else Array.from(node.childNodes).forEach((child) => append(child, element));
    parent.appendChild(element);
  };
  Array.from(template.content.childNodes).forEach((node) => append(node, clean.body));
  return '<!doctype html>' + clean.documentElement.outerHTML;
}
/* PASSIVE_HTML_END */

function stopArtifactPreviews(root = document) {
  root.querySelectorAll('[data-artifact-preview]').forEach((host) => host.replaceChildren());
}
function artifactPath(runId, artifactId) {
  if (!/^[1-9]\d*$/.test(String(runId)) || !/^[1-9]\d*$/.test(String(artifactId))) throw new Error('无效的产物或运行 ID');
  return `/api/runs/${encodeURIComponent(runId)}/artifacts/${encodeURIComponent(artifactId)}`;
}
function validateArtifact(data, runId, artifactId) {
  const artifact = data?.artifact;
  if (!artifact || String(artifact.id) !== String(artifactId) || String(artifact.run_id) !== String(runId)
      || artifact.check_id !== 'pelican' || typeof artifact.content !== 'string'
      || !/^text\/html(?:;|$)/i.test(artifact.media_type || artifact.content_type || '')) throw new Error('产物与当前运行不匹配或不是 HTML');
  return artifact;
}
function bindArtifactControls(root, runId, routeToken) {
  root.querySelectorAll('[data-artifact-id]').forEach((box) => {
    const artifactId = box.dataset.artifactId;
    const code = box.querySelector('[data-artifact-code]'), host = box.querySelector('[data-artifact-preview]');
    const status = box.querySelector('[data-artifact-status]'), stop = box.querySelector('[data-artifact-stop]');
    const alive = () => routeToken === activeRouteToken && String(currentRunId) === String(runId) && box.isConnected;
    let artifactPromise = null, artifact = null, previewSerial = 0;
    const load = () => {
      if (!artifactPromise) artifactPromise = api(artifactPath(runId, artifactId)).then((data) => {
        artifact = validateArtifact(data, runId, artifactId); return artifact;
      }).catch((error) => { artifactPromise = null; throw error; });
      return artifactPromise;
    };
    const action = (selector, fn) => {
      const button = box.querySelector(selector);
      button.onclick = async () => {
        if (!alive() || button.disabled) return;
        button.disabled = true;
        try { await fn(button); }
        catch (error) { if (alive()) status.textContent = '产物操作失败：' + maskSecrets(error.message); }
        finally { if (alive()) button.disabled = false; }
      };
    };
    action('[data-artifact-source]', async (button) => {
      if (!code.hidden) { code.hidden = true; button.textContent = '查看源码'; return; }
      status.textContent = '正在读取原始 HTML…';
      const item = await load();
      if (!alive()) return;
      // Exact source, deliberately not maskSecrets/redactSecrets or innerHTML.
      code.textContent = item.content;
      code.hidden = false; button.textContent = '收起源码'; status.textContent = '显示原始源码；其中的 JavaScript 不会执行。';
    });
    action('[data-artifact-show]', async () => {
      const serial = ++previewSerial;
      stop.hidden = false; status.textContent = '正在准备安全预览…';
      const item = await load();
      if (!alive() || serial !== previewSerial) return;
      const frame = document.createElement('iframe');
      frame.className = 'artifact-frame'; frame.title = '鹈鹕骑自行车 · 被动 HTML 安全预览';
      frame.setAttribute('sandbox', '');
      frame.setAttribute('referrerpolicy', 'no-referrer');
      frame.srcdoc = sanitizePassiveHtml(item.content);
      host.replaceChildren(frame);
      status.textContent = '预览已清理脚本、表单、导航与外部资源，仅展示被动 HTML / SVG 和 CSS 动画。';
    });
    stop.onclick = () => {
      previewSerial++; host.replaceChildren(); stop.hidden = true; status.textContent = '预览已停止。';
    };
    action('[data-artifact-download]', async () => {
      status.textContent = '正在下载原始 HTML…';
      const response = await fetch(apiUrl(artifactPath(runId, artifactId) + '/download'), {
        method: 'GET', credentials: 'same-origin', headers: requestHeaders(),
      });
      if (!response.ok) throw new Error(`下载失败（HTTP ${response.status}）`);
      const blob = await response.blob();
      if (!alive()) return;
      const url = URL.createObjectURL(blob), link = document.createElement('a');
      const fallback = `aichecker-run-${runId}-pelican-${artifactId}.html`;
      const filename = String(artifact?.filename || fallback).split(/[\\/]/).pop().replace(/[<>:"|?*\u0000-\u001f]/g, '_');
      link.href = url; link.download = /\.html?$/i.test(filename) ? filename : fallback;
      document.body.appendChild(link); link.click(); link.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
      status.textContent = '已下载未修改的原始 HTML。打开原文件可能执行脚本或加载外部资源，请仅在可信环境中查看。';
    });
  });
}

// 探测台账：只渲染必要字段（endpoint / HTTP / 延迟 / token 计数）。
// 绝不渲染 payload（可能含凭据）或任何 api_key 字段。
function probesTable(probes) {
  if (!probes.length) return '<div class="muted">无请求记录</div>';
  const known = (value) => value == null || value === '' ? '未知' : value;
  return `<div class="table-wrap"><table><thead><tr><th>#</th><th>用途</th><th>模型</th><th>端点</th><th>HTTP</th>
    <th>报告 tokens（入 / 出 / 缓存 / 读取）</th><th>本地 tokens（入 / 出）</th><th>延迟 / 首 token</th></tr></thead><tbody>
    ${probes.map((p) => `<tr>
      <td>${esc(known(p.id))}</td><td class="small mono">${esc(short(maskSecrets(known(p.purpose)), 30))}</td>
      <td class="small mono">${esc(maskSecrets(known(p.model)))}</td>
      <td class="small mono">${esc(short(maskSecrets(known(p.endpoint)), 60))}</td>
      <td>${p.ok ? `<span class="pill ok">${esc(known(p.http_status) === '未知' ? 200 : p.http_status)}</span>` : `<span class="pill bad">${esc(known(p.http_status) === '未知' ? 'ERR' : p.http_status)}</span>`}</td>
      <td class="small">${esc(known(p.reported_prompt))} / ${esc(known(p.reported_completion))} / ${esc(known(p.reported_cached))} / ${esc(known(p.reported_cache_read))}</td>
      <td class="small">${esc(known(p.local_prompt_tokens))} / ${esc(known(p.local_completion_tokens))}</td>
      <td class="small">${esc(known(p.latency_ms))}${p.latency_ms == null ? '' : ' ms'}${p.ttft_ms != null ? ` · 首 token ${esc(p.ttft_ms)} ms` : ''}</td></tr>`).join('')}</tbody></table></div>`;
}

/* ---------------------------------------------------------------- banks */
let bankRequestSerial = 0;
routes.banks = async (_arg, query, routeToken = activeRouteToken) => {
  const main = $('#main');
  main.innerHTML = `${pageHeader('检测题库', '管理内置与用户覆盖题库；编辑前可校验 JSON 格式。')}
    <div class="card" id="banks"><div class="loading-state">正在加载题库…</div></div><div id="bank-editor"></div>`;
  await renderBanks(routeToken, query);
};

async function renderBanks(routeToken = activeRouteToken, query = currentHashQuery()) {
  const box = $('#banks');
  if (!box) return;
  const serial = ++bankRequestSerial;
  const state = pageState('banks', query);
  try {
    const data = await api(pagedUrl('/api/banks', 'banks', state));
    if (serial !== bankRequestSerial || routeToken !== activeRouteToken) return;
    const meta = normalizePagedResponse(data, 'banks', state.page, state.size);
    if (meta.server && (meta.page !== state.page || meta.page_size !== state.size)) updatePageUrl('banks', meta.page, meta.page_size);
    const banks = meta.items;
    box.innerHTML = banks.length ? `<div class="table-wrap"><table><thead><tr><th>题库</th><th>说明</th><th>条数</th><th>分类</th><th>用户覆盖</th><th>操作</th></tr></thead><tbody>
      ${banks.map((b) => `<tr><td class="mono">${esc(b.name)}</td><td>${esc(b.title || '')}</td>
        <td>${b.probe_count}</td><td class="small">${esc(Object.entries(b.categories || {}).map(([k, v]) => `${k}:${v}`).join(' '))}</td>
        <td>${b.has_user_override ? '已覆盖' : '内置'}</td>
        <td><button data-b="${esc(b.name)}">查看 / 编辑</button></td></tr>`).join('')}</tbody></table></div>${renderPagination(meta, 'banks', '个题库')}`
      : `<div class="empty-state">没有可用题库。</div>${renderPagination(meta, 'banks', '个题库')}`;
    $$('#banks button[data-b]').forEach((btn) => btn.onclick = () => editBank(btn.dataset.b));
    bindPagination(box, 'banks', (page, size) => { updatePageUrl('banks', page, size); renderBanks(activeRouteToken); });
  } catch (e) {
    if (serial === bankRequestSerial && routeToken === activeRouteToken) box.innerHTML = `<div class="empty-state">加载失败：${esc(maskSecrets(e.message))}</div>`;
  }
}

async function editBank(name) {
  const box = $('#bank-editor');
  box.innerHTML = '加载中…';
  const { data } = await api(`/api/banks/${name}`);
  box.innerHTML = `<h2>编辑题库：${esc(name)}</h2>
    <p class="small muted">保存会写入 data/banks/${esc(name)}.yaml（用户层）。内置条目只可改不可删；新增条目写入用户层。</p>
    <label for="bank-text">题库内容 JSON</label><textarea id="bank-text">${esc(stringifyYamlish(data))}</textarea>
    <div class="bar"><button class="primary" id="bank-save">保存用户层</button>
      <button id="bank-format">校验 JSON</button></div><pre id="bank-out"></pre>`;
  $('#bank-format').onclick = () => {
    try { JSON.parse($('#bank-text').value); $('#bank-out').textContent = 'JSON 合法（YAML 为超集，可直接保存）'; }
    catch (e) { $('#bank-out').textContent = '解析失败：' + e.message; }
  };
  $('#bank-save').onclick = async () => {
    try {
      const parsed = JSON.parse($('#bank-text').value);
      const res = await api(`/api/banks/${name}`, { method: 'PUT', body: { data: parsed } });
      $('#bank-out').textContent = '已保存：' + res.path;
      toast('题库已保存');
    } catch (e) { $('#bank-out').textContent = '保存失败：' + e.message; }
  };
}

const stringifyYamlish = (obj) => JSON.stringify(obj, null, 2);

/* ------------------------------------------------------------- settings */
let settingsCheckSerial = 0;
let settingsCheckDraft = new Map();
routes.settings = async (_arg, query, routeToken = activeRouteToken) => {
  settingsCheckDraft = new Map();
  const main = $('#main');
  main.innerHTML = `${pageHeader('设置', '调整检测项策略、请求范围和本地运行配置。')}
    <h2>检测项策略</h2><div class="card" id="checks"><div class="loading-state">正在加载检测项…</div></div>
    <h2>运行参数</h2><p class="section-note">JSON 格式配置；保存后立即生效并写入本地 config.yaml。</p>
    <div class="card"><label for="cfg-text">配置 JSON</label><textarea id="cfg-text" spellcheck="false"></textarea>
      <div class="bar"><button class="primary" id="cfg-save">保存配置</button></div><pre id="cfg-out" aria-live="polite"></pre></div>`;
  let checks, cfg;
  try { [checks, cfg] = await Promise.all([api(pagedUrl('/api/checks', 'checks', pageState('checks', query))), api('/api/config')]); }
  catch (e) { $('#checks').innerHTML = `<div class="empty-state">设置加载失败：${esc(maskSecrets(e.message))}</div>`; $('#cfg-out').textContent = '配置暂不可用'; return; }
  if (routeToken !== activeRouteToken) return;
  $('#cfg-text').value = JSON.stringify(cfg.config, null, 2);
  $('#cfg-save').onclick = async () => {
    try {
      const parsed = JSON.parse($('#cfg-text').value);
      await api('/api/config', { method: 'PUT', body: { config: parsed } });
      $('#cfg-out').textContent = '已保存';
      toast('配置已保存');
    } catch (e) { $('#cfg-out').textContent = '保存失败：' + e.message; }
  };
  await renderSettingsChecks(checks, routeToken, pageState('checks', query));
};

async function renderSettingsChecks(data, routeToken = activeRouteToken, state = pageState('checks')) {
  const box = $('#checks');
  if (!box) return;
  const serial = ++settingsCheckSerial;
  const meta = normalizePagedResponse(data, 'checks', state.page, state.size);
  if (meta.server && (meta.page !== state.page || meta.page_size !== state.size)) updatePageUrl('checks', meta.page, meta.page_size);
  const render = () => {
    const checks = meta.items.filter((check) => !SUITE_SENTINELS.has(check.check_id));
    box.innerHTML = checks.length ? `<div class="table-wrap"><table><thead><tr><th>检测项</th><th>说明</th><th>启用</th></tr></thead><tbody>
      ${checks.map((c) => `<tr><td>${esc(c.title)}<div class="small muted mono">${esc(c.check_id)}</div></td>
        <td class="small">${esc(c.description)}</td>
        <td><input type="checkbox" data-check="${esc(c.check_id)}" ${(settingsCheckDraft.has(c.check_id) ? settingsCheckDraft.get(c.check_id) : c.enabled) ? 'checked' : ''} aria-label="启用 ${esc(c.title)}" /></td></tr>`).join('')}</tbody></table></div>${renderPagination(meta, 'checks', '个检测项')}`
      : `<div class="empty-state">没有检测项。</div>${renderPagination(meta, 'checks', '个检测项')}`;
    box.insertAdjacentHTML('beforeend', '<div class="bar"><button class="primary" id="checks-save">保存检测项设置（含跨页修改）</button></div>');
    $$('#checks input[data-check]').forEach((input) => {
      input.onchange = () => settingsCheckDraft.set(input.dataset.check, input.checked);
    });
    $('#checks-save').onclick = async () => {
      const body = Object.fromEntries([...settingsCheckDraft].map(([key, enabled]) => [key, { enabled }]));
      $$('#checks input[data-check]').forEach((input) => { body[input.dataset.check] = { enabled: input.checked }; });
      try { await api('/api/config', { method: 'PUT', body: { config: { checks: body } } }); toast('检测项设置已保存'); }
      catch (e) { toast('保存失败：' + e.message); }
    };
    bindPagination(box, 'checks', async (page, size) => {
      updatePageUrl('checks', page, size);
      const requestSerial = ++settingsCheckSerial;
      try {
        const next = await api(pagedUrl('/api/checks', 'checks', { page, size }));
        if (requestSerial !== settingsCheckSerial || routeToken !== activeRouteToken) return;
        await renderSettingsChecks(next, routeToken, { page, size });
      } catch (e) { if (requestSerial === settingsCheckSerial) box.insertAdjacentHTML('beforeend', `<div class="field-error">检测项加载失败：${esc(e.message)}</div>`); }
    });
  };
  if (serial === settingsCheckSerial && routeToken === activeRouteToken) { box.innerHTML = ''; render(); }
}

/* ---------------------------------------------------------------- health */
(async () => {
  try { const h = await api('/api/health'); $('#health').textContent = `v${h.version} 运行中`; }
  catch (e) { $('#health').textContent = '服务不可用'; }
})();
