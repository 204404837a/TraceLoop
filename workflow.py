"""Offline controller. A writer cannot approve its own output."""
from copy import deepcopy
from io import BytesIO
import logging
import sqlite3
import threading
import time
from openpyxl import load_workbook

import engine
from exporter import render_xlsx
from store import Ledger, digest

logger = logging.getLogger("traceloop")
MAX_ACTIVE_MS = 900_000
SHEETS = {"交付总览", "测试用例", "来源矩阵", "审查日志", "问题明细", "变更对照", "未决清单", "运行轨迹"}


def passed(report):
    return (not report["issues"] and
            report["structural"] == report["effective"] == report["total"] > 0 and
            report["p0_effective"] == report["p0_total"])


def verify_book(content, run):
    """Read back the generated file before committing final status."""
    workbook = load_workbook(BytesIO(content), read_only=True, data_only=False)
    try:
        if set(workbook.sheetnames) != SHEETS:
            raise ValueError("工作簿缺少必要工作表。")
        rows = list(workbook["测试用例"].iter_rows(min_row=4, values_only=True))
        if [(r[0], r[1]) for r in rows] != [(c["id"], c["oid"]) for c in run["cases"]]:
            raise ValueError("导出条目与通过版本不一致。")
        reviews = list(workbook["审查日志"].iter_rows(min_row=4, values_only=True))
        if len(reviews) != run["round"] or reviews[-1][-1] != digest(run["cases"]):
            raise ValueError("导出摘要与通过版本不一致。")
    finally:
        workbook.close()


def finish(run, state="INCOMPLETE"):
    run.update(status=state, stage="END")


def _review(run):
    report = engine.review(run["spec"], run["cases"])
    history = run["history"]
    record = dict(round=run["round"], cases=run["cases"], report=report,
                  changed=run["changed"], content_hash=digest(run["cases"]),
                  scope_hash=run["scope_hash"])
    run["report"] = report
    if history and record["content_hash"] == history[-1]["content_hash"] and report == history[-1]["report"]:
        run["stalled"] += 1
    else:
        run["stalled"] = 0
    summary = (f"第 {run['round']} 轮 · 结构 {report['structural']}/{report['total']}，"
               f"有效 {report['effective']}/{report['total']}，"
               f"P0 {report['p0_effective']}/{report['p0_total']}。")
    if passed(report):
        run["stage"] = "EXPORT"
        return summary + "全量复验通过，准备核对工作簿。", record
    why = report["issues"][0]["reason"] if report["issues"] else "必测项未全部通过。"
    if not run["auto_repair"]:
        stop = "自动返工已关闭。"
    elif run["stalled"] >= 2:
        stop = "连续两次修订无进展，需人工复核。"
    elif run["round"] >= run["max_rounds"]:
        stop = "已用完审查轮次，保留草稿。"
    else:
        run["stage"] = "REPAIR"
        return summary + why + " 将只修订未通过项。", record
    finish(run)
    return summary + stop + " " + why, record


def advance(run):
    """Compute one node without a write lock. A node never commits its own work."""
    if digest(run["spec"]) != run["scope_hash"]:
        raise ValueError("冻结的范围摘要不一致。")
    run["status"] = "RUNNING"
    stage = run["stage"]
    record = book = None
    if stage == "GENERATE":
        if run["scenario"] == "CUSTOM":
            verb = "已载入"
        else:
            run["cases"] = engine.generate(run["spec"], run["scenario"])
            verb = "模拟执行者已生成"
        run.update(round=1, stage="REVIEW")
        message = f"{verb} {len(run['cases'])} 条用例。初稿已保存，开始独立验收。"
    elif stage == "REVIEW":
        message, record = _review(run)
    elif stage == "REPAIR":
        previous = run["history"][-1]
        if (previous["cases"] != run["cases"] or previous["report"] != run["report"] or
                previous["scope_hash"] != run["scope_hash"]):
            raise ValueError("补丁引用的评审版本已失效。")
        revised = engine.repair(deepcopy(run["spec"]), deepcopy(run["cases"]),
                                deepcopy(run["report"]), run["scenario"])
        changes = engine.validate_patch(run["cases"], revised, run["report"])
        run.update(cases=revised, changed=changes, round=run["round"] + 1, stage="REVIEW", report=None)
        delta = "修订了 " + "、".join(changes) if changes else "未产生内容变化"
        message = f"第 {run['round']} 版{delta}，重新检查全部 {len(revised)} 条。"
    elif stage == "EXPORT":
        if not passed(run["report"]) or engine.review(run["spec"], run["cases"]) != run["report"]:
            raise ValueError("正式版复核失败。")
        book = render_xlsx(run)
        verify_book(book, run)
        finish(run, "SUCCEEDED")
        message = f"第 {run['round']} 版通过设计验收，8 张工作表均已生成，已核对版本和条目。"
    else:
        raise ValueError("检查点节点无效。")
    return message, record, book


class Worker:
    """On startup the local scheduler also picks up unfinished RUNNING checkpoints."""
    def __init__(self, ledger: Ledger, delay=0.8):
        self.ledger = ledger
        self.delay = delay
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._loop, name="TraceLoop-worker", daemon=True)

    def _loop(self):
        while not self.stop.is_set():
            try:
                run_id = self.ledger.next_id()
                if run_id:
                    self.step(run_id)
                else:
                    self.stop.wait(0.15)
            except sqlite3.Error:
                logger.exception("SQLite 暂时不可用，稍后重新读取检查点。")
                self.stop.wait(1)

    def step(self, run_id):
        original = self.ledger.get(run_id)
        if original["status"] not in {"QUEUED", "RUNNING"}:
            return False
        run = deepcopy(original)
        start = time.monotonic()
        delay = self.delay
        book = record = None
        try:
            if run["active_ms"] >= MAX_ACTIVE_MS:
                finish(run)
                message = "已用完 15 分钟主动执行时间。"
            else:
                message, record, book = advance(run)
                run["retries"] = 0
        except TimeoutError:
            # Never automatically replay an operation of unknown outcome.
            run = original
            run["status"] = "PAUSED"
            message = "本次执行超时，结果未知。已暂停，请核对后决定是否恢复。"
        except OSError:
            run = original
            if run["retries"] < 2:
                run["retries"] += 1
                delay = self.delay * 2 ** run["retries"]
                message = f"本地读写异常，待第 {run['retries']} 次技术重试，不占用审查轮次。"
            else:
                finish(run, "FAILED")
                message = "本地读写连续失败。已保留检查点与历史记录。"
        except Exception as exc:
            run = original
            finish(run, "FAILED")
            logger.exception("运行 %s 的节点未通过检查", run_id)
            message = "节点执行失败，保留上一版。" + (str(exc)[:180] if isinstance(exc, ValueError)
                                              else "请查看本地终端日志。")
        run["active_ms"] += round((time.monotonic() - start) * 1000)
        if run["active_ms"] >= MAX_ACTIVE_MS and run["status"] != "FAILED":
            finish(run)
            book = None
            message = "已用完 15 分钟主动执行时间，未发布正式版。"
        return self.ledger.commit(run, message, delay, review=record, book=book)

