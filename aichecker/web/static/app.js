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

async function api(path, opts = {}) {
  const res = await fetch(path, {
    headers: { 'Content-Type': 'application/json' },
    ...opts,
    body: opts.body && typeof opts.body !== 'string' ? JSON.stringify(opts.body) : opts.body,
  });
  const text = await res.text();
  let data = null;
  try { data = text ? JSON.parse(text) : null; } catch (e) { data = { raw: text }; }
  if (!res.ok) throw new Error((data && (data.detail || data.error)) || `HTTP ${res.status}`);
  return data;
}

let toastTimer = null;
function toast(msg, ms = 4200) {
  const el = $('#toast');
  el.textContent = msg;
  el.classList.remove('hidden');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.add('hidden'), ms);
}

function modal(title, bodyHtml) {
  $('#modal-title').textContent = title;
  $('#modal-body').innerHTML = bodyHtml;
  $('#modal').classList.remove('hidden');
}
$('#modal-close').onclick = () => $('#modal').classList.add('hidden');
$('#modal').onclick = (e) => { if (e.target.id === 'modal') $('#modal').classList.add('hidden'); };
const closeModal = () => $('#modal').classList.add('hidden');

const statusPill = (s) => {
  const cls = { pass: 'pass', fail: 'fail', warn: 'warnstatus', error: 'error', inconclusive: 'inconclusive', skipped: 'inconclusive' }[s] || 'info';
  const label = { pass: '通过', fail: '失败', warn: '警告', error: '错误', inconclusive: '不确定', skipped: '跳过' }[s] || s;
  return `<span class="pill ${cls}">${esc(label)}</span>`;
};
const sevPill = (s) => {
  const cls = { info: 'info', low: 'info', medium: 'warn', high: 'bad', critical: 'crit' }[s] || 'info';
  return `<span class="pill ${cls}">${esc(s)}</span>`;
};

/* --------------------------------------------------------------- router */
const routes = {};
let currentRunId = null;
let pollTimer = null;

window.addEventListener('hashchange', route);
window.addEventListener('load', route);

