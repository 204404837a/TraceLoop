"""TraceLoop V1 离线模板生成器和确定性评审器。

生成器模拟交稿及缺陷。评审器只读取确认后的基线和实际候选稿，
按字段、动作顺序和断言集合做确定性比较，不推断自然语言的语义。
"""

from collections import Counter, defaultdict
from copy import deepcopy
import re


_EXCLUSION = "Q01 · D1 §5 账号仅配置市、未配置县时的行为待确认，本版不计入覆盖率。"


def default_spec():
    """每次返回新副本，包括同一规则下两个端的独立动作和断言列表。"""
    items = []

    def add(rule, requirement, precondition, steps, checks):
        for platform in (("PC", "H5") if rule <= 4 else ("API",)):
            items.append({
                "id": f"O{len(items) + 1:02d}",
                "rule": f"R{rule}",
                "source": f"D1 §{rule}" if rule <= 4 else f"D2 §{rule - 4}",
                "platform": platform,
                "priority": "P0" if rule in (2, 3, 5) else "P1",
                "requirement": requirement,
                "precondition": precondition,
                "steps": [step.replace("{端}", platform) for step in steps],
                "checks": list(checks),
            })

    add(1, "新增时带出完整默认区划，保留详细地址",
        "账号默认甲市甲县，详细地址预填“东街 8 号”。",
        ["打开{端}新增建筑页。", "不操作市县，等待完整默认响应。"],
        ["市、县显示甲市、甲县。", "详细地址仍为“东街 8 号”。"])
    add(2, "编辑时默认区划不得覆盖原值",
        "原记录为乙市乙县，账号默认甲市甲县。",
        ["打开{端}编辑页。", "等待记录回显及默认加载结束，不手动修改市县。",
         "保存并重新查询原记录。"],
        ["页面回显乙市乙县，默认值未覆盖原值。", "保存后回查仍为乙市乙县。"])
    add(3, "迟到的默认响应不得覆盖手选区划",
        "甲市甲县与乙市乙县均合法。可控制默认响应时机，能查看提交报文和详情。",
        ["进入{端}新增页，挂起将返回甲市甲县的默认请求 A。",
         "手选乙市乙县，填写其余必要字段。", "释放旧响应 A，等待页面处理完毕。",
         "查看界面，点击保存并抓取提交报文。", "按新记录标识重新查询详情。"],
        ["释放后界面仍显示乙市乙县。", "提交报文中的市县编号对应乙市乙县。",
         "保存后回查为乙市乙县。"])
    add(4, "无默认映射时留空，支持手选后保存",
        "账号无默认映射，市县列表中有乙市乙县。",
        ["打开{端}新增页，等待无映射结果。", "观察市县初始值。",
         "手选乙市乙县并保存。", "重新查询详情。"],
        ["市、县初始均为空。", "可手选乙市乙县并成功保存。", "回查为乙市乙县。"])
    add(5, "拒绝跨市县组合并保留原记录",
        "原记录为乙市乙县，乙县仅归属乙市。请求有更新权限。",
        ["记录原值。", "向更新接口提交甲市乙县。", "检查响应，重新查询原记录。"],
        ["服务端拒绝更新。", "原记录仍为乙市乙县，未出现部分写入。"])
    add(6, "合法区划更新成功且回查一致",
        "原记录为甲市甲县，乙市乙县为合法组合。请求有更新权限。",
        ["记录原值。", "向更新接口提交乙市乙县。", "检查响应，重新查询原记录。"],
        ["服务端接受更新。", "回查市县已从甲市甲县变为乙市乙县。"])
    return {"title": "建筑区划默认值与手选保护", "items": items, "exclusions": [_EXCLUSION]}


def _text(value, field, limit=300):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError(f"{field} 应为 1 至 {limit} 个字符的非空文本。")
    if re.search(r"[\x00-\x1f\ud800-\udfff\ufffe\uffff]", value):
        raise ValueError(f"{field} 含非法字符或换行，请将多条内容分开填写。")
    return value.strip()


