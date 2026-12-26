"""Review workbook contract. No files, clock, model calls or database required."""
from copy import deepcopy
from io import BytesIO

import pytest
from openpyxl import load_workbook

from engine import default_spec
from exporter import render_xlsx
from store import digest
from workflow import advance, verify_book


def snapshot(scenario="C"):
    """Drive the real local controller up to, but not through, its export node."""
    spec = default_spec()
    run = dict(id="TL-XLSX", scenario=scenario, spec=spec, scope_hash=digest(spec),
               title=spec["title"], created_at="2026-12-26T12:00:00+08:00",
               stage="GENERATE", status="QUEUED", round=0, max_rounds=3,
               auto_repair=True, changed=[], stalled=0, events=[], history=[],
               cases=[], report=None)
    for _ in range(7):
        msg, record, _ = advance(run)
        if record:
            run["history"].append(deepcopy(record))
        run["message"] = msg
        run["events"].append(dict(round=run["round"], stage=run["stage"],
                                  time=run["created_at"], msg=msg))
        if run["stage"] in ("END", "EXPORT"):
            return run
    pytest.fail("Controller did not reach a stable export point.")


def rows(book, sheet):
    return list(book[sheet].iter_rows(min_row=4, values_only=True))


@pytest.mark.parametrize("scenario,rounds,changes", [("A", 3, 5), ("B", 2, 1), ("C", 1, 0)])
def test_official_workbook_round_trip(scenario, rounds, changes):
    run = snapshot(scenario)
    assert run["stage"] == "EXPORT"
    data = render_xlsx(run)
    assert render_xlsx(run) == data
    verify_book(data, run)
    book = load_workbook(BytesIO(data))
    assert book.sheetnames == ["交付总览", "测试用例", "来源矩阵", "审查日志",
                               "问题明细", "变更对照", "未决清单", "运行轨迹"]
    assert all("正式版" in ws["A1"].value for ws in book)
    summary = {row[0]: row[1] for row in rows(book, "交付总览")}
    assert summary["有效覆盖"] == "10 / 10" and summary["P0 有效覆盖"] == "5 / 5"
    assert summary["范围摘要"] == digest(run["spec"])
    assert summary["内容摘要"] == digest(run["cases"])
    assert len(rows(book, "测试用例")) == len(rows(book, "来源矩阵")) == 10
    assert rows(book, "来源矩阵")[5][6:8] == ("C06", "通过")
    reviews = rows(book, "审查日志")
    assert len(reviews) == rounds
    assert [r[-1] for r in reviews] == [digest(h["cases"]) for h in run["history"]]
    diffs = [r for r in rows(book, "变更对照") if r[0] != "—"]
    assert len(diffs) == changes
    assert all(r[1] == "C06" and r[3] != r[4] for r in diffs)
    if scenario in ("A", "B"):
        assert any(r[3] == "STEP_ORDER" for r in rows(book, "问题明细"))
        assert any(r[2] == "操作步骤" for r in diffs)
    assert rows(book, "未决清单")[0][1] == run["spec"]["exclusions"][0]
    assert len(rows(book, "运行轨迹")) == len(run["events"])


def test_only_draft_for_unresolved_issues():
    run = snapshot("STUCK")
    assert run["status"] == "INCOMPLETE"
    with pytest.raises(ValueError):
        render_xlsx(run)
    book = load_workbook(BytesIO(render_xlsx(run, draft=True)))
    assert all("草稿" in ws["A1"].value for ws in book)
    assert rows(book, "来源矩阵")[5][7] == "不通过"
    assert rows(book, "问题明细")[-1][3] == "STEP_ORDER"
    # A worker cannot override a failed verdict by changing status alone.
    run.update(status="RUNNING", stage="EXPORT")
    with pytest.raises(ValueError):
        render_xlsx(run)


@pytest.mark.parametrize("changed", ["cases", "scope", "history", "report", "round"])
def test_reject_mismatched_snapshot(changed):
    run = snapshot()
    if changed == "cases":
        run["cases"][0]["checks"].append("未经过审查的断言")
    elif changed == "scope":
        run["spec"]["title"] = "替换后的模板"
    elif changed == "history":
        run["history"][-1]["scope_hash"] = "stale"
    elif changed == "report":
        run["report"]["effective"] -= 1
    else:
        run["round"] += 1
    with pytest.raises(ValueError):
        render_xlsx(run)
    draft = load_workbook(BytesIO(render_xlsx(run, draft=True)))
    assert rows(draft, "来源矩阵")[0][7] == "未验收"


def test_untrusted_text_and_missing_fields_in_unreviewed_draft():
    run = snapshot()
    run.update(report=None, history=[], title="=1+1", stage="REVIEW")
    run["cases"][0].update(title="@input", source="#REF!", precondition="+text")
    run["cases"][1].pop("checks")
    run["cases"][2].update(title="-formula")
    book = load_workbook(BytesIO(render_xlsx(run, draft=True)), data_only=False)
    assert rows(book, "交付总览")[0][1] == "=1+1"
    cases = rows(book, "测试用例")
    assert cases[0][4:6] == ("@input", "+text")
    assert cases[0][8] == "#REF!" and cases[2][4] == "-formula"
    assert cases[1][7] == "—"
    assert all(cell.data_type not in ("e", "f") and not cell.hyperlink
               for ws in book for row in ws for cell in row if cell.value is not None)
