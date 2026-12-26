"""Self-contained replay of the four local demo runs. No browser runtime needed."""
from html import escape


def _e(value):
    return escape(str(value), quote=True)


_LABELS = {
    "A": ("漏项与错序", "先漏掉 H5，补上后又写反了动作顺序。连过两道检查，才能交付。"),
    "B": ("时序错误", "十个编号都能对上，但如果先释放旧响应，就复现不了迟到覆盖。"),
    "C": ("完整对照", "完整稿应该直接进入导出检查。额外生成一轮只会增加无效工作。"),
    "STUCK": ("返工无进展", "修订者反复交回原稿。比较完整用例和审查结果，识别无进展并保留草稿。"),
}
_STYLE = """
*{box-sizing:border-box}
body{margin:0;background:#f2f5f3;color:#173c37;font:15px/1.68 system-ui,"Microsoft YaHei",sans-serif}
main{max-width:1140px;margin:auto;padding:34px 24px}
header,section{border-radius:18px;padding:28px 32px}
header{background:radial-gradient(circle at top right,#296556,transparent 54%),#103e37;color:white}
header b,header small{color:#c4f297}
header p{color:#e0ede5;max-width:820px}
small,footer{color:#506c67;font-size:13px}
h1,h2,h3,p{margin:6px 0}
h1{font-size:clamp(24px,3.4vw,38px);letter-spacing:-.03em}
h2{font-size:22px}
h3{font-size:17px;margin:24px 0 6px}
small{display:block}
nav,.columns{display:flex;gap:12px;flex-wrap:wrap}
nav{margin:20px 0 14px}
label,.case{flex:1 1 225px}
label{border:1px solid #cadbd5;border-radius:13px;padding:14px 18px;background:white;cursor:pointer}
label:hover{border-color:#0d7458}
label b{font-size:16px}
label small{margin-top:4px}
input{position:absolute;clip-path:inset(50%);width:1px;height:1px}
section{display:none;background:white;border:1px solid #dce7e0;overflow-wrap:anywhere}
.title{display:flex;gap:14px;align-items:center;justify-content:space-between;flex-wrap:wrap}
.title a{border-radius:9px;background:#0d644f;color:white;padding:9px 15px;text-decoration:none;white-space:nowrap}
.title a:hover{text-decoration:underline}
.scroller{overflow:auto;margin:14px 0}
table{width:100%;border-collapse:collapse;text-align:left;font-size:14px;min-width:590px}
th{background:#ecf4f0;font-size:13px}
td,th{padding:11px 12px;border-bottom:1px solid #deebe4}
td:nth-child(-n+4),th{white-space:nowrap;font-variant-numeric:tabular-nums}
.ok,.bad{font-weight:650;color:#106d50}
.bad{color:#954307}
.note,.case{border-radius:12px;padding:14px 18px;background:#f3f7f5;font-size:14px}
.note{border-left:4px solid #148569;margin:16px 0}
.fail{background:#fff3e4;border-color:#b04b0c}
.case{border:1px solid #dbe6e1;background:white}
.case strong{display:block;margin:6px 0}
.case p{font-size:13px}
ol,ul{padding-left:21px;margin:8px 0}
li{margin:4px 0}
mark{color:#853814;background:#ffefcf}
.okline{color:#0b604a;background:#daf4e5}
summary{cursor:pointer;font-weight:600}
details{border-top:1px solid #deebe4;padding-top:14px;margin-top:20px}
code{font-size:12px}
footer{margin:16px 0}
@media(max-width:690px){main{padding:15px}header,section{padding:17px}nav{gap:7px}label{flex-basis:42%;padding:9px}label b{font-size:14px}.case{flex-basis:100%}}
@media print{main{padding:0}nav,input{display:none}section{display:block;break-before:page}header{background:white;color:inherit}header p,header b,header small{color:inherit}.case{break-inside:avoid}.title a{display:none}}
""" + "".join(
    f"#t{k}:checked ~ #s{k}{{display:block}}"
    f"#t{k}:checked ~ nav [for=t{k}]{{border-color:#127151;background:#e0f5e9;box-shadow:inset 0 0 0 1px #127151}}"
    f"#t{k}:focus-visible ~ nav [for=t{k}]{{outline:3px solid #1875ab}}"
    for k in _LABELS
)


def _score(n, total):
    return f'<td class="{"ok" if n == total else "bad"}">{_e(n)} / {_e(total)}</td>'


def _round(row):
    r = row["report"]
    issues = "".join(f'<div><b>{_e(i["code"])}</b>　{_e(i["reason"])}</div>' for i in r["issues"])
    return (
        f'<tr><td>第 {_e(row["round"])} 轮</td>'
        + _score(r["structural"], r["total"]) + _score(r["effective"], r["total"])
        + _score(r["p0_effective"], r["p0_total"])
        + f'<td>{issues or "全量验收通过。"}</td></tr>'
    )