def validate_spec(spec):
    """允许调整文本，保留 V1 的条款、端别、风险、来源和排除项。"""
    base = default_spec()
    if not isinstance(spec, dict) or set(spec) != set(base):
        raise ValueError("范围须包含且仅包含 title、items 和 exclusions。")
    if spec["exclusions"] != base["exclusions"]:
        raise ValueError("V1 必须保留 Q01 排除说明。")
    if not isinstance(spec["items"], list) or len(spec["items"]) != len(base["items"]):
        raise ValueError("请逐段核对 R1 至 R6，须保留 O01 至 O10 共 10 个必测项。")
    base["title"] = _text(spec["title"], "任务标题", 80)
    length = len(base["title"])
    for expected, actual in zip(base["items"], spec["items"]):
        oid = expected["id"]
        if not isinstance(actual, dict) or set(actual) != set(expected):
            raise ValueError(f"{oid} 字段不完整或出现未知字段。")
        for key in ("id", "rule", "source", "platform", "priority"):
            if actual[key] != expected[key]:
                raise ValueError(f"{oid} 的 {key} 必须为 {expected[key]}，请对照 V1 基线恢复。")
        expected["requirement"] = _text(actual["requirement"], oid + " 要求", 120)
        expected["precondition"] = _text(actual["precondition"], oid + " 前置条件")
        length += len(expected["requirement"]) + len(expected["precondition"])
        for key, label in (("steps", "步骤"), ("checks", "断言")):
            values = actual[key]
            minimum = 3 if expected["rule"] == "R3" else 1
            if not isinstance(values, list) or not minimum <= len(values) <= 20:
                raise ValueError(f"{oid} 需提供 {minimum} 至 20 条{label}。")
            cleaned = [_text(v, f"{oid} 第 {i} 条{label}") for i, v in enumerate(values, 1)]
            if len(set(cleaned)) != len(cleaned):
                raise ValueError(f"{oid} 同组{label}不得重复。")
            expected[key] = cleaned
            length += sum(map(len, cleaned))
    if length > 30_000:
        raise ValueError("可编辑文本总量超过 3 万字符，请拆分。")
    return base


def _case(item):
    return {
        "id": "C" + item["id"][1:], "oid": item["id"],
        "platform": item["platform"], "source": item["source"],
        "title": item["platform"] + " · " + item["requirement"],
        "precondition": item["precondition"],
        "steps": list(item["steps"]), "checks": list(item["checks"]),
    }


def _reverse_pair(case):
    steps = case["steps"]
    steps[1], steps[2] = steps[2], steps[1]


def generate(spec, scenario):
    """演示稿 A 用冗余副本占位，B 与 STUCK 将第 2、3 步调换。"""
    if scenario not in ("A", "B", "C", "STUCK"):
        raise ValueError("场景应为 A、B、C 或 STUCK。")
    cases = [_case(item) for item in validate_spec(spec)["items"]]
    if scenario == "A":
        cases[5] = dict(deepcopy(cases[4]), id="C06")
    elif scenario in ("B", "STUCK"):
        _reverse_pair(cases[5])
    return cases


def _nonempty(value):
    return isinstance(value, str) and bool(value.strip())


def _inspect(item, case):
    """返回结构是否合格以及关联的具体缺陷，断言按多重集合核对。"""
    defects = []
    for key, label in (("source", "来源"), ("platform", "端别")):
        if case.get(key) != item[key]:
            defects.append((key.upper(), f"{label}与确认范围不符。", f"恢复为 {item[key]}。"))
    for key, label in (("title", "标题"), ("precondition", "前置条件")):
        if not _nonempty(case.get(key)):
            defects.append(("FIELD", f"{label}缺失。", "对照基线补全。"))
    for key, label in (("steps", "步骤"), ("checks", "断言")):
        values = case.get(key)
        if not isinstance(values, list) or not values or not all(map(_nonempty, values)):
            defects.append(("FIELD", f"{label}缺失或格式错误。", "逐条列出非空文本。"))
    if set(case) - {"id", "oid", "source", "platform", "title", "precondition", "steps", "checks"}:
        defects.append(("FIELD", "含未约定字段。", "移除没有基线依据的字段。"))
    if defects:
        return False, defects

    if case["title"] != item["platform"] + " · " + item["requirement"]:
        defects.append(("TITLE", "标题与确认要求不一致。", "核对端别和要求原文。"))
    if case["precondition"] != item["precondition"]:
        defects.append(("PRECONDITION", "前置条件与确认内容不一致。", item["precondition"]))
    for key, code, label in (("steps", "STEP", "动作"), ("checks", "CHECK", "断言")):
        expected, actual = Counter(item[key]), Counter(case[key])
        for value in expected - actual:
            defects.append((code + "_MISSING", f"缺少{label}「{value}」", f"补全{label}并复验。"))
        for value in actual - expected:
            defects.append((code + "_EXTRA", f"出现重复或无依据的{label}「{value}」",
                            f"移除未确认的{label}，不得自行增加约定。"))
        if key == "steps" and expected == actual and case[key] != item[key]:
            differences = [i for i, pair in enumerate(zip(item[key], case[key]), 1)
                           if pair[0] != pair[1]]
            positions = "、".join(map(str, differences))
            reason = f"第 {positions} 步顺序错误。"
            if (item["rule"] == "R3" and differences == [2, 3]
                    and "手选" in item[key][1] and "释放" in item[key][2]):
                reason += "旧响应先于手选到达，无法验证迟到响应是否覆盖手选值。"
            defects.append(("STEP_ORDER", reason, " ".join(
                f"第 {i} 步应为「{item[key][i - 1]}」" for i in differences)))
    return True, defects


