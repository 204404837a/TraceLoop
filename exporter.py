"""Build an offline TraceLoop review workbook from one immutable task snapshot."""

from datetime import datetime, timezone
import hashlib
from io import BytesIO
import json
import math
import re
import unicodedata
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.writer.excel import ExcelWriter


NAVY, TEAL, AMBER = "102B46", "086F66", "994509"
LABELS = {"pass": "通过", "missing": "缺失", "invalid": "不通过"}
NODES = {"GENERATE": "生成", "REVIEW": "验收", "REPAIR": "修订",
         "EXPORT": "导出", "END": "结束"}
STATES = {"QUEUED": "排队", "RUNNING": "运行中", "PAUSED": "已暂停",
          "SUCCEEDED": "已通过", "INCOMPLETE": "未完成", "FAILED": "执行失败",
          "CANCELLED": "已取消"}


def _digest(data):
    payload = json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode()).hexdigest()


def _verified_report(run):
    """Do not apply a previous verdict to a new, unreviewed revision."""
    latest = (run.get("history") or [{}])[-1]
    scope = _digest(run["spec"])
    if run.get("scope_hash", scope) != scope or latest.get("scope_hash", scope) != scope:
        return None
    if (latest.get("round") == run["round"] and latest.get("cases") == run["cases"]
            and latest.get("report") == run.get("report")):
        return run.get("report")
    return None


def _publishable(run, report):
    if not report or report.get("issues") != []:
        return False
    items = run["spec"]["items"]
    expected = {item["id"] for item in items}
    p0 = sum(item["priority"] == "P0" for item in items)
    rows = report.get("rows", [])
    covered = {(row["oid"], cid) for row in rows for cid in row["case_ids"]}
    cases = {(case["oid"], case["id"]) for case in run["cases"]}
    return (
        (run["status"] == "SUCCEEDED"
         or (run["status"] == "RUNNING" and run["stage"] == "EXPORT"))
        and 0 < len(expected) == len(items) == len(rows)
        and report.get("total") == report.get("effective") == report.get("structural") == len(items)
        and report.get("p0_effective") == report.get("p0_total") == p0
        and {row["oid"] for row in rows} == expected
        and all(row["status"] == "pass" and row["case_ids"] for row in rows)
        and covered == cases
        and len({case["id"] for case in run["cases"]}) == len(run["cases"])
    )


def _text(value):
    # Remove characters forbidden by XML 1.0. Never silently truncate evidence.
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]", "�", str(value))
    if len(text.encode("utf-16-le")) > 65534:
        raise ValueError("单个单元格超过 Excel 字数限制，请缩短内容再导出。")
    return text


def _lines(text, width):
    count = 0
    for part in text.split("\n"):
        length = sum(2 if unicodedata.east_asian_width(c) in "FW" else 1 for c in part)
        count += max(1, math.ceil(length / max(5, width - 3)))
    return count


def _numbered(items):
    if not isinstance(items, list) or not items:
        return str(items) if items else "—"
    return "\n".join(f"{i}. {value}" for i, value in enumerate(items, 1))


def _case_rows(cases, items):
    # A downloadable draft may itself be missing fields. Do not fill them from
    # the template: that would hide the defect the reviewer needs to inspect.
    for case in cases:
        if not isinstance(case, dict):
            yield ("—", "—", "—", "—", str(case), "—", "—", "—", "—")
            continue
        oid = str(case.get("oid") or "—")
        yield (case.get("id") or "—", oid, case.get("platform") or "—",
               items.get(oid, {}).get("priority", "—"), case.get("title") or "—",
               case.get("precondition") or "—", _numbered(case.get("steps")),
               _numbered(case.get("checks")), case.get("source") or "—")


def _cell(ws, row, col, value, bg, fg, bold=False, size=10):
    cell = ws.cell(row, col)
    cell.value = _text(value)
    # Set this AFTER assigning the value. openpyxl otherwise interprets '=…'
    # as a formula, and strings such as '#REF!' as error cells.
    cell.data_type = "s"
    cell.font = Font(name="Microsoft YaHei", size=size, bold=bold, color=fg)
    cell.fill = PatternFill("solid", fgColor=bg)
    cell.alignment = Alignment(vertical="center", wrap_text=True, indent=1)
    return cell.value


