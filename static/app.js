'use strict';
const $ = selector => document.querySelector(selector);
const esc = value => String(value ?? '').replace(/[&<>"']/g, c => (
  {'&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;'}[c]
));
const wrap = (list, f) => (list || []).map(f).join('');
const names = {A:'A · 漏测 H5', B:'B · 操作顺序颠倒', C:'C · 完整对照', STUCK:'返工无进展', CUSTOM:'导入候选稿'};
const states = {QUEUED:'排队中', RUNNING:'运行中', PAUSED:'已暂停', CANCELLED:'已取消',
  FAILED:'运行失败', INCOMPLETE:'未完成', SUCCEEDED:'已通过'};
const stages = {GENERATE:'生成', REVIEW:'验收', REPAIR:'返工', EXPORT:'导出', END:'结束'};
const active = run => run && ['QUEUED', 'RUNNING', 'PAUSED'].includes(run.status);
const badge = run => {
  const tone = ({SUCCEEDED:'ok', PAUSED:'warn', INCOMPLETE:'warn', FAILED:'bad', CANCELLED:'dim'})[run.status] || 'working';
  return `<span class="chip ${tone}"><i></i>${esc(states[run.status] || run.status)}</span>`;
};
const time = (stamp, day=false) => {
  const d = new Date(stamp);
  if (isNaN(d)) return esc(stamp);
  const hm = d.toLocaleTimeString('zh-CN', {hour12:false});
  return day ? `${d.getMonth()+1}/${d.getDate()} ${hm}` : hm;
};
const runPath = id => `/api/runs/${encodeURIComponent(id)}`;
const task = $('#task');
let template, spec, run, selected = null, tab = 'review', round = 0, request = 0, etag, cases;
let pending = false, netBusy = false, cached = '', lastRuns = '', retryKey, retryBody, busyList = false;
const urlId = () => new URLSearchParams(location.search).get('run');
const scenario = () => cases ? 'CUSTOM' : task.elements.scenario.value;