function route() {
  const hash = location.hash.replace(/^#\/?/, '') || 'dashboard';
  const [name, arg] = hash.split('/');
  $$('#nav a').forEach((a) => a.classList.toggle('active', a.dataset.view === name));
  if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
  const fn = routes[name] || routes.dashboard;
  fn(arg);
}

/* ------------------------------------------------------------ dashboard */
routes.dashboard = async () => {
  const main = $('#main');
  main.innerHTML = `<h1>总览</h1><p class="muted">AI 上游渠道自动检测 · 指纹 / 智力 / 掺水 / 注入 / token与计费</p>
    <div class="grid cols4" id="kpis"></div>
    <h2>最近运行</h2><div class="card" id="recent-runs">加载中…</div>
    <h2>最近高危发现</h2><div class="card" id="recent-findings">加载中…</div>`;
  try {
    const [instances, targets, runs, findings] = await Promise.all([
      api('/api/instances'), api('/api/targets'), api('/api/runs?limit=10'),
      api('/api/findings?limit=12'),
    ]);
    const crit = findings.findings.filter((f) => ['critical', 'high'].includes(f.severity)).length;
    $('#kpis').innerHTML = [
      ['发现实例', instances.instances.length], ['检测目标', targets.targets.length],
      ['运行次数', runs.runs.length], ['高危发现', crit],
    ].map(([k, v]) => `<div class="card"><div class="muted small">${k}</div><div class="kpi">${v}</div></div>`).join('');
    $('#recent-runs').innerHTML = runsTable(runs.runs.slice(0, 8));
    $('#recent-findings').innerHTML = findingsTable(findings.findings);
  } catch (e) { main.insertAdjacentHTML('beforeend', `<div class="card">加载失败：${esc(e.message)}</div>`); }
};

const runsTable = (runs) => runs.length ? `<table><thead><tr>
  <th>#</th><th>目标</th><th>状态</th><th>结论</th><th>分数</th><th>开始时间</th><th></th></tr></thead><tbody>
  ${runs.map((r) => {
    const s = typeof r.summary === 'string' ? safeJson(r.summary) : (r.summary || {});
    const overall = s.overall_status || r.status;
    return `<tr><td>${r.id}</td><td>${esc(r.target_id)}</td>
      <td>${statusPill(r.status)}</td>
      <td>${overall ? statusPill(overall) : '-'} <span class="grade ${esc(r.risk_grade || '')}">${esc(r.risk_grade || '')}</span></td>
      <td>${s.overall_score ?? '-'}</td><td class="small muted">${fmtTs(r.started_at || r.created_at)}</td>
      <td><a href="#/runs/${r.id}">查看</a></td></tr>`;
  }).join('')}</tbody></table>` : '<div class="muted">暂无运行记录</div>';

const findingsTable = (findings) => findings.length ? `<table><thead><tr>
  <th>级别</th><th>类别</th><th>标题</th><th>运行</th><th>时间</th></tr></thead><tbody>
  ${findings.map((f) => `<tr><td>${sevPill(f.severity)}</td><td><span class="tag">${esc(f.category)}</span></td>
    <td>${esc(f.title)}<div class="small muted">${esc(short(f.detail, 130))}</div></td>
    <td>${f.run_id ? `<a href="#/runs/${f.run_id}">#${f.run_id}</a>` : '-'}</td>
    <td class="small muted">${fmtTs(f.created_at)}</td></tr>`).join('')}</tbody></table>`
  : '<div class="muted">暂无发现</div>';

const safeJson = (t) => { try { return JSON.parse(t); } catch (e) { return {}; } };

/* ------------------------------------------------------------ discovery */
routes.discovery = async () => {
  const main = $('#main');
  main.innerHTML = `<h1>实例发现</h1>
    <p class="muted">在同一台机器上自动发现 new-api / one-api / sub2api 面板：端口扫描 + HTTP 指纹 + 数据库/配置文件/Docker 检查。</p>
    <div class="bar">
      <button class="primary" id="scan-btn">开始扫描</button>
      <span class="small muted">端口列表与扫描范围可在「设置」中调整</span>
    </div>
    <div class="card" id="scan-report"><div class="muted">尚未扫描</div></div>
    <h2>已发现实例</h2>
    <div class="card" id="instances">加载中…</div>`;
  $('#scan-btn').onclick = async () => {
    const btn = $('#scan-btn');
    btn.disabled = true; btn.textContent = '扫描中…';
    try {
      const report = await api('/api/discovery/scan', { method: 'POST', body: {} });
      $('#scan-report').innerHTML = `<h3>扫描结果</h3>
        <div class="small">HTTP 命中 ${report.instances.length} · 本地文件 ${report.files.length} · 数据库 ${report.databases.length} · 容器 ${report.docker.length}</div>
        ${report.errors && report.errors.length ? `<pre>${esc(report.errors.join('\n'))}</pre>` : ''}
        ${report.databases.length ? `<details><summary>发现的数据库</summary><pre>${esc(JSON.stringify(report.databases.map((d) => ({ path: d.path, panel: d.panel_kind, channels: (d.channels || []).length, tables: (d.tables || []).slice(0, 10) })), null, 2))}</pre></details>` : ''}
        ${report.files.length ? `<details><summary>配置文件 / compose</summary><pre>${esc(JSON.stringify(report.files.slice(0, 30), null, 2))}</pre></details>` : ''}`;
      renderInstances();
    } catch (e) { toast('扫描失败：' + e.message); }
    btn.disabled = false; btn.textContent = '开始扫描';
  };
  await renderInstances();
};

async function renderInstances() {
  const box = $('#instances');
  if (!box) return;
  try {
    const { instances } = await api('/api/instances');
    if (!instances.length) { box.innerHTML = '<div class="muted">未发现实例。点击上方“开始扫描”，或在「检测目标」里手工创建目标。</div>'; return; }
    box.innerHTML = `<table><thead><tr><th>类型</th><th>地址</th><th>标题/版本</th><th>置信度</th><th>渠道数</th><th>来源</th><th></th></tr></thead><tbody>
      ${instances.map((i) => `<tr>
        <td><span class="tag">${esc(i.kind)}</span></td>
        <td class="mono">${esc(i.base_url)}</td>
        <td>${esc(i.title || '-')} <span class="small muted">${esc(i.version || '')}</span></td>
        <td>${(i.confidence * 100).toFixed(0)}%</td>
        <td>${i.channel_count ?? 0}</td>
        <td class="small muted">${esc(i.source)}</td>
        <td class="row">
          <button data-act="sync" data-id="${i.id}">同步渠道</button>
          <button data-act="accounts" data-id="${i.id}">账户直连检测</button>
          <button data-act="targets" data-id="${i.id}">批量建目标</button>
          <button data-act="proto" data-id="${i.id}">协议诊断</button>
          <button class="danger" data-act="del" data-id="${i.id}">删除</button>
        </td></tr>`).join('')}</tbody></table>`;
    $$('#instances button').forEach((b) => b.onclick = () => instanceAction(b.dataset.act, b.dataset.id));
  } catch (e) { box.innerHTML = `<div class="muted">加载失败：${esc(e.message)}</div>`; }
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
        $('#s-out').textContent = JSON.stringify(res, null, 2);
        renderInstances();
      } catch (e) { $('#s-out').textContent = '失败：' + e.message; }
    };
    return;
  }
  if (act === 'proto') {
    modal('协议诊断', `<div class="row">
      <button data-a="pricing">价格表</button><button data-a="balance">余额</button>
      <button data-a="logs">最近日志</button></div><pre id="p-out">选择上面的按钮…</pre>`);
    $$('#modal-body button[data-a]').forEach((b) => b.onclick = async () => {
      $('#p-out').textContent = '请求中…';
      try {
        const res = await api(`/api/instances/${id}/adapter_call`, { method: 'POST', body: { action: b.dataset.a, limit: 20 } });
        $('#p-out').textContent = JSON.stringify(res, null, 2).slice(0, 20000);
      } catch (e) { $('#p-out').textContent = '失败：' + e.message; }
    });
    return;
  }
  if (act === 'accounts') {
    // Read base_url + key from the panel's own accounts and probe the UPSTREAM
    // directly — no panel-issued key needed.
    modal('账户直连检测（读取账户内 base_url + key）', `<div class="muted small">
      从面板账户池读取上游地址与凭据，直接对上上游端点检测（不经过中转、不需要面板 Key）。
      凭据只在本地使用，列表里一律打码。</div>
      <label>限定模型（留空=用账户声明的第一个模型）</label><input id="a-model" placeholder="gpt-4o-mini" />
      <label>最多处理账户数</label><input id="a-limit" type="number" value="20" />
      <label>面板凭据（可选：管理员密钥 / 账号密码，仅用于本次读取）</label>
      <input id="a-key" placeholder="admin-… 或 sk-（留空则用已保存的凭据/数据库通道）" />
      <input id="a-user" placeholder="用户名（可选）" /><input id="a-pass" type="password" placeholder="密码（可选）" />
      <label class="small"><input type="checkbox" id="a-run" /> 建好目标后立即运行完整套件</label>
      <div class="bar"><button class="primary" id="a-load">① 查看账户</button>
        <button id="a-go">② 建目标 / 运行</button></div>
      <pre id="a-out">先点「查看账户」…</pre>`);
    const credsBody = () => ({ admin_key: $('#a-key').value,
                              username: $('#a-user').value, password: $('#a-pass').value });
    $('#a-load').onclick = async () => {
      $('#a-out').textContent = '读取中…';
      try {
        const res = await api(`/api/instances/${id}/accounts`,
                              { method: 'POST', body: credsBody() });
        $('#a-out').textContent = JSON.stringify(res, null, 2).slice(0, 20000);
      } catch (e) { $('#a-out').textContent = '失败：' + e.message; }
    };
    $('#a-go').onclick = async () => {
      $('#a-out').textContent = '处理中…';
      try {
        const res = await api(`/api/instances/${id}/accounts_targets`, { method: 'POST', body: {
          ...credsBody(),
          model: $('#a-model').value, limit: Number($('#a-limit').value) || 20,
          run: $('#a-run').checked } });
        $('#a-out').textContent = JSON.stringify(res, null, 2).slice(0, 20000);
        if (res.run_ids && res.run_ids.length) toast(`已启动 ${res.run_ids.length} 个运行`);
      } catch (e) { $('#a-out').textContent = '失败：' + e.message; }
    };
    return;
  }
  if (act === 'targets') {
    const { channels } = await api(`/api/instances/${id}/channels`);
    const models = [...new Set(channels.flatMap((c) => c.models || []))];
    modal('批量创建检测目标', `
      <label>数据面地址（通常与面板同地址）</label><input id="b-url" value="${esc(channels.__base || '')}" placeholder="http://127.0.0.1:3000" />
      <label>用于检测的 API Key</label><input id="b-key" placeholder="sk-... （在面板创建，或留空仅测连通）" />
      <label>协议</label><select id="b-proto"><option value="openai_chat">openai_chat</option><option value="anthropic_messages">anthropic_messages</option></select>
      <label>每个渠道最多取几个模型</label><input id="b-max" type="number" value="2" />
      <label>选择模型（可多选，留空=全部）</label>
      <select id="b-models" multiple size="8" style="height:auto">${models.map((m) => `<option>${esc(m)}</option>`).join('')}</select>
      <div class="bar"><button class="primary" id="b-go">创建</button></div><pre id="b-out"></pre>`);
    const inst = (await api('/api/instances')).instances.find((x) => String(x.id) === String(id));
    if (inst) $('#b-url').value = inst.base_url;
    $('#b-go').onclick = async () => {
      const modelsSel = Array.from($('#b-models').selectedOptions).map((o) => o.value);
      try {
        const res = await api('/api/targets/bulk_from_instance', { method: 'POST', body: {
          instance_id: Number(id), base_url: $('#b-url').value, api_key: $('#b-key').value,
          protocol: $('#b-proto').value, models: modelsSel,
          max_models_per_channel: Number($('#b-max').value) || 2 } });
        $('#b-out').textContent = `已创建 ${res.count} 个目标\n` + JSON.stringify(res.created.slice(0, 20), null, 2);
        toast(`已创建 ${res.count} 个目标`);
      } catch (e) { $('#b-out').textContent = '失败：' + e.message; }
    };
  }
}