def review(spec, cases):
    """始终从基线分母开始全量核对，不能从场景、行数或前次报告推断通过。"""
    items = validate_spec(spec)["items"]
    if not isinstance(cases, list):
        raise ValueError("候选用例必须为列表。")
    known = {item["id"] for item in items}
    issues, rows = [], []
    groups, seen = defaultdict(list), set()

    def issue(oid, cid, code, reason, suggestion):
        issues.append(dict(oid=oid, case_id=cid, code=code, reason=reason, suggestion=suggestion))

    for n, case in enumerate(cases, 1):
        if not isinstance(case, dict) or not _nonempty(case.get("id")):
            issue("", "", "CASE_ID", f"第 {n} 行缺少有效用例编号。", "检查提交格式。")
            continue
        oid, cid = case.get("oid"), case["id"]
        if cid in seen:
            issue("", cid, "CASE_ID", f"第 {n} 行用例编号重复。", "须使用独立且稳定的编号。")
            continue
        seen.add(cid)
        if not _nonempty(oid) or oid not in known:
            issue("", cid, "UNKNOWN", "引用未确认的必测项。", "对照冻结范围修正关联。")
            continue
        groups[oid].append(case)

    structural = effective = p0_effective = 0
    for item in items:
        oid, cid = item["id"], "C" + item["id"][1:]
        group = sorted(groups[oid], key=lambda c: c["id"] != cid)
        status = "missing"
        if not group:
            issue(oid, cid, "MISSING", f"缺少 {item['platform']} 用例，未覆盖 {oid}。",
                  f"按 {item['source']} 补充「{item['requirement']}」。")
        else:
            primary = group[0]
            for extra in group[1:]:
                issue(oid, extra["id"], "DUPLICATE",
                      f"{oid} 已关联 {primary['id']}，{extra['id']} 重复关联。",
                      f"保留 {primary['id']}，核对冗余行应覆盖的必测项。")
            ok, defects = _inspect(item, primary)
            if primary["id"] != cid:
                ok = False
                defects.append(("CASE_ID", "用例编号与 V1 固定关联不匹配。", f"核对 {cid}。"))
            for defect in defects:
                issue(oid, primary["id"], *defect)
            structural += int(ok)
            status = "invalid" if defects else "pass"
            if status == "pass":
                effective += 1
                p0_effective += int(item["priority"] == "P0")
        rows.append(dict(oid=oid, status=status, case_ids=[c["id"] for c in group]))
    return dict(total=len(items), structural=structural, effective=effective,
                p0_total=sum(i["priority"] == "P0" for i in items), p0_effective=p0_effective,
                issues=issues, rows=rows)


def repair(spec, cases, report, scenario):
    """仅重写缺陷指向的行。A 首次模拟只修好关联但仍有时序缺陷。"""
    items = validate_spec(spec)["items"]
    result = deepcopy(cases)
    if scenario == "STUCK":
        return result
    failures = {d["case_id"] for d in report["issues"]}
    missing = {d["case_id"] for d in report["issues"] if d["code"] == "MISSING"}
    positions = {c["id"]: i for i, c in enumerate(cases)}
    for item in items:
        cid = "C" + item["id"][1:]
        if cid not in failures:
            continue
        replacement = _case(item)
        if scenario == "A" and cid == "C06" and cid in missing:
            _reverse_pair(replacement)
        if cid in positions:
            result[positions[cid]] = replacement
        elif cid in missing:
            result.append(replacement)
    return result


def validate_patch(before, after, report):
    """检查修订边界。局部修改获准后仍必须重新 review，不能直接交付。"""
    def index(cases):
        if not isinstance(cases, list):
            raise ValueError("补丁格式错误。")
        out = {}
        for c in cases:
            if not isinstance(c, dict) or not _nonempty(c.get("id")) or c["id"] in out:
                raise ValueError("补丁含重复或缺失的用例编号。")
            out[c["id"]] = c
        return out

    old, new = index(before), index(after)
    allowed = {d["case_id"] for d in report["issues"]}
    missing = {d["case_id"] for d in report["issues"] if d["code"] == "MISSING"}
    if list(old) != [cid for cid in new if cid in old]:
        raise ValueError("不得删除、改号或重排原有用例。")
    if not (new.keys() - old.keys()) <= missing:
        raise ValueError("不得新增未授权的用例。")
    changed = [cid for cid in new if new[cid] != old.get(cid)]
    for cid in changed:
        if cid not in allowed:
            raise ValueError(f"补丁越权修改了未授权的用例 {cid}。")
        if new[cid].get("oid") != "O" + cid[1:]:
            raise ValueError(f"{cid} 补丁引用了无关的必测项。")
    return changed
