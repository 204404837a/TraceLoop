"""Small durable ledger. A committed node owns exactly one revision of a run."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def dump(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value):
    raw = value if isinstance(value, bytes) else dump(value).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


class Missing(Exception):
    """No such run."""


class Conflict(Exception):
    """The requested transition is no longer legal."""


DDL = """
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY, idem TEXT UNIQUE, request_hash TEXT NOT NULL,
    state TEXT NOT NULL, revision INTEGER NOT NULL,
    due REAL NOT NULL, snapshot TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS work_index ON runs(state, due);
CREATE TABLE IF NOT EXISTS reviews (
    run_id TEXT NOT NULL REFERENCES runs(id), round INTEGER NOT NULL, data TEXT NOT NULL,
    PRIMARY KEY(run_id, round)
);
CREATE TABLE IF NOT EXISTS events (
    run_id TEXT NOT NULL REFERENCES runs(id), revision INTEGER NOT NULL, data TEXT NOT NULL,
    PRIMARY KEY(run_id, revision)
);
CREATE TABLE IF NOT EXISTS exports (
    run_id TEXT PRIMARY KEY REFERENCES runs(id), sha256 TEXT NOT NULL, book BLOB NOT NULL
);
"""


class Ledger:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as db:
            db.execute("PRAGMA journal_mode = WAL")
            db.executescript(DDL)

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.path, timeout=5)
        try:
            db.execute("PRAGMA foreign_keys = ON")
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def _snapshot(run):
        return dump({k: v for k, v in run.items() if k not in ("events", "history")})

    @staticmethod
    def _event(db, run, message):
        event = dict(time=run["updated_at"], msg=message, round=run["round"],
                     stage=run["stage"], status=run["status"], revision=run["revision"])
        db.execute("INSERT INTO events VALUES (?,?,?)", (run["id"], run["revision"], dump(event)))

    def create(self, request, key=None):
        """Freeze accepted scope, input and deduplication key in the same transaction."""
        fingerprint = digest(request)
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if key:
                previous = db.execute("SELECT id,request_hash FROM runs WHERE idem=?", (key,)).fetchone()
                if previous:
                    if previous[1] != fingerprint:
                        raise Conflict("同一请求键已对应不同的输入，请检查参数。")
                    return previous[0]
            now = timestamp()
            spec = request["spec"]
            run = dict(id="TL-" + uuid.uuid4().hex[:12].upper(), title=spec["title"],
                       spec=spec, scope_hash=digest(spec), scenario=request["scenario"],
                       auto_repair=request["auto_repair"], max_rounds=request["max_rounds"],
                       created_at=now, updated_at=now, status="QUEUED", stage="GENERATE",
                       round=0, revision=1, cases=request.get("cases") or [], report=None,
                       changed=[], stalled=0, retries=0, active_ms=0, artifact_sha256=None,
                       message="已冻结 10 个必测项和待澄清范围，等待执行。")
            db.execute("INSERT INTO runs VALUES (?,?,?,?,?,?,?)",
                       (run["id"], key, fingerprint, run["status"], 1, time.time(), self._snapshot(run)))
            self._event(db, run, run["message"])
            return run["id"]

    def next_id(self):
        with self.connection() as db:
            row = db.execute("""SELECT id FROM runs
                WHERE state IN ('QUEUED', 'RUNNING') AND due <= ?
                ORDER BY due, rowid LIMIT 1""", (time.time(),)).fetchone()
            return row[0] if row else None

    def recent(self, limit=100):
        with self.connection() as db:
            result = []
            for (data,) in db.execute("SELECT snapshot FROM runs ORDER BY rowid DESC LIMIT ?", (limit,)):
                run = json.loads(data)
                for key in ("spec", "cases"):
                    run.pop(key)
                result.append(run)
            return result

    def get(self, run_id):
        # One reader transaction ensures events, reviews and the candidate belong together.
        with self.connection() as db:
            db.execute("BEGIN")
            row = db.execute("SELECT snapshot FROM runs WHERE id=?", (run_id,)).fetchone()
            if not row:
                raise Missing
            run = json.loads(row[0])
            run["history"] = [json.loads(v) for (v,) in db.execute(
                "SELECT data FROM reviews WHERE run_id=? ORDER BY round", (run_id,))]
            run["events"] = [json.loads(v) for (v,) in db.execute(
                "SELECT data FROM events WHERE run_id=? ORDER BY revision", (run_id,))]
            return run

    def commit(self, run, message, delay=0, *, review=None, book=None):
        """Compare-and-swap fences off late worker responses after pause or cancellation."""
        old = run["revision"]
        new = dict(run, message=message, revision=old + 1, updated_at=timestamp())
        if (book is not None) != (new["status"] == "SUCCEEDED"):
            raise ValueError("正式产物必须与成功状态同时提交。")
        if book is not None:
            new["artifact_sha256"] = digest(book)
        with self.connection() as db:
            cursor = db.execute("""UPDATE runs SET state=?, revision=?, due=?, snapshot=?
                WHERE id=? AND revision=? AND state IN ('QUEUED','RUNNING','PAUSED')""",
                (new["status"], old + 1, time.time() + delay, self._snapshot(new), new["id"], old))
            if cursor.rowcount != 1:
                return False
            if review is not None:
                db.execute("INSERT INTO reviews VALUES (?,?,?)",
                           (new["id"], review["round"], dump(review)))
            if book is not None:
                db.execute("INSERT INTO exports VALUES (?,?,?)",
                           (new["id"], new["artifact_sha256"], book))
            self._event(db, new, message)
            return True

    def control(self, run_id, command, expected=None):
        run = self.get(run_id)
        rules = {
            "pause": ({"RUNNING", "QUEUED"}, "PAUSED", "已暂停。当前检查点与已审版本均保留。"),
            "resume": ({"PAUSED"}, "QUEUED", "已恢复，从保存的节点继续。"),
            "cancel": ({"RUNNING", "QUEUED", "PAUSED"}, "CANCELLED", "已取消，不再发布正式文件。"),
        }
        allowed, state, msg = rules[command]
        if expected is not None and str(run["revision"]) != expected:
            raise Conflict("页面状态已过期，请刷新后重试。")
        if run["status"] not in allowed:
            raise Conflict("当前状态不允许此操作。")
        run["status"] = state
        if command == "cancel":
            run["stage"] = "END"
        if not self.commit(run, msg):
            raise Conflict("任务已推进，请刷新后重试。")
        return self.get(run_id)

    def artifact(self, run_id):
        with self.connection() as db:
            row = db.execute("""SELECT state, sha256, book FROM runs
                LEFT JOIN exports ON runs.id=exports.run_id WHERE runs.id=?""", (run_id,)).fetchone()
            if not row:
                raise Missing
            if row[0] != "SUCCEEDED" or row[2] is None:
                raise Conflict("尚未发布正式版。可在有候选稿时下载草稿。")
            if digest(row[2]) != row[1]:
                raise Conflict("工作簿完整性校验失败，已阻止下载。")
            return row[2], row[1]

