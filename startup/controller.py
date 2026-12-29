"""Single-user supervisor. The browser submits intent, never commands or PIDs."""
from __future__ import annotations

import logging
import secrets
import subprocess
import tempfile
import time
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Event, RLock, Thread
from uuid import uuid4

import psutil

from startup import HOST, build, checks, processes, verify
from startup.journal import Journal
from store import Conflict


ACTIVE = {"RUNNING", "VERIFIED", "PARTIAL"}
BEIJING = timezone(timedelta(hours=8), "Asia/Shanghai")
MAX_STARTS = 3
MAX_SECONDS = 600
LOG = logging.getLogger(__name__)


class Denied(Exception):
    """The local page did not authorize this action."""


class Supervisor:
    def __init__(self, path: Path, project: Path | None):
        self.project = project
        self.module = build.inspect_project(project)["module"] if project else None
        self.project_id = processes.fingerprint(str(project.resolve())) if project else None
        self.journal = Journal(path)
        self.lock = RLock()
        self.cancel = Event()
        self.token = secrets.token_urlsafe(32)
        self.thread: Thread | None = None
        self.run: dict = {}
        self.instance: processes.Instance | None = None
        self.fixture: processes.Instance | None = None
        self.artifact: str | None = None
        self.probe: checks.Probe | None = None
        self.block: str | None = None
        self.closed = False
        try:
            saved = self.journal.open()
            if saved:
                self._restore(saved)
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            self.run = {}
            self.block = "启动记录被其他工作台占用、不可读或已损坏，请核对本地工作台和数据目录。"

    def snapshot(self) -> dict:
        with self.lock:
            if self.block and not self.run:
                raise Conflict(self.block)
            return dict(token=self.token, project=self.module, model=False, run=deepcopy(self.run) or None)

    def _save(self):
        instance, fixture = self.instance, self.fixture
        self.journal.save(dict(run=self.run, project_id=self.project_id, artifact=self.artifact,
                               probe=processes.fingerprint(repr(self.probe)),
                               instance=instance.receipt() if instance else None,
                               fixture=fixture.receipt() if fixture else None,
                               stopping=self.cancel.is_set()))

    def _event(self, text: str, **changes):
        with self.lock:
            self.run.update(changes)
            self.run["events"].append(dict(time=datetime.now(BEIJING).strftime("%Y-%m-%d %H:%M:%S"),
                                           text=text))
            try:
                self._save()
            except OSError as exc:
                LOG.warning("Cannot persist startup state (%s)", type(exc).__name__)
                self.block = "无法保存启动记录，已停止派发任务。请检查本地数据目录权限和剩余空间。"
                self.cancel.set()
                self.run.update(state="BLOCKED", stage="需要处理", message=self.block, url=None)

    def _stage(self, stage: str, message: str, **changes):
        self._event(message, stage=stage, message=message, **changes)

    def _record(self, index: int, status: str, detail: str, samples: int):
        with self.lock:
            if self.cancel.is_set():
                raise verify.VerificationError("本次验收已取消。")
            self.run["checks"][index - 1].update(status=status, detail=detail)
            stage = ("核对目标进程", "核对端口归属", "验证只读接口", "观察持续可用性")[index - 1]
            self._stage(stage, detail, samples=samples)

    def _restore(self, saved: dict):
        run = saved["run"]
        if (run.get("kind") not in ("demo", "project") or not isinstance(run.get("events"), list)
                or not isinstance(run.get("id"), str) or not isinstance(run.get("checks"), list)
                or run.get("state") not in ACTIVE | {"BLOCKED", "CANCELLED", "STOPPED", "FAILED", "EXITED"}
                or any(not isinstance(row, dict) for row in run["events"] + run["checks"])):
            raise ValueError("invalid startup snapshot")
        if run["kind"] == "project" and (not self.project or saved.get("project_id") != self.project_id):
            if run["state"] in ACTIVE:
                self.block = "上次项目可能仍在运行，请使用相同的 --startup-project 重新打开工作台。"
            return
        self.run = run
        run["url"] = None
        if run["state"] not in ACTIVE:
            return
        self.artifact = saved.get("artifact")
        try:
            if saved.get("instance"):
                self.instance = processes.recover(saved["instance"], self.artifact)
            if saved.get("fixture"):
                self.fixture = processes.recover(saved["fixture"])
        except processes.IdentityError as exc:
            self.block = str(exc)
            run.update(state="BLOCKED", stage="等待人工核对", message=self.block)
            return
        if run["kind"] == "demo":
            self.probe = checks.DEMO
        elif self.project and self.module:
            self.probe = checks.project_probe(self.project, self.module)
        if processes.fingerprint(repr(self.probe)) != saved.get("probe"):
            self.probe = None
        if saved.get("stopping"):
            self.cancel.set()
        run.update(state="RUNNING", checks=verify.pending(), samples=0,
                   pid=self.instance.pid if self.instance else None,
                   port=self.instance.port if self.instance else None)
        self._stage("恢复启动记录", "重新核对之前的实例，清空旧验收结论，不重复启动。")
        self._dispatch(recovering=True)

    def _authorize(self, token: str):
        if not token.isascii() or not secrets.compare_digest(self.token, token):
            raise Denied("本机控制令牌无效或已过期，请刷新后重试。")
        if self.closed or self.block:
            raise Conflict(self.block or "工作台正在关闭。")

    def start(self, token: str, kind: str, port: int, allow_alt: bool, trust: bool) -> dict:
        with self.lock:
            self._authorize(token)
            if self.thread and self.thread.is_alive():
                raise Conflict("已有启动任务或运行中的服务，请先停止。")
            if kind == "project" and (not self.project or not trust):
                raise Denied("请先在启动工作台时指定项目，并确认信任此项目。")
            self.cancel.clear()
            self.artifact = self.probe = None
            self.run = dict(id="TL-" + uuid4().hex, kind=kind, state="RUNNING",
                            pid=None, port=None, samples=0, url=None, events=[], checks=verify.pending())
            strategy = "允许临时换端口" if allow_alt else "仅使用指定端口"
            self._stage("准备启动", f"首选端口 {port}，{strategy}。")
            if self.block:
                raise Conflict(self.block)
            self.token = secrets.token_urlsafe(32)
            self._dispatch(port=port, allow_alt=allow_alt)
            return self.snapshot()

    def _dispatch(self, **options):
        self.thread = Thread(target=self._work, kwargs=options, name="TraceLoop-startup", daemon=True)
        self.thread.start()

    def stop(self, token: str) -> dict:
        with self.lock:
            self._authorize(token)
            if not self.run or self.run["state"] not in ACTIVE or self.cancel.is_set():
                raise Conflict("当前没有可停止的任务。")
            self.cancel.set()
            self._stage("正在停止", "正在核对并清理本次创建的进程。", url=None)
            return self.snapshot()

    def close(self):
        with self.lock:
            self.closed = True
            self.cancel.set()
        if self.thread:
            self.thread.join()
        self.journal.close()

    def _demo_conflict(self, port: int):
        if self.cancel.is_set():
            raise build.BuildIssue("已取消启动。")
        if not checks.available(port):
            self._event(f"端口 {port} 已占用或不可用，保留原服务，不向它发送请求。")
            return
        self.fixture = processes.launch(port)
        self._event(f"已创建模拟旧服务 PID {self.fixture.pid}，与目标实例分开核对。")
        for _ in range(100):
            if self.cancel.wait(.05) or not self.fixture.alive():
                break
            if checks.listener(port, self.fixture.pid) == "owned":
                ok, _ = checks.response(port, checks.DEMO, self.fixture.marker)
                if ok:
                    self._event(f"旧服务在 {port} 返回同名 HTTP 200，因进程不符不计入本次验收。")
                    return
        raise build.BuildIssue("模拟旧服务未能就绪，请检查端口及系统进程访问权限。")

    def _build(self, work: Path):
        if not self.project or not self.module:
            raise build.BuildIssue("未指定受信项目。")
        self._stage("检查构建环境", "核对受信项目、Java 目标版本和已安装的编译器。")
        project = build.inspect_project(self.project)
        if (project["module"] != self.module
                or processes.fingerprint(str(self.project.resolve())) != self.project_id):
            raise build.BuildIssue("项目目标已变更，请重新指定受信目录。")
        if project["compiler_override"]:
            raise build.BuildIssue("项目显式指定编译器或工具链，请核对绑定，未切换系统环境。")
        jdk = build.choose_jdk(project["java"], [])
        major = build.jdk_major(jdk)
        target = project["java"] or "未声明"
        self._stage("离线构建", f"{self.module} 的 Java 目标为 {target}，本次子进程使用 JDK {major}。")
        jar = build.build_project(self.project, work, jdk, self._event, self.cancel)
        if build.inspect_project(work / "project") != project:
            raise build.BuildIssue("构建前后项目声明发生变化，未启动。")
        self.artifact = processes.jar_hash(jar)
        self.probe = checks.project_probe(work / "project", self.module)
        self._event(f"本次构建产物 SHA-256 为 {self.artifact}。")
        return jar, jdk

    def _start_and_check(self, port: int, allow_alt: bool, work: Path | None, deadline: float) -> bool:
        jar = jdk = None
        if self.run["kind"] == "demo":
            self.probe = checks.DEMO
            self._demo_conflict(port)
        elif work:
            jar, jdk = self._build(work)
        else:
            raise build.BuildIssue("无法分配独立的临时构建目录。")
        for attempt in range(1, MAX_STARTS + 1):
            if self.cancel.is_set() or time.monotonic() >= deadline:
                raise build.BuildIssue("启动已取消或用完主动执行时间。")
            if not checks.available(port):
                if not allow_alt:
                    self._record(2, "FAIL", f"端口 {port} 不可用，未获准换端口。", 0)
                    raise build.BuildIssue("指定端口不可用，请释放该端口或允许临时换端口。")
                candidate = checks.alternate(port)
                self._event(f"端口 {port} 不可用，本次改用候选端口 {candidate}，未更改项目配置。")
                port = candidate
            self._stage("启动新实例", f"第 {attempt} 次启动，等待目标进程监听本机端口 {port}。",
                        checks=verify.pending(), samples=0, pid=None, port=None)
            if jar and processes.jar_hash(jar) != self.artifact:
                raise build.BuildIssue("可执行产物已变化，停止启动。")
            if self.cancel.is_set():
                raise build.BuildIssue("已取消启动。")
            self.instance = processes.launch(port, jar, jdk)
            self._event(f"已记录 PID {self.instance.pid} 和创建时间，开始独立验收。",
                        pid=self.instance.pid, port=port)
            try:
                return verify.verify(self.instance, self.probe, self.cancel, deadline, self._record)
            except verify.PortTaken:
                if not allow_alt or attempt == MAX_STARTS:
                    raise build.BuildIssue("候选端口被抢占，已停止自动尝试。") from None
                self.instance.stop()
                self.instance = None
                port = checks.alternate(port)
        raise build.BuildIssue("已用完本次启动次数。")

    def _serve(self, verified: bool):
        if not self.instance or not self.instance.alive():
            raise verify.VerificationError("交付之前目标进程已退出。")
        with self.lock:
            if self.cancel.is_set():
                return
            if verified and self.probe and all(c["status"] == "PASS" for c in self.run["checks"]):
                url = f"http://{HOST}:{self.instance.port}{self.probe.path}"
                self._stage("本次服务已就绪", "三次采样均通过。可打开已验证的只读接口。",
                            state="VERIFIED", url=url)
            else:
                self._stage("已监听，尚未验证就绪", "只有进程和端口证据，未确认接口可用。",
                            state="PARTIAL", url=None)
        while not self.cancel.wait(1):
            if not self.instance.alive():
                return
            if checks.listener(self.instance.port, self.instance.pid) != "owned":
                raise verify.VerificationError("监听归属已变化，已撤下服务地址。")

    def _work(self, port=None, allow_alt=False, recovering=False):
        work = None
        state, message = "FAILED", "启动流程未能完成。"
        try:
            deadline = time.monotonic() + MAX_SECONDS
            if recovering:
                if not self.instance:
                    raise build.BuildIssue("前次运行已中断，未找到可复验的实例。请核对后重新启动。")
                verified = verify.verify(self.instance, self.probe, self.cancel, deadline, self._record)
            else:
                if self.run["kind"] == "project":
                    work = tempfile.TemporaryDirectory(prefix="TraceLoop-startup-")
                verified = self._start_and_check(port, allow_alt, Path(work.name) if work else None, deadline)
            self._serve(verified)
            state, message = "EXITED", "本次服务已退出，原验收记录仅代表当时结果。"
        except build.BuildIssue as exc:
            state, message = "BLOCKED", str(exc)
        except (verify.VerificationError, processes.IdentityError) as exc:
            message = str(exc)
        except (OSError, psutil.Error, subprocess.SubprocessError) as exc:
            LOG.warning("Startup tool failed (%s)", type(exc).__name__)
            message = "本机工具调用失败，请核对进程、临时目录权限和本地运行环境。"
        finally:
            self._finish(state, message, work)

    def _finish(self, state, message, work):
        failure = None
        for attr in ("instance", "fixture"):
            instance = getattr(self, attr)
            if instance:
                try:
                    instance.stop()
                    instance.clean_recovered_copy()
                    setattr(self, attr, None)
                except processes.IdentityError as exc:
                    failure = str(exc)
                except (psutil.Error, OSError, subprocess.SubprocessError):
                    failure = "无法确认本次进程已退出，请人工核对，未操作其他服务。"
        if work:
            try:
                work.cleanup()
            except OSError:
                failure = "未能清理临时构建副本，请检查临时目录访问权限。"
        with self.lock:
            if self.cancel.is_set():
                if self.run["state"] in ("VERIFIED", "PARTIAL"):
                    state, message = "STOPPED", "本次服务已停止，保留停止前的验收记录。"
                else:
                    state, message = "CANCELLED", "本次启动已取消。"
            if failure or self.block:
                self.block = failure or self.block
                state, message = "BLOCKED", self.block
            for item in self.run["checks"]:
                if item["status"] == "PENDING":
                    detail = "本次任务已结束，未取得该项的通过证据。"
                    if item["id"] == "K4" and self.run["samples"]:
                        detail = f"只完成 {self.run['samples']}/3 次采样，未通过持续可用性检查。"
                    item.update(status="UNKNOWN", detail=detail)
            self.token = secrets.token_urlsafe(32)
            stage = {"EXITED": "服务已退出", "BLOCKED": "需要处理", "CANCELLED": "已取消",
                     "STOPPED": "服务已停止", "FAILED": "验收未通过"}[state]
            self._stage(stage, message, state=state, url=None)