def _sheet(wb, name, note, headers, widths, rows, fixed=1, filters=True):
    ws = wb.create_sheet(name)
    draft = wb.properties.category == "草稿"
    accent = AMBER if draft else TEAL
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.sheet_properties.tabColor = accent
    ws.sheet_view.showGridLines = False
    ws.sheet_view.zoomScale = 85
    ws.freeze_panes = f"{get_column_letter(fixed + 1)}4"
    ws.print_title_rows = "1:3"
    ws.page_setup.orientation = "landscape"
    ws.page_setup.paperSize = ws.PAPERSIZE_A3
    ws.page_setup.fitToWidth, ws.page_setup.fitToHeight = 1, 0
    ws.oddFooter.left.text = "TraceLoop  /  离线模拟  /  " + wb.properties.category
    ws.oddFooter.right.text = "&P / &N"

    label = "草稿 · 仅供排查" if draft else "正式版 · 设计验收通过"
    for number, title, color, size in [
        (1, f"TraceLoop     /     {name}      ·      离线模拟      /      {label}", NAVY, 14),
        (2, note, accent, 10),
    ]:
        ws.merge_cells(start_row=number, start_column=1, end_row=number, end_column=len(headers))
        _cell(ws, number, 1, title, color, "FFFFFF", True, size)
        ws.row_dimensions[number].height = 36 if number == 1 else 30
    for col, (header, width) in enumerate(zip(headers, widths, strict=True), 1):
        ws.column_dimensions[get_column_letter(col)].width = width
        _cell(ws, 3, col, header, "DCE7EF", NAVY, True)
    ws.row_dimensions[3].height = 27
    for r, record in enumerate(rows, 4):
        height = 1
        for col, (val, width) in enumerate(zip(record, widths, strict=True), 1):
            bg, fg = ("F1F6FA" if r % 2 else "FAFCFE"), "20384C"
            if val in ("通过", "已通过"):
                bg, fg = "D8F5E9", TEAL
            elif val in ("未验收", "缺失", "不通过", "未完成", "P0"):
                bg, fg = "FFF0DE", AMBER
            text = _cell(ws, r, col, val, bg, fg, col == 1 or fg in (TEAL, AMBER))
            height = max(height, _lines(text, width))
        ws.row_dimensions[r].height = min(405, 14 + 16 * height)
    if filters and ws.max_row > 3:
        ws.auto_filter.ref = f"A3:{get_column_letter(len(headers))}{ws.max_row}"


def _ratio(report, key, denominator="total"):
    return f"{report[key]} / {report[denominator]}" if report else "未验收"


def _changes(history):
    fields = {"oid": "必测项", "platform": "端", "source": "来源", "title": "标题",
              "precondition": "前置条件", "steps": "操作步骤", "checks": "预期结果"}
    for previous, current in zip(history, history[1:]):
        before, after = ({str(c["id"]): c for c in entry["cases"] if isinstance(c, dict) and c.get("id")}
                         for entry in (previous, current))
        for cid in sorted(before.keys() | after.keys()):
            for field, label in fields.items():
                x = before.get(cid, {}).get(field, "—")
                y = after.get(cid, {}).get(field, "—")
                if x != y:
                    yield (f"V{previous['round']} → V{current['round']}", cid, label,
                           _numbered(x) if isinstance(x, list) else x,
                           _numbered(y) if isinstance(y, list) else y)


def _save(wb, timestamp):
    # Avoid clock-dependent document and ZIP metadata when retrying a checkpoint.
    stamp = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    if stamp.tzinfo:
        stamp = stamp.astimezone(timezone.utc).replace(tzinfo=None)
    wb.properties.created = wb.properties.modified = stamp
    raw, result = BytesIO(), BytesIO()
    ExcelWriter(wb, ZipFile(raw, "w")).save()
    with ZipFile(raw) as source, ZipFile(result, "w") as target:
        for name in source.namelist():
            info = ZipInfo(name, stamp.timetuple()[:6])
            target.writestr(info, source.read(name), compress_type=ZIP_DEFLATED)
    return result.getvalue()