async function api(path, opts={}) {
  const response = await fetch(path, {cache:'no-store', ...opts, signal:AbortSignal.timeout(12000)});
  const data = await response.json();
  if (response.ok) {
    if (path==='/api/template') etag = response.headers.get('etag');
    return data;
  }
  const error = data?.detail ?? `请求失败 (${response.status})`;
  throw new Error(Array.isArray(error) ? error.map(x => `${(x.loc||[]).join('.')} ${x.msg}`).join('；') : String(error));
}
function notify(selector, error) {
  const el = $(selector);
  el.hidden = !error;
  el.textContent = error instanceof Error ? error.message : error || '';
}
function showDialog(title, html) {
  $('#dialog-title').textContent = title;
  $('#dialog-body').innerHTML = html;
  $('#dialog').showModal();
  $('#dialog').scrollTop = 0;
}
function steps(item) {
  return `<div class="detail">
    <p><strong>前置条件</strong>　${esc(item.precondition)}</p>
    <div class="pair">
      <div><b>操作步骤</b><ol>${wrap(item.steps,x=>`<li>${esc(x)}</li>`)}</ol></div>
      <div><b>预期结果</b><ul>${wrap(item.checks,x=>`<li>${esc(x)}</li>`)}</ul></div>
    </div></div>`;
}
function scopeSection(s) {
  return `<div class="sheet">
    <h3>${esc(s.title)}</h3>
    <p class="muted">点击必测项查看前提、动作和断言。P0 代表优先复核项。</p>
    ${wrap(s.items,(o,i)=>`<details data-detail="spec${i}">
      <summary><span class="mono">${esc(o.id)}</span><b>${esc(o.platform)} · ${esc(o.priority)}</b>
        <span>${esc(o.requirement)}<small>${esc(o.rule)}　${esc(o.source)}</small></span></summary>
      ${steps(o)}</details>`)}
    <div class="note"><b>范围外 · 待澄清</b>${wrap(s.exclusions,x=>`<p>${esc(x)}</p>`)}</div>
    </div>`;
}
function scope(frozen=false) {
  const s = frozen ? run.spec : spec;
  showDialog(frozen?'本次任务的冻结范围':'新任务的验收范围', scopeSection(s) + (frozen ? '' :
    `<details class="json">
      <summary>编辑新任务模板 JSON</summary>
      <p class="muted">可调整标题、需求、前置条件、步骤和断言。保留编号、来源、端、风险等级及待澄清项。修改仅在本页有效，提交时由服务端校验。</p>
      <textarea id="editor" aria-label="模板 JSON" spellcheck="false">${esc(JSON.stringify(s,null,2))}</textarea>
      <div class="actions">
        <button class="primary" data-action="apply">用于新任务</button>
        <button class="outline" data-action="reset">恢复默认模板</button>
      </div><p role="alert" id="editor-error" hidden></p></details>`));
}
function applyScope(reset) {
  try {
    const candidate = reset ? template : JSON.parse($('#editor').value);
    const valid = list => Array.isArray(list) && list.length && list.every(x=>typeof x==='string');
    if (typeof candidate?.title!=='string' || !Array.isArray(candidate.items) || candidate.items.length!==template.items.length ||
        !valid(candidate.exclusions) || candidate.items.some(o => !valid([o?.id,o?.requirement,o?.precondition]) ||
          !valid(o.steps) || !valid(o.checks))) {
      throw new Error('请保留模板的完整结构，步骤与断言均为非空字符串列表。');
    }
    if (candidate.items.some((o,i)=>['id','platform','rule','priority','source'].some(k=>o[k]!==template.items[i][k])) ||
        JSON.stringify(candidate.exclusions)!==JSON.stringify(template.exclusions)) {
      throw new Error('请保留原模板的必测项编号、顺序、端、规则、优先级、来源及待澄清项。');
    }
    spec = candidate;
    $('#scope').textContent = spec===template?'查看范围 ↗':'自定义范围 ↗';
    $('#dialog').close();
    notify('#error', '');
    selectRun(null);
  } catch (err) { notify('#editor-error', err); }
}
function editDraft() {
  const sample = spec.items.map(o=>({
    id:o.id.replace(/^O/,'C'),oid:o.id,platform:o.platform,title:o.platform+' · '+o.requirement,
    precondition:o.precondition,steps:o.steps,checks:o.checks,source:o.source
  }));
  showDialog('导入候选稿',`<p class="muted">在下方粘贴十条用例的 JSON 数组，或直接调整示例中某一条的步骤。提交后会按当前范围逐项验收。选择预设场景可退出导入模式。</p>
    <textarea id="incoming" aria-label="候选稿 JSON" spellcheck="false">${esc(JSON.stringify(cases || sample,null,2))}</textarea>
    <div class="actions"><button class="primary" data-action="import">使用这份候选稿</button></div>
    <p role="alert" id="editor-error" hidden></p>`);
}
function importDraft() {
  try {
    const incoming = JSON.parse($('#incoming').value);
    if (!Array.isArray(incoming) || incoming.length!==10) throw new Error('请提供包含十条用例的 JSON 数组。');
    cases = incoming;
    task.querySelectorAll('input[name=scenario]').forEach(el=>el.checked=false);
    $('#upload').textContent = '✓ 已导入 10 条 · 编辑候选稿';
    $('#dialog').close();
    notify('#error','');
    selectRun(null);
  } catch (err) { notify('#editor-error', err); }
}
function preview() {
  if (!spec) return `<section class="card pad">正在读取本地验收模板…</section>`;
  const plan = {
    A:[['首轮 · 结构检查','PC 用例重复，H5 漏测。'],['第 2 轮 · 步骤检查','补回 H5，发现动作写反。'],['第 3 轮 · 全量复验','修正时序，再检查全部用例。']],
    B:[['首轮 · 步骤检查','检查手选与旧响应的先后顺序。'],['第 2 轮 · 全量复验','修正顺序并重新核验十项。']],
    C:[['首轮 · 全量验收','十项均通过，跳过返工。'],['导出','生成正式用例和验收记录。']],
    STUCK:[['首轮 · 步骤检查','发现时序错误。'],['返工 · 未改变','检查是否重复交回原稿。'],['受限停止','保留缺陷和草稿，不标记成功。']],
    CUSTOM:[['导入','读取十条自定义用例。'],['全量核验','按模板逐项检查结构和步骤。'],['判断交付','通过后生成正式版。']]
  }[scenario()];
  const budget = task.elements.auto_repair.checked ? Number(task.elements.max_rounds.value) : 1;
  const max = ['C','CUSTOM'].includes(scenario()) ? plan.length : budget;
  const groups = [...new Set(spec.items.map(o=>o.platform))];
  return `<section class="intro card">
    <span class="eyebrow">场景预览　/　${esc(names[scenario()])}</span>
    <h1>${esc(spec.title)}</h1>
    <p>生成的十条用例能覆盖十个必测项吗？<br>观察控制器如何发现遗漏、纠正操作顺序，并决定能否交付。</p>
    <div class="flow">${wrap(plan.slice(0,max), ([head,desc],i)=>`<div><span>0${i+1}</span>
      <b>${head}</b><p>${desc}</p></div>`)}</div>
    <small>${max<plan.length ? '按当前设置将提前停止并保留草稿。' : '以上为模拟场景的预期路径，点击运行后查看实际结果。'}</small>
  </section>
  <section class="card pad">
    <div class="line"><h2>验收范围</h2><button class="text" data-action="scope">核对全部条款 ↗</button></div>
    <p class="muted">${new Set(spec.items.map(o=>o.rule)).size} 条业务规则，共 ${spec.items.length} 项，其中 ${spec.items.filter(o=>o.priority==='P0').length} 项为 P0。选择编号查看依据。</p>
    ${wrap(groups,p=>`<div class="platform"><b>${esc(p)}</b>${wrap(spec.items.filter(o=>o.platform===p),o=>
      `<button class="outline mono" data-action="obligation" data-key="${esc(o.id)}">${esc(o.id)} <span>${esc(o.priority)}</span></button>`)}</div>`)}
    <div class="note"><b>范围外 · 待澄清</b>${wrap(spec.exclusions,x=>`<p>${esc(x)}</p>`)}</div>
  </section>`;
}
function controls(r) {
  const toggle = r.status==='PAUSED' ? ['resume','继续运行'] : ['pause','暂停'];
  const link = runPath(r.id)+'/export';
  return `<div class="actions">${active(r) ?
    `<button class="outline" data-action="${toggle[0]}">${toggle[1]}</button>
    <button class="outline danger" data-action="cancel">取消任务</button>`:''}
    ${r.status==='SUCCEEDED' ? `<a class="primary" href="${link}">↓ 下载正式版 XLSX</a>` :
      (!active(r) && r.round>0 && r.cases?.length ? `<a class="outline" href="${link}?draft=true">↓ 下载未通过草稿</a>` : '')}
    <button class="text" data-action="frozen">查看冻结范围 ↗</button></div>`;
}
function progress(report) {
  if(!report) return '';
  const metrics = [
    ['结构覆盖', report.structural, report.total],
    ['有效覆盖', report.effective, report.total],
    ['P0 有效覆盖', report.p0_effective, report.p0_total]
  ];
  return `<div class="metrics">${wrap(metrics, ([label,n,max])=>`
    <div class="${n < max?'low':''}"><span>${label}</span>
      <strong>${esc(n)}<em> / ${esc(max)}</em></strong>
      <progress max="${esc(max)}" value="${esc(n)}" aria-label="${label}"></progress>
    </div>`)}</div>`;
}
function issues(report) {
  if (!report.issues.length) return `<div class="note ok">本轮验收未发现缺项或规则冲突。</div>`;
  return wrap(report.issues, i=>`<div class="note warn">
    <b>${esc([i.oid,i.case_id,i.code].filter(Boolean).join(' · '))}</b>
    <p>${esc(i.reason)}</p><p>建议　${esc(i.suggestion)}</p></div>`);
}
function review(v) {
  const report = v.report;
  if (!report) return '<p class="muted">尚无验收结果。可在运行轨迹中查看进度。</p>';
  return progress(report)+issues(report)+`
    <h3>逐项证据 <small>展开查看实际用例、步骤和断言</small></h3>
    ${wrap(report.rows,(row,i)=>{
      const o = run.spec.items.find(o=>o.id===row.oid) || {};
      const list = v.cases.filter(c=>row.case_ids.includes(c.id));
      return `<details data-detail="row${i}">
        <summary><span class="mono">${esc(row.oid)}</span>
          <span class="chip ${row.status==='pass'?'ok':'warn'}">${({pass:'通过',missing:'缺失',invalid:'无效'})[row.status] || '待检'}</span>
          <span>${esc(o.platform)} · ${esc(o.requirement)}<small>${esc(o.source)}　${esc(row.case_ids.join(' / ') || '无关联用例')}</small></span>
        </summary>
        ${wrap(list,c=>`<h4>${esc(c.id)} · ${esc(c.title)} · ${esc(c.platform)}</h4>${steps(c)}`)}
        <h4>验收依据 · ${esc(o.rule)} · ${esc(o.priority)}</h4>${steps(o)}
      </details>`;
    })}`;
}
function compare(v) {
  const previous = run.history.find(h=>h.round===v.round-1);
  if (!previous) return `<div class="note">这是首轮候选稿。${run.history.length>1?'选择后续轮次可查看逐条修改。':'后续轮次将与本轮比较。'}</div>`;
  if (!v.changed.length) return '<div class="note warn">本轮与上一轮一致，未修改任何用例。</div>';
  return `<p>较第 ${previous.round} 轮修改 ${esc(v.changed.join('、'))}，其余用例原样保留。</p>
    ${wrap(v.changed,id=>{
      const a = previous.cases.find(c=>c.id===id), b = v.cases.find(c=>c.id===id);
      const display = (c,other) => {
        if (!c) return '<p>无此用例</p>';
        const line = (val,prev)=>val===prev ? esc(val) : `<mark>${esc(val)}</mark>`;
        return `<h4>${esc(c.id)} · ${line(c.oid,other?.oid)} · ${line(c.platform,other?.platform)}</h4>
          <b>${line(c.title,other?.title)}</b>
          <small>${line(c.source,other?.source)}</small>
          <p>前提　${line(c.precondition,other?.precondition)}</p>
          <ol>${wrap(c.steps,(s,i)=>`<li>${line(s,other?.steps[i])}</li>`)}</ol>
          <ul>${wrap(c.checks,(s,i)=>`<li>${line(s,other?.checks[i])}</li>`)}</ul>`;
      };
      return `<div class="pair comparison">
        <div><span>修改前 · 第 ${previous.round} 轮</span>${display(a,b)}</div>
        <div><span>修改后 · 第 ${v.round} 轮</span>${display(b,a)}</div></div>`;
    })}`;
}
function timeline(r) {
  return `<ol class="timeline">${wrap(r.events,e=>`<li><small>${time(e.time)}　${e.round?`第 ${esc(e.round)} 轮 · `:''}${esc(stages[e.stage]||e.stage)}</small>${esc(e.msg)}</li>`)}</ol>`;
}
function workspace(r) {
  const v = r.history.find(h=>h.round===round) || r.history.at(-1);
  const selectedVersion = !v ? '<p class="muted">尚无已验收的版本。可在运行轨迹中查看进度。</p>' :
    `<div class="versions">${wrap(r.history,h=>`<button class="outline" data-action="round" data-key="${h.round}" aria-pressed="${h.round===v.round}">第 ${h.round} 轮　${h.report.effective}/${h.report.total}</button>`)}</div>` +
    (tab==='review'?review(v):compare(v));
  return `<section class="card pad">
    <div class="line"><span class="eyebrow">${esc(names[r.scenario])}　/　${esc(r.id)}</span>${badge(r)}</div>
    <h1>${esc(r.title)}</h1>
    <p class="muted">${time(r.created_at,true)}　·　${r.round ? `第 ${r.round} / ${r.max_rounds} 轮`:'等待首轮'}　·　${r.auto_repair?'自动返工':'仅验收'}　·　${esc(stages[r.stage] || r.stage)}</p>
    <p class="message">${esc(r.message)}</p>${controls(r)}
  </section>
  <section class="card pad">
    <div class="tabs">${wrap([['review','验收明细'],['compare','修订对比'],['events','运行轨迹']],([key,title])=>
      `<button data-action="tab" data-key="${key}" aria-pressed="${key===tab}">${title}</button>`)}</div>
    ${tab==='events'?timeline(r):selectedVersion}
  </section>`;
}
function paint(force=false) {
  const version = [selected,run?.revision,tab,round].join('|');
  if (!force && version===cached) return;
  cached = version;
  const root = $('#result');
  const opened = [...root.querySelectorAll('details[open]')].map(d=>d.dataset.detail);
  const focus = root.contains(document.activeElement) ? document.activeElement : null;
  root.innerHTML = run ? workspace(run) : selected ? '<section class="card pad">正在读取任务…</section>' : preview();
  if (!force) root.querySelectorAll('details').forEach(d=>d.open=opened.includes(d.dataset.detail));
  if (focus) {
    const target = [...root.querySelectorAll('button,summary')].find(b=>b.tagName===focus.tagName && b.textContent===focus.textContent);
    target?.focus({preventScroll:true});
  }
  if (run) $('#announce').textContent = `${states[run.status]} ${run.message}`;
}
function displayRuns(list) {
  const version = JSON.stringify([selected,...list.map(r=>[r.id,r.revision])]);
  if (version===lastRuns) return;
  lastRuns = version;
  $('#past').innerHTML = wrap(list,r=>`
    <button class="past line" data-action="select" data-key="${esc(r.id)}" aria-pressed="${r.id===selected}">
      <span>${esc(names[r.scenario])}<small>${time(r.created_at,true)} · ${esc(r.id.slice(-4))}</small></span>
      ${badge(r)}</button>`) || '<p class="muted">运行后，可在这里回看每次验收。</p>';
}
async function refresh() {
  if (pending || netBusy) return;
  netBusy=true;
  const key = request;
  try {
    if (!template) {
      spec = template = await api('/api/template');
      $('#start').disabled = $('#scope').disabled = $('#upload').disabled = false;
      paint(true);
    }
    const list = await api('/api/runs');
    if (request!==key || pending) return;
    busyList = list.some(r=>['QUEUED','RUNNING'].includes(r.status));
    displayRuns(list);
    if (selected && (!run || run.revision!==list.find(r=>r.id===selected)?.revision)) {
      const result = await api(runPath(selected));
      if (request===key && !pending) {
        run=result;
        paint();
      }
    }
    notify('#network','');
  } catch (err) {
    if (request===key) notify('#network',`本地数据刷新失败，正在重试。${err.message}`);
  } finally {
    netBusy=false;
    if (key!==request) refresh();
  }
}
function selectRun(id, value=null, push=true) {
  request++;
  selected=id;
  run=value;
  tab='review'; round=0;
  if (push && urlId()!==id) history.pushState(null,'',id?'?run='+encodeURIComponent(id):location.pathname);
  paint(true);
  refresh();
  if (id && matchMedia('(max-width: 780px)').matches) $('#result').scrollIntoView();
}
async function submit(action) {
  if (pending || !spec) return;
  if (action==='cancel' && !confirm('取消本次任务？已提交的记录会保留，取消后无法续跑。')) return;
  const create = action==='start';
  const key = ++request;
  pending=true;
  $('#start').disabled=true;
  notify('#error','');
  try {
    let result;
    if (create) {
      const body = JSON.stringify({scenario:scenario(),spec,cases,max_rounds:+task.elements.max_rounds.value,auto_repair:task.elements.auto_repair.checked});
      if (retryBody!==body) {
        retryBody=body;
        retryKey=crypto.randomUUID();
      }
      const headers={'Content-Type':'application/json', 'Idempotency-Key':retryKey};
      if (etag) headers['If-Match']=etag;
      result=await api('/api/runs',{method:'POST',body,headers});
      retryBody=null;
    } else result=await api(runPath(selected)+'/'+action,{method:'POST'});
    if (key===request) {
      if (create) selectRun(result.id,result);
      else { run=result; paint(); }
    }
  } catch (err) {
    notify('#error',err);
    $('#error').scrollIntoView({block:'nearest'});
  } finally {
    $('#start').disabled=false;
    pending=false;
    refresh();
  }
}
$('#scope').onclick=()=>scope();
$('#upload').onclick=editDraft;
$('#close').onclick=()=>$('#dialog').close();
$('#preview').onclick=()=>selectRun(null);
task.onchange=e=>{
  if(e.target.name==='scenario') {
    cases=undefined;
    $('#upload').textContent='导入候选稿 JSON ↗';
  }
  if (!selected) paint(true);
};
task.onsubmit=e=>{e.preventDefault(); submit('start');};
document.addEventListener('click',e=>{
  const button=e.target.closest('button[data-action]');
  if (!button) return;
  const {action,key}=button.dataset;
  switch(action) {
    case 'select': selectRun(key); break;
    case 'pause': case 'resume': case 'cancel': submit(action); break;
    case 'tab': tab=key; paint(true); break;
    case 'round': round=Number(key)===run.history.at(-1)?.round?0:Number(key); paint(true); break;
    case 'scope': scope(); break;
    case 'frozen': scope(true); break;
    case 'apply': case 'reset': applyScope(action==='reset'); break;
    case 'import': importDraft(); break;
    case 'obligation': {
      const o=spec.items.find(o=>o.id===key);
      if (o) showDialog(`${o.id} · ${o.platform} · ${o.source}`,`<h3>${esc(o.requirement)}</h3>${steps(o)}`);
      break;
    }
  }
});
window.onpopstate=()=>selectRun(urlId(),null,false);
selectRun(urlId(),null,false);
let tick=0;
setInterval(()=>{
  tick=(tick+1)%10;
  if(!document.hidden && (busyList || active(run) || !template || !tick)) refresh();
},650);
document.onvisibilitychange=()=>{if(!document.hidden) refresh();};
