"""Offline engine regressions. Run from TraceLoop with python -m pytest."""

from copy import deepcopy

import pytest

import engine


@pytest.fixture
def spec():
    return engine.default_spec()


def test_v1_scope_and_risk(spec):
    items = spec["items"]
    assert len(items) == 10
    assert [i["id"] for i in items if i["priority"] == "P0"] == [
        "O03", "O04", "O05", "O06", "O09"
    ]
    assert [i["platform"] for i in items] == ["PC", "H5"] * 4 + ["API", "API"]
    assert [i["source"] for i in items] == [
        f"D1 §{n}" for n in range(1, 5) for _ in range(2)
    ] + ["D2 §1", "D2 §2"]
    assert len(spec["exclusions"]) == 1 and "Q01" in spec["exclusions"][0]
    h5 = items[5]
    assert "手选" in h5["steps"][1] and "释放" in h5["steps"][2]
    for term in ("界面", "提交报文", "回查"):
        assert any(term in text and "乙市乙县" in text for text in h5["checks"])


@pytest.mark.parametrize("scenario,metrics,status,expected", [
    pytest.param("A", (9, 9, 4), "missing", {("O05", "DUPLICATE"), ("O06", "MISSING")},
                 id="T01-duplicate-PC"),
    pytest.param("B", (10, 9, 4), "invalid", {("O06", "STEP_ORDER")}, id="T02-wrong-order"),
    pytest.param("C", (10, 10, 5), "pass", set(), id="T03-clean"),
])
def test_first_review(spec, scenario, metrics, status, expected):
    draft = engine.generate(spec, scenario)
    assert len(draft) == len({c["id"] for c in draft}) == 10
    report = engine.review(spec, draft)
    assert (report["total"], report["p0_total"]) == (10, 5)
    assert (report["structural"], report["effective"], report["p0_effective"]) == metrics
    assert report["rows"][5]["status"] == status
    assert {(i["oid"], i["code"]) for i in report["issues"]} == expected
    assert all(i["case_id"] == "C06" and i["reason"] and i["suggestion"]
               for i in report["issues"])


def test_repair_a_to_b_to_c_keeps_previous_revisions(spec):
    draft = engine.generate(spec, "A")
    for target in ("B", "C"):
        previous = deepcopy(draft)
        report = engine.review(spec, draft)
        revised = engine.repair(spec, draft, report, "A")
        assert previous == draft
        assert engine.validate_patch(draft, revised, report) == ["C06"]
        assert revised == engine.generate(spec, target)
        draft = revised
    assert engine.review(spec, draft)["issues"] == []


def test_stuck_does_not_create_progress(spec):
    draft = engine.generate(spec, "STUCK")
    report = engine.review(spec, draft)
    revised = engine.repair(spec, draft, report, "STUCK")
    assert report["effective"] == 9
    assert engine.validate_patch(draft, revised, report) == []
    assert engine.review(spec, revised) == report


def test_t04_missing_r3_cannot_reduce_denominator(spec):
    original = engine.generate(spec, "C")
    spec["items"] = [i for i in spec["items"] if i["rule"] != "R3"]
    with pytest.raises(ValueError):
        engine.review(spec, original)
    with pytest.raises(ValueError):
        engine.generate(spec, "C")


def test_t05_custom_missing_readback_and_invented_status_code(spec):
    draft = engine.generate(spec, "C")
    draft[5]["checks"] = [v for v in draft[5]["checks"] if "回查" not in v]
    draft[8]["checks"].append("返回 HTTP 400")
    report = engine.review(spec, draft)
    assert (report["structural"], report["effective"], report["p0_effective"]) == (10, 8, 3)
    findings = {(i["case_id"], i["code"]): i["reason"] for i in report["issues"]}
    assert "回查" in findings["C06", "CHECK_MISSING"]
    assert "HTTP 400" in findings["C09", "CHECK_EXTRA"]
    revised = engine.repair(spec, draft, report, "CUSTOM")
    assert engine.validate_patch(draft, revised, report) == ["C06", "C09"]
    assert not engine.review(spec, revised)["issues"]


def test_t06_unrelated_c03_edit_is_rejected(spec):
    draft = engine.generate(spec, "B")
    report = engine.review(spec, draft)
    revised = engine.repair(spec, draft, report, "B")
    revised[2]["checks"].pop()
    with pytest.raises(ValueError, match="C03"):
        engine.validate_patch(draft, revised, report)


@pytest.mark.parametrize("field,value", [
    ("rule", "R2"), ("source", "D1 §5"), ("id", "O05"), ("priority", "P1"),
    ("platform", "PC"), ("precondition", " "), ("requirement", "A" * 121),
    ("steps", ["a", "b", " b "]), ("checks", ["a", "b"]), ("steps", ["a", "b", "\x00"]),
])
def test_invalid_baseline_is_rejected(spec, field, value):
    spec["items"][5][field] = value
    with pytest.raises(ValueError, match="O06"):
        engine.validate_spec(spec)


def test_cannot_drop_exclusion(spec):
    spec["exclusions"].clear()
    with pytest.raises(ValueError, match="Q01"):
        engine.validate_spec(spec)


def test_editable_text_is_normalized_and_isolated(spec):
    original = engine.generate(spec, "C")
    spec["items"][5]["checks"][2] = "  详情回查为乙市乙县。  "
    approved = engine.validate_spec(spec)
    spec["items"][5]["checks"].clear()
    report = engine.review(approved, original)
    assert report["effective"] == 9
    revised = engine.repair(approved, original, report, "CUSTOM")
    assert revised[5]["checks"][2] == "详情回查为乙市乙县。"
    assert revised[4] == original[4]
    revised[5]["checks"].clear()
    assert len(approved["items"][5]["checks"]) == 3


def test_checks_allow_reordering_but_not_repetition(spec):
    draft = engine.generate(spec, "C")
    draft[1]["checks"].reverse()
    assert not engine.review(spec, draft)["issues"]
    draft[1]["checks"].append(draft[1]["checks"][0])
    report = engine.review(spec, draft)
    assert report["effective"] == 9 and report["p0_effective"] == 5
    assert report["issues"][0]["code"] == "CHECK_EXTRA"


def test_all_single_row_cross_links_repair_only_changed_row(spec):
    # A duplicate might come before the original in the submitted table.
    clean = engine.generate(spec, "C")
    for index, row in enumerate(clean):
        for target in clean:
            if row["oid"] == target["oid"]:
                continue
            draft = deepcopy(clean)
            draft[index]["oid"] = target["oid"]
            report = engine.review(spec, draft)
            assert report["structural"] == report["effective"] == 9
            revised = engine.repair(spec, draft, report, "CUSTOM")
            assert engine.validate_patch(draft, revised, report) == [row["id"]]
            assert revised == clean


def test_duplicate_case_id_blocks_even_with_full_coverage(spec):
    draft = engine.generate(spec, "C")
    draft.append(deepcopy(draft[0]))
    report = engine.review(spec, draft)
    assert report["effective"] == 10
    assert any(i["code"] == "CASE_ID" for i in report["issues"])