def _case(row, previous, target):
    current = {c["id"]: c for c in row["cases"]}
    c = current["C06"]
    passing = next(r["status"] for r in row["report"]["rows"] if r["oid"] == "O06") == "pass"
    comparison = "初稿"
    if previous:
        changed = sorted(k for k in current.keys() | previous.keys() if current.get(k) != previous.get(k))
        if changed:
            same = len(current.keys() & previous.keys() - set(changed))
            comparison = f'修改 {_e("、".join(changed))}，另 {same} 条不变'
        else:
            comparison = f'{len(current)} 条用例均未修改'
    actions = []
    for index, step in enumerate(c["steps"]):
        text = _e(step)
        if target["steps"][index:index + 1] != [step]:
            text = f"<mark>{text}</mark>"
        elif passing and index in (1, 2):
            text = f'<mark class="okline">{text}</mark>'
        actions.append(f"<li>{text}</li>")
    checks = "".join(f"<li>{_e(t)}</li>" for t in c["checks"])
    return f"""<div class="case"><small>第 {_e(row["round"])} 轮 · {comparison}</small>
    <strong class="{'ok' if passing else 'bad'}">C06 → {_e(c['oid'])} · {_e(c['platform'])}</strong>
    <b>{_e(c['title'])}</b><small>{_e(c["source"])}</small>
    <p>{_e(c["precondition"])}</p><ol>{''.join(actions)}</ol>
    <b>预期结果</b><ul>{checks}</ul></div>"""

def _section(k, run):
    rows = run["history"]
    target = next(o for o in run["spec"]["items"] if o["id"] == "O06")
    success = run["status"] == "SUCCEEDED"
    link = f"{k}.xlsx" if success else f"{k}-draft.xlsx"
    cards, previous = [], None
    for row in rows:
        cards.append(_case(row, previous, target))
        previous = {c["id"]: c for c in row["cases"]}
    logs = "".join(f'<li>{_e(event["msg"])}</li>' for event in run["events"])
    return f"""<section id="s{k}">
    <div class="title"><div><small>{_e(run["id"])}　·　{_e(run["status"])}</small>
    <h2>{k}　{_LABELS[k][0]}</h2></div>
    <a href="{link}">打开{'正式版' if success else '未通过草稿'} XLSX ↗</a></div>
    <p>{_LABELS[k][1]}</p>
    <div class="scroller"><table>
    <thead><tr><th>轮次</th><th>结构覆盖</th><th>有效覆盖</th><th>P0 有效</th><th>本轮审查记录</th></tr></thead>
    <tbody>{''.join(_round(row) for row in rows)}</tbody></table></div>
    <small>结构覆盖检查用例关联及字段完整性。有效覆盖还核对操作顺序和断言。P0 是本次优先复核的高风险项。</small>
    <div class="note {'' if success else 'fail'}"><b>{'已交付' if success else '未完成'}</b>　{_e(run["message"])}</div>
    <h3>追踪第六条用例 C06</h3>
    <p>必测项 O06 · {_e(target["source"])} · {_e(target["platform"])}　{_e(target["requirement"])}</p>
    <p><small>橙色标出与 O06 基准不符的动作，绿色标出通过验收的关键步骤。每次修改量由相邻两版逐条比对得出。</small></p>
    <div class="columns">{''.join(cards)}</div>
    <details><summary>控制器的全部运行记录（{len(run["events"])} 条）</summary>
    <ol>{logs}</ol><small>范围摘要　<code>{_e(run["scope_hash"])}</code></small></details>
    </section>"""


def render_replay(runs: list[dict]) -> str:
    """Render actual snapshots; the demo filenames depend on these final states."""
    by_key = {run["scenario"]: run for run in runs}
    if len(runs) != len(_LABELS) or by_key.keys() != _LABELS.keys():
        raise ValueError("回放须包含 A、B、C、STUCK 各一次。")
    inputs, labels, sections = [], [], []
    for k, (title, _) in _LABELS.items():
        run = by_key[k]
        if run["status"] != ("INCOMPLETE" if k == "STUCK" else "SUCCEEDED"):
            raise ValueError(f"场景 {k} 的最终状态与回放文件名不符。")
        status = "未完成" if k == "STUCK" else "已交付"
        checked = " checked" if k == "A" else ""
        inputs.append(f'<input name="demo" type="radio" id="t{k}"{checked}>')
        labels.append(f'<label for="t{k}"><b>{k} · {title}</b><small>{len(run["history"])} 轮 · {status}</small></label>')
        sections.append(_section(k, run))
    return f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
    <meta name="viewport" content="width=device-width,initial-scale=1">
    <title>TraceLoop · 离线回放</title><style>{_STYLE}</style></head>
    <body><main><header><b>TraceLoop　/　离线回放</b>
    <h1>交了十条用例，为什么还要返工？</h1>
    <p>巡查员在手机上手选乙市乙县后，迟到的默认响应可能把页面改回甲市甲县。
    验收要检查 H5 是否被漏掉，还要确认测试步骤能真正触发这次覆盖。</p>
    <small>选择下方场景回看本地模拟运行的真实记录。此页只读，无需启动服务。</small></header>
    {''.join(inputs)}<nav aria-label="切换场景">{''.join(labels)}</nav>{''.join(sections)}
    <footer>固定模板与规则核验 · 未调用大模型，未执行真实业务系统测试。通过仅表示用例设计满足冻结范围。</footer>
    </main></body></html>"""
