"""FastAPI application for one local user. No model SDK or external calls."""
from __future__ import annotations

import re
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

import engine
from exporter import render_xlsx
from startup import HOST
from startup.controller import Denied, Supervisor
from store import Conflict, Ledger, Missing, digest
from workflow import Worker

ROOT = Path(__file__).resolve().parent
DB = ROOT / "data" / "runs.sqlite3"
MAX_INPUT = 512 * 1024
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


class Submission(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    scenario: Literal["A", "B", "C", "STUCK", "CUSTOM"] = "A"
    auto_repair: bool = True
    max_rounds: int = Field(3, ge=1, le=6)
    spec: dict | None = None
    cases: list[dict] | None = None

    def freeze(self):
        data = self.model_dump()
        data["spec"] = engine.validate_spec(self.spec if self.spec is not None else engine.default_spec())
        if self.scenario == "CUSTOM":
            validate_candidates(self.cases)
        elif self.cases is not None:
            raise ValueError("仅导入模式接受自备候选稿。")
        return data


def validate_candidates(cases):
    if not cases or len(cases) != 10:
        raise ValueError("请依次提供 C01 到 C10 共十条候选用例。")
    keys = {"id", "oid", "platform", "source", "title", "precondition", "steps", "checks"}

    def text_ok(value):
        return (isinstance(value, str) and len(value) <= 400 and
                not re.search(r"[\x00-\x1f\ud800-\udfff\ufffe\uffff]", value))

    for number, row in enumerate(cases, 1):
        cid = f"C{number:02}"
        if set(row) != keys or row["id"] != cid:
            raise ValueError(f"{cid} 的字段或排列顺序有误，请按样例填写。")
        if not all(text_ok(row[key]) for key in keys - {"steps", "checks"}):
            raise ValueError(f"{cid} 含超长、非文本或非法字符。")
        if not re.fullmatch(r"O(0[1-9]|10)", row["oid"]):
            raise ValueError(f"{cid} 的关联编号应为 O01 至 O10。")
        for key in ("steps", "checks"):
            values = row[key]
            if not isinstance(values, list) or len(values) > 24 or not all(map(text_ok, values)):
                raise ValueError(f"{cid} 的 {key} 应为至多 24 条单行文本，每条至多 400 个字符。")


class StartRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    kind: Literal["demo", "project"]
    port: int = Field(ge=1024, le=65535)
    allow_alt: bool
    trust: bool


class StopRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


def create_app(path=DB, *, delay=0.8, start_worker=True, startup_project: Path | None = None):
    @asynccontextmanager
    async def lifespan(app):
        ledger = app.state.ledger = Ledger(path)
        supervisor = Supervisor(Path(path).with_suffix(".startup.json"), startup_project)
        app.state.supervisor = supervisor
        worker = app.state.worker = Worker(ledger, delay)
        if start_worker:
            worker.thread.start()
        try:
            yield
        finally:
            if start_worker:
                worker.stop.set()
            supervisor.close()
            if start_worker:
                worker.thread.join(timeout=5)

    app = FastAPI(title="TraceLoop", version="0.1.0", lifespan=lifespan,
                  docs_url=None, redoc_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", HOST, "testserver"])
    app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")

    @app.middleware("http")
    async def local_only(request: Request, call_next):
        origin = request.headers.get("origin")
        startup = request.scope["path"].startswith("/api/startup")
        if startup and (not request.client or request.client.host != HOST or
                        request.headers.get("sec-fetch-site") in {"same-site", "cross-site"}):
            return JSONResponse({"detail": "仅接受本机工作台访问。"}, 403)
        if startup or request.method == "POST":
            if origin and origin != f"http://{request.headers.get('host')}":
                return JSONResponse({"detail": "仅接受本机页面提交。"}, 403)
        if request.method == "POST":
            size = request.headers.get("content-length", "0")
            if ("transfer-encoding" in request.headers or not size.isdecimal()
                    or len(size) > 9 or int(size) > MAX_INPUT):
                return JSONResponse({"detail": "请输入 512 KiB 以内的 JSON。"}, 413)
            media = request.headers.get("content-type", "").split(";")[0].strip().lower()
            if startup and media != "application/json":
                return JSONResponse({"detail": "请使用 application/json 提交。"}, 422)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; "
            "object-src 'none'; base-uri 'none'; frame-ancestors 'none'; connect-src 'self'")
        return response

    @app.exception_handler(Missing)
    async def missing_handler(request, exc):
        return JSONResponse({"detail": "找不到该任务。"}, 404)

    @app.exception_handler(Conflict)
    async def conflict_handler(request, exc):
        return JSONResponse({"detail": str(exc)}, 409)

    @app.exception_handler(RequestValidationError)
    async def invalid_handler(request, exc):
        if request.url.path.startswith("/api/startup"):
            return JSONResponse({"detail": "请核对启动方式、端口（1024 至 65535）和授权选项。"}, 422)
        return JSONResponse({"detail": "输入格式有误，请核对场景、轮数（1 至 6）及 JSON 字段。"}, 422)

    @app.exception_handler(Denied)
    async def startup_denied(request, exc):
        return JSONResponse({"detail": str(exc)}, 403)

    @app.get("/")
    def dashboard():
        return FileResponse(ROOT / "static" / "index.html")

    @app.get("/startup")
    def startup_page():
        return FileResponse(ROOT / "static" / "startup.html")

    @app.get("/api/startup")
    def startup_status():
        return app.state.supervisor.snapshot()

    @app.post("/api/startup/start", status_code=202)
    def start_service(body: StartRequest, x_traceloop_token: str = Header("")):
        return app.state.supervisor.start(x_traceloop_token, **body.model_dump())

    @app.post("/api/startup/stop", status_code=202)
    def stop_service(body: StopRequest, x_traceloop_token: str = Header("")):
        return app.state.supervisor.stop(x_traceloop_token)

    @app.get("/api/health")
    def health():
        return {"app": "TraceLoop", "version": "0.1.0", "mode": "offline",
                "worker": app.state.worker.thread.is_alive()}

    template_tag = '"' + digest(engine.default_spec()) + '"'

    @app.get("/api/template")
    def template(response: Response):
        response.headers["ETag"] = template_tag
        return engine.default_spec()

    @app.get("/api/runs")
    def summaries(limit: int = Query(100, ge=1, le=100)):
        return app.state.ledger.recent(limit)

    @app.post("/api/runs", status_code=202)
    def submit(body: Submission, idempotency_key: str | None = Header(None),
               if_match: str | None = Header(None)):
        if if_match is not None and if_match != template_tag:
            raise Conflict("模板已更新，请重新加载并确认范围。")
        if idempotency_key is not None and not re.fullmatch(r"[A-Za-z0-9.:_-]{1,128}", idempotency_key):
            raise HTTPException(422, "请求键格式不正确。")
        try:
            frozen = body.freeze()
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        db = app.state.ledger
        return db.get(db.create(frozen, idempotency_key))

    @app.get("/api/runs/{run_id}")
    def detail(run_id: str, response: Response):
        run = app.state.ledger.get(run_id)
        response.headers["ETag"] = f'"{run["revision"]}"'
        return run

    @app.post("/api/runs/{run_id}/{action}")
    def control(run_id: str, action: Literal["pause", "resume", "cancel"],
                if_match: str | None = Header(None)):
        expected = if_match.strip('"') if if_match is not None else None
        return app.state.ledger.control(run_id, action, expected)

    @app.get("/api/runs/{run_id}/export")
    def export(run_id: str, draft: bool = False):
        db = app.state.ledger
        if draft:
            run = db.get(run_id)
            if not run["cases"] or run["round"] < 1:
                raise Conflict("当前尚无候选稿。")
            content = render_xlsx(run, draft=True)
            fingerprint = digest(content)
        else:
            content, fingerprint = db.artifact(run_id)
        label = "draft" if draft else "approved"
        return Response(content, media_type=XLSX, headers={
            "Content-Disposition": f'attachment; filename="{run_id}-{label}.xlsx"',
            "ETag": f'"{fingerprint}"'})

    return app


app = create_app()