def render_xlsx(run: dict, draft: bool = False) -> bytes:
    """Return a single, formula-free workbook. Never promote a draft on export."""
    report = _verified_report(run)
    if not draft and not _publishable(run, report):
        raise ValueError("仅能导出已通过验收且版本一致的正式包。")
    spec, cases, history = run["spec"], run["cases"], run["history"]
    items = {item["id"]: item for item in spec["items"]}
    coverage = {r["oid"]: r for r in report["rows"]} if report else {}
    status = STATES.get(run["status"], run["status"]) if draft else "设计验收通过"
    wb = Workbook()
    wb.remove(wb.active)
    wb.properties.creator = "TraceLoop"
    wb.properties.category = "草稿" if draft else "正式版"
    wb.properties.title = "TraceLoop · 离线模拟 · " + wb.properties.category

    _sheet(wb, "交付总览", "本工作簿记录测试用例的设计验收。未访问真实业务系统，也未执行功能测试。",
           ["项目", "本次快照", "说明"], [23, 65, 49], [
               ("任务", run["title"], "规则、步骤与断言来自本次确认的模板。"),
               ("任务编号", run["id"], f"模拟场景 {run['scenario']}"),
               ("状态", status, run["message"] if draft else "已核对最新审查记录与导出用例。"),
               ("包版本", f"V{run['round']}  ·  {len(cases)} 条用例", f"最多 {run['max_rounds']} 轮审查，含初稿。"),
               ("结构覆盖", _ratio(report, "structural"), "有对应结构的必测项数 / 范围内必测项数"),
               ("有效覆盖", _ratio(report, "effective"), "完整通过规则校验的必测项数 / 范围内必测项数"),
               ("P0 有效覆盖", _ratio(report, "p0_effective", "p0_total"), "高优先级必测项单独统计。"),
               ("范围外", f"{len(spec['exclusions'])} 项", "详见未决清单，均未计入覆盖分母。"),
               ("创建时间", run["created_at"], "时间包含时区信息。"),
               ("范围摘要", _digest(spec), "确认模板的 SHA-256"),
               ("内容摘要", _digest(cases), "当前版本全部用例的 SHA-256"),
           ], filters=False)
    _sheet(wb, "测试用例", "按编号查阅本版内容。操作步骤按编号顺序执行，每条预期结果均需单独核实。",
           ["用例", "必测项", "端", "优先级", "标题", "前置条件", "操作步骤", "预期结果", "来源"],
           [12, 13, 10, 13, 30, 34, 49, 49, 16],
           _case_rows(cases, items), fixed=2)
    _sheet(wb, "来源矩阵", "每行代表一项已确认的要求。用例数量与有效覆盖分开统计，重复条目不能抵消缺失。",
           ["必测项", "规则", "来源", "端", "优先级", "已确认要求", "匹配用例", "验收结论", "要求的步骤", "要求的断言"],
           [13, 11, 15, 10, 13, 38, 17, 15, 43, 43],
           ((oid, item["rule"], item["source"], item["platform"], item["priority"], item["requirement"],
             "、".join(coverage.get(oid, {}).get("case_ids", [])) or "—",
             LABELS.get(coverage.get(oid, {}).get("status"), "未验收"),
             _numbered(item["steps"]), _numbered(item["checks"])) for oid, item in items.items()))
    log, issues = [], []
    for entry in history:
        review, version = entry["report"], f"V{entry['round']}"
        changed = "、".join(entry["changed"]) or "无变更"
        log.append((version, _ratio(review, "structural"), _ratio(review, "effective"),
                    _ratio(review, "p0_effective", "p0_total"), len(review["issues"]),
                    changed if log else "初稿", _digest(entry["cases"])))
        for issue in review["issues"]:
            issues.append((version, issue["oid"], issue["case_id"] or "—", issue["code"],
                           issue["reason"], issue["suggestion"]))
    _sheet(wb, "审查日志", "仅列已审查版本。每次修改后重新校验全部用例，内容摘要可与总览核对。",
           ["版本", "结构覆盖", "有效覆盖", "P0 有效覆盖", "问题数", "修改用例", "用例 SHA-256"],
           [12, 16, 16, 19, 14, 24, 49], log or [("—", "未验收", "—", "—", "—", "—", "—")])
    _sheet(wb, "问题明细", "问题按发现时的版本保留。修复是否生效，请查看后一版的全量审查结果。",
           ["版本", "必测项", "用例", "问题代码", "发现依据", "修订建议"], [12, 14, 14, 31, 53, 53],
           issues or [("—", "—", "—", "—", "已审查版本均未发现问题。" if log else "未验收", "—")])
    _sheet(wb, "变更对照", "按相邻已审查版本逐字段比较，仅展示实际发生变化的内容。",
           ["版本变化", "用例", "字段", "修订前", "修订后"], [20, 13, 17, 61, 61],
           list(_changes(history)) or [("—", "—", "—", "暂无已审查的内容变更。", "—")])
    _sheet(wb, "未决清单", "以下内容需进一步确认，不计入本次验收分母。新增要求应另行确认范围。",
           ["序号", "排除内容", "处理方式"], [14, 69, 45],
           [(i, item, "待业务确认后纳入后续版本。") for i, item in enumerate(spec["exclusions"], 1)]
           or [("—", "没有排除项。", "—")])
    _sheet(wb, "运行轨迹", "记录截至本次导出快照的操作，后续事件以应用内的任务记录为准。",
           ["时间", "轮次", "阶段", "事件"], [38, 12, 17, 78],
           ((e["time"], e["round"], NODES.get(e["stage"], e["stage"]), e["msg"]) for e in run["events"]))
    return _save(wb, run["created_at"])