/* -------------------------------------------------------------- targets */
routes.targets = async () => {
  const main = $('#main');
  main.innerHTML = `<h1>检测目标</h1>
    <p class="muted">一个“目标”= 一个可检测端点（base_url + API Key + 模型 + 协议）。</p>
    <div class="bar"><button class="primary" id="new-target">新建目标</button>
      <button id="run-all">运行全部目标（完整套件）</button></div>
    <div class="card" id="targets">加载中…</div>`;
  $('#new-target').onclick = newTargetModal;
  $('#run-all').onclick = async () => {
    const { targets } = await api('/api/targets');
    for (const t of targets) { await api(`/api/targets/${t.id}/run`, { method: 'POST', body: {} }); }
    toast(`已排队 ${targets.length} 个运行`); location.hash = '#/runs';
  };
  await renderTargets();
};

async function renderTargets() {
  const box = $('#targets');
  try {
    const { targets } = await api('/api/targets');
    if (!targets.length) { box.innerHTML = '<div class="muted">还没有目标。可从「实例发现」批量创建，或点“新建目标”。</div>'; return; }
    box.innerHTML = `<table><thead><tr><th>#</th><th>名称</th><th>模型</th><th>协议</th><th>地址</th><th>Key</th><th>启用</th><th></th></tr></thead><tbody>
      ${targets.map((t) => `<tr>
        <td>${t.id}</td><td>${esc(t.name)}<div class="small muted">实例 ${t.instance_id ?? '-'} / 渠道 ${t.channel_id ?? '-'}</div></td>
        <td class="mono">${esc(t.model)}</td><td class="small">${esc(t.protocol)}</td>
        <td class="mono small">${esc(t.base_url)}</td>
        <td class="small">${t.has_api_key ? esc(t.api_key_masked) : '<span class="muted">无</span>'}</td>
        <td>${t.enabled ? '✓' : '✗'}</td>
        <td class="row"><button data-act="run" data-id="${t.id}">检测</button>
          <button data-act="edit" data-id="${t.id}">编辑</button>
          <button data-act="sched" data-id="${t.id}">定时</button>
          <button class="danger" data-act="del" data-id="${t.id}">删除</button></td></tr>`).join('')}</tbody></table>`;
    $$('#targets button').forEach((b) => b.onclick = () => targetAction(b.dataset.act, b.dataset.id, targets));
  } catch (e) { box.innerHTML = `<div class="muted">加载失败：${esc(e.message)}</div>`; }
}

function newTargetModal(target) {
  const t = target || {};
  modal(target ? `编辑目标 #${t.id}` : '新建目标', `
    <div class="split">
      <div><label>名称</label><input id="t-name" value="${esc(t.name || '')}" /></div>
      <div><label>模型名（发给上游）</label><input id="t-model" value="${esc(t.model || '')}" placeholder="gpt-4o-mini" /></div>
      <div><label>协议</label><select id="t-proto">
        <option value="openai_chat" ${t.protocol === 'openai_chat' ? 'selected' : ''}>openai_chat</option>
        <option value="anthropic_messages" ${t.protocol === 'anthropic_messages' ? 'selected' : ''}>anthropic_messages</option></select></div>
      <div><label>声明家族（可留空自动推断）</label><input id="t-family" value="${esc(t.declared_family || '')}" placeholder="openai / anthropic / google ..." /></div>
      <div><label>声明档位（可留空自动推断）</label><select id="t-tier">
        <option value="">自动</option>${['frontier', 'large', 'mid', 'small'].map((x) => `<option ${t.declared_tier === x ? 'selected' : ''}>${x}</option>`).join('')}</select></div>
      <div><label>数据面地址</label><input id="t-url" value="${esc(t.base_url || '')}" placeholder="http://127.0.0.1:3000" /></div>
      <div><label>API Key</label><input id="t-key" value="" placeholder="${t.has_api_key ? '（已保存，留空保持不变）' : 'sk-...'}" /></div>
      <div><label>附加请求头 JSON（可选）</label><input id="t-headers" value="${esc(JSON.stringify(t.headers || {}))}" /></div>
    </div>
    <div class="bar"><button class="primary" id="t-save">保存</button></div>`);
  $('#t-save').onclick = async () => {
    const body = {
      name: $('#t-name').value, model: $('#t-model').value, protocol: $('#t-proto').value,
      declared_family: $('#t-family').value, declared_tier: $('#t-tier').value,
      base_url: $('#t-url').value, headers: safeJson($('#t-headers').value || '{}'),
    };
    const key = $('#t-key').value;
    if (key || !t.id) body.api_key = key;
    try {
      if (t.id) { await api(`/api/targets/${t.id}`, { method: 'PATCH', body }); }
      else { await api('/api/targets', { method: 'POST', body }); }
      closeModal(); renderTargets(); toast('已保存');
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
  if (act === 'sched') {
    modal(`定时检测：${esc(t.name)}`, `<label>间隔（分钟）</label><input id="sch-int" type="number" value="60" />
      <label>套件（留空=默认全套）</label><div id="sch-suite" class="small"></div>
      <div class="bar"><button class="primary" id="sch-go">创建</button></div><pre id="sch-out"></pre>`);
    const { checks } = await api('/api/checks');
    $('#sch-suite').innerHTML = checks.map((c) => `<label class="small"><input type="checkbox" value="${c.check_id}" checked /> ${esc(c.title)}</label>`).join('');
    $('#sch-go').onclick = async () => {
      const suite = $$('#sch-suite input:checked').map((i) => i.value);
      try {
        await api('/api/schedules', { method: 'POST', body: { target_ids: [Number(id)], suite, interval_minutes: Number($('#sch-int').value) || 60 } });
        $('#sch-out').textContent = '已创建定时任务';
      } catch (e) { $('#sch-out').textContent = '失败：' + e.message; }
    };
    return;
  }
  if (act === 'run') {
    const { checks, default_suite } = await api('/api/checks');
    modal(`运行检测：${esc(t.name)}（${esc(t.model)}）`, `<div class="small muted">选择要执行的检测项（默认已勾选推荐套件）</div>
      <div class="grid cols3">${checks.map((c) => `<label class="card" style="padding:8px 10px">
        <input type="checkbox" value="${c.check_id}" ${default_suite.includes(c.check_id) ? 'checked' : ''} /> <b>${esc(c.title)}</b>
        <div class="small muted">${esc(c.description)}</div></label>`).join('')}</div>
      <div class="split">
        <div><label>每目标最大请求数（防超支）</label><input id="r-maxreq" type="number" value="400" /></div>
        <div><label>最大 token 预算</label><input id="r-maxtok" type="number" value="400000" /></div>
      </div>
      <div class="bar"><button class="primary" id="r-go">开始</button></div>`);
    $('#r-go').onclick = async () => {
      const suite = $$('#modal-body input[type=checkbox]:checked').map((i) => i.value);
      try {
        const res = await api(`/api/targets/${id}/run`, { method: 'POST', body: {
          suite, overrides: { max_requests: Number($('#r-maxreq').value), max_tokens: Number($('#r-maxtok').value) } } });
        closeModal(); toast(`已开始运行 #${res.run_id}`); location.hash = `#/runs/${res.run_id}`;
      } catch (e) { toast('启动失败：' + e.message); }
    };
  }
}

/* ----------------------------------------------------------------- runs */
routes.runs = async () => {
  const main = $('#main');
  main.innerHTML = `<h1>运行记录</h1><div class="card" id="runs">加载中…</div>`;
  const { runs } = await api('/api/runs?limit=200');
  $('#runs').innerHTML = runsTable(runs);
};

routes.runsDetail = async (id) => {
  currentRunId = id;
  const main = $('#main');
  main.innerHTML = `<h1>运行 #${esc(id)}</h1><div id="run-body">加载中…</div>`;
  await loadRun(id);
};

async function loadRun(id) {
  let data;
  try { data = await api(`/api/runs/${id}`); }
  catch (e) { $('#run-body').innerHTML = `<div class="card">加载失败：${esc(e.message)}</div>`; return; }
  const { run, results, findings, probes, target, risk_grade } = data;
  const s = typeof run.summary === 'string' ? safeJson(run.summary) : (run.summary || {});
  const running = ['running', 'queued'].includes(run.status);
  const main = $('#run-body');
  main.innerHTML = `
    <div class="card">
      <div class="row" style="justify-content:space-between">
        <div>
          <div class="row">${statusPill(run.status)} ${s.overall_status ? statusPill(s.overall_status) : ''}
            <span class="grade ${esc(risk_grade || '')}">${esc(risk_grade || '')}</span>
            <span class="muted small">综合分 ${s.overall_score ?? '-'}</span></div>
          <div class="small muted">目标：${esc(target ? `${target.name} · ${target.model} · ${target.base_url}` : run.target_id)} ·
            请求 ${run.requests_used || 0} · tokens ${run.tokens_used || 0} ·
            ${fmtTs(run.started_at)} → ${run.finished_at ? fmtTs(run.finished_at) : '进行中'}</div>
        </div>
        <div class="row">
          ${running ? `<button class="danger" id="cancel-run">取消</button>` : ''}
          <a class="pill info" href="/api/runs/${id}/export" target="_blank">导出 JSON</a>
        </div>
      </div>
      ${running ? `<div class="bar"><div class="progress" style="flex:1"><div id="prog" style="width:${((run.progress || 0) * 100).toFixed(1)}%"></div></div>
        <span class="small muted" id="prog-txt">${esc(data.progress?.current || '')}</span></div>` : ''}
      ${run.error ? `<pre>${esc(run.error)}</pre>` : ''}
    </div>
    <h2>检测项结果</h2>${results.map((r) => checkCard(r)).join('') || '<div class="card muted">无结果</div>'}
    <h2>发现（${findings.length}）</h2><div class="card">${findingsTable(findings)}</div>
    <h2>上游请求台账（${probes.length}）</h2><div class="card">${probesTable(probes)}</div>`;

  if (running) {
    if ($('#cancel-run')) $('#cancel-run').onclick = async () => { await api(`/api/runs/${id}/cancel`, { method: 'POST' }); loadRun(id); };
    pollTimer = setInterval(async () => {
      try {
        const p = await api(`/api/runs/${id}/progress`);
        if ($('#prog')) { $('#prog').style.width = ((p.progress || 0) * 100).toFixed(1) + '%'; $('#prog-txt').textContent = p.current || ''; }
        if (p.status && !['running', 'queued'].includes(p.status)) { clearInterval(pollTimer); pollTimer = null; loadRun(id); }
      } catch (e) { /* ignore */ }
    }, 2500);
  }
}

function checkCard(r) {
  const metrics = typeof r.metrics === 'string' ? safeJson(r.metrics) : (r.metrics || {});
  const keys = Object.keys(metrics);
  return `<details class="card" style="padding:10px 14px">
    <summary><span class="row">${statusPill(r.status)}
      <b>${esc(r.title || r.check_id)}</b>
      <span class="muted small">得分 ${r.score ?? '-'} · 置信度 ${(100 * (r.confidence || 0)).toFixed(0)}% · 请求 ${r.requests_used} · ${r.duration_ms}ms</span>
    </span></summary>
    <div class="small" style="margin:8px 0">${esc(r.summary || '')}</div>
    ${r.error ? `<pre>${esc(r.error)}</pre>` : ''}
    ${keys.map((k) => `<details><summary class="small">${esc(k)}</summary><pre>${esc(JSON.stringify(metrics[k], null, 2).slice(0, 30000))}</pre></details>`).join('')}
  </details>`;
}

function probesTable(probes) {
  if (!probes.length) return '<div class="muted">无请求记录</div>';
  return `<table><thead><tr><th>#</th><th>用途</th><th>模型</th><th>HTTP</th>
    <th>报告 tokens（入/出/缓存）</th><th>本地</th><th>延迟</th><th>摘要</th></tr></thead><tbody>
    ${probes.map((p) => `<tr>
      <td>${p.id}</td><td class="small mono">${esc(short(p.purpose, 30))}</td>
      <td class="small mono">${esc(p.model)}</td>
      <td>${p.ok ? `<span class="pill ok">${p.http_status ?? 200}</span>` : `<span class="pill bad">${p.http_status ?? 'ERR'}</span>`}</td>
      <td class="small">${p.reported_prompt ?? '-'} / ${p.reported_completion ?? '-'} / ${(p.reported_cached ?? 0) + (p.reported_cache_read ?? 0)}</td>
      <td class="small">${p.local_prompt_tokens ?? '-'} / ${p.local_completion_tokens ?? '-'}</td>
      <td class="small">${p.latency_ms ?? '-'}${p.ttft_ms ? ` (ttft ${p.ttft_ms})` : ''}</td>
      <td class="small muted">${esc(short(p.response_excerpt || p.error || '', 80))}</td></tr>`).join('')}</tbody></table>`;
}

/* ---------------------------------------------------------------- banks */
routes.banks = async () => {
  const main = $('#main');
  main.innerHTML = `<h1>检测题库</h1>
    <p class="muted">题库为 YAML：内置层（随升级更新）+ 用户层（data/banks/ 覆盖）。用户层与内置层按 id 合并。</p>
    <div class="card" id="banks">加载中…</div><div id="bank-editor"></div>`;
  const { banks } = await api('/api/banks');
  $('#banks').innerHTML = `<table><thead><tr><th>题库</th><th>说明</th><th>条数</th><th>分类</th><th>用户覆盖</th><th></th></tr></thead><tbody>
    ${banks.map((b) => `<tr><td class="mono">${esc(b.name)}</td><td>${esc(b.title || '')}</td>
      <td>${b.probe_count}</td><td class="small">${esc(Object.entries(b.categories || {}).map(([k, v]) => `${k}:${v}`).join(' '))}</td>
      <td>${b.has_user_override ? '✓' : ''}</td>
      <td><button data-b="${esc(b.name)}">查看/编辑</button></td></tr>`).join('')}</tbody></table>`;
  $$('#banks button').forEach((btn) => btn.onclick = () => editBank(btn.dataset.b));
};

async function editBank(name) {
  const box = $('#bank-editor');
  box.innerHTML = '加载中…';
  const { data } = await api(`/api/banks/${name}`);
  box.innerHTML = `<h2>编辑题库：${esc(name)}</h2>
    <p class="small muted">保存会写入 data/banks/${esc(name)}.yaml（用户层）。内置条目只可改不可删；新增条目写入用户层。</p>
    <textarea id="bank-text">${esc(stringifyYamlish(data))}</textarea>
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
routes.settings = async () => {
  const main = $('#main');
  main.innerHTML = `<h1>设置</h1>
    <h2>检测项开关与权重</h2><div class="card" id="checks">加载中…</div>
    <h2>运行参数（config.yaml）</h2>
    <p class="small muted">可直接编辑 JSON（与 YAML 等价），保存后立即生效并写入 config.yaml。</p>
    <textarea id="cfg-text"></textarea>
    <div class="bar"><button class="primary" id="cfg-save">保存配置</button></div><pre id="cfg-out"></pre>`;
  const [checks, cfg] = await Promise.all([api('/api/checks'), api('/api/config')]);
  $('#checks').innerHTML = `<table><thead><tr><th>检测项</th><th>说明</th><th>启用</th><th>权重</th></tr></thead><tbody>
    ${checks.checks.map((c) => `<tr><td>${esc(c.title)}<div class="small muted mono">${esc(c.check_id)}</div></td>
      <td class="small">${esc(c.description)}</td>
      <td><input type="checkbox" data-check="${c.check_id}" ${c.enabled ? 'checked' : ''} /></td>
      <td style="width:90px"><input type="number" step="0.1" data-weight="${c.check_id}" value="${c.weight}" /></td></tr>`).join('')}</tbody></table>
    <div class="bar"><button class="primary" id="checks-save">保存检测项设置</button></div>`;
  $('#cfg-text').value = JSON.stringify(cfg.config, null, 2);
  $('#cfg-save').onclick = async () => {
    try {
      const parsed = JSON.parse($('#cfg-text').value);
      await api('/api/config', { method: 'PUT', body: { config: parsed } });
      $('#cfg-out').textContent = '已保存';
      toast('配置已保存');
    } catch (e) { $('#cfg-out').textContent = '保存失败：' + e.message; }
  };
  $('#checks-save').onclick = async () => {
    const body = {};
    $$('#checks input[data-check]').forEach((i) => {
      body[i.dataset.check] = body[i.dataset.check] || {};
      body[i.dataset.check].enabled = i.checked;
    });
    $$('#checks input[data-weight]').forEach((i) => {
      body[i.dataset.weight] = body[i.dataset.weight] || {};
      body[i.dataset.weight].weight = Number(i.value);
    });
    await api('/api/config', { method: 'PUT', body: { config: { checks: body } } });
    toast('检测项设置已保存');
  };
};

/* ---------------------------------------------------------------- health */
(async () => {
  try { const h = await api('/api/health'); $('#health').textContent = `v${h.version} 运行中`; }
  catch (e) { $('#health').textContent = '服务不可用'; }
})();
