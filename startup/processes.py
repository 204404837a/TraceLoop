"""Manage only direct children launched by this assistant or proven on recovery."""
from __future__ import annotations

import hashlib
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from threading import Thread

import psutil

from startup import HOST, build


class IdentityError(RuntimeError):
    """No permission to operate on the PID in a previous receipt."""


def fingerprint(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def jar_hash(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def _copy_id(root: Path) -> str:
    """Check path and directory identity, never delete a path from saved JSON."""
    if (not root.name.startswith("TraceLoop-startup-") or build._linked(root)
            or root.resolve().parent != Path(tempfile.gettempdir()).resolve()):
        raise IdentityError("临时副本位置不符，未清理该目录。")
    info = root.stat()
    return fingerprint(f"{root.resolve()}|{info.st_dev}|{info.st_ino}")


def diagnosis(output: bytes) -> str | None:
    """Map known JVM failure signatures to safe messages, without quoting logs."""
    if b"communications link failure" in output or b"cannotgetjdbcconnectionexception" in output:
        return "日志提示数据库连接失败。请核对获准的本地配置和凭据，助手未切换数据源。"
    if b"failed to configure a datasource" in output:
        return "日志提示数据源配置不完整，请在本地核对配置来源。"
    if b"unsupportedclassversionerror" in output:
        return "日志提示字节码和运行 JDK 不兼容，请核对编译器与依赖的 JDK 要求。"
    if b"portinuseexception" in output or b"address already in use" in output:
        return "日志提示监听地址已被占用，请核对主端口和项目自定义的其他端口。"
    return None


@dataclass
class Instance:
    process: psutil.Process
    created: float
    port: int
    marker: str = field(repr=False)
    child: subprocess.Popen | None = None
    work: Path | None = None
    copy_id: str | None = None
    diagnostic: str | None = None
    reader: Thread | None = None

    def read_output(self) -> None:
        if self.child is None or self.child.stdout is None:
            return
        # Drain the JVM pipe continuously. Keep only a short tail for split signatures.
        with self.child.stdout as stream:
            tail = b""
            try:
                while chunk := stream.read(8192):
                    text = tail + chunk.lower()
                    self.diagnostic = diagnosis(text) or self.diagnostic
                    tail = text[-128:]
            except OSError:
                self.diagnostic = "无法读取启动日志，请检查项目本地运行记录。"

    def exit_reason(self) -> str:
        if self.reader:
            self.reader.join(timeout=.3)
        return self.diagnostic or "目标进程已退出，无法交付服务。"

    @property
    def pid(self) -> int:
        return self.process.pid

    def alive(self) -> bool:
        if self.child is not None and self.child.poll() is not None:
            return False
        try:
            return (self.process.is_running() and self.process.create_time() == self.created
                    and self.process.status() != psutil.STATUS_ZOMBIE)
        except psutil.NoSuchProcess:
            return False

    def receipt(self) -> dict:
        return {"pid": self.pid, "created": self.created, "port": self.port,
                "proof": fingerprint(self.marker), "copy_id": self.copy_id}

    def clean_recovered_copy(self) -> None:
        if self.child is not None or self.work is None:
            return
        if self.alive() or _copy_id(self.work) != self.copy_id:
            raise IdentityError("临时目录归属发生变化，已保留现场。")
        shutil.rmtree(self.work)

    def stop(self) -> None:
        if not self.alive():
            if self.reader:
                self.reader.join(timeout=1)
            return
        try:
            self.process.terminate()
            try:
                self.process.wait(timeout=4)
            except psutil.TimeoutExpired:
                if self.alive():
                    self.process.kill()
                    self.process.wait(timeout=3)
        except psutil.NoSuchProcess:
            if self.alive():
                raise
        if self.child is not None:
            self.child.wait(timeout=2)
        if self.reader:
            self.reader.join(timeout=1)


def launch(port: int, jar: Path | None = None, jdk: Path | None = None) -> Instance:
    work = None
    copy_id = None
    if jar is None:
        command = [sys.executable, "-B", "-E", "-s", "-m", "startup.demo_server", str(port)]
        cwd = Path(__file__).resolve().parents[1]
        env = {key: os.environ[key] for key in ("SYSTEMROOT", "WINDIR", "PATH", "TEMP", "TMP")
               if key in os.environ}
    else:
        if jdk is None:
            raise build.BuildIssue("缺少本次构建所使用的 JDK。")
        command = [str(jdk / "bin" / ("java" + build._EXE)), "-jar", str(jar),
                   f"--server.address={HOST}", f"--server.port={port}"]
        cwd = jar.parent.parent
        work = cwd.parent
        copy_id = _copy_id(work)
        env = build._environment(jdk)
    marker = secrets.token_hex(24)
    env["TRACELOOP_INSTANCE"] = marker
    child = subprocess.Popen(command, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE if jar else subprocess.DEVNULL, stderr=subprocess.STDOUT,
                             creationflags=build._HIDDEN)
    try:
        proc = psutil.Process(child.pid)
        instance = Instance(proc, proc.create_time(), port, marker, child, work, copy_id)
        if child.stdout:
            instance.reader = Thread(target=instance.read_output, name="TraceLoop-JVM", daemon=True)
            instance.reader.start()
        return instance
    except (psutil.Error, RuntimeError):
        if child.poll() is None:
            child.terminate()
        child.wait(timeout=4)
        if child.stdout:
            child.stdout.close()
        raise IdentityError("新进程过早退出或无法读取创建时间。") from None


def recover(receipt: dict, artifact: str | None = None) -> Instance | None:
    """A PID on disk is only a hint. Never signal an unproven process."""
    try:
        pid, port = receipt["pid"], receipt["port"]
        if type(pid) is not int or pid <= 0 or type(port) is not int or not 1024 <= port <= 65535:
            raise IdentityError("启动记录中的进程或端口无效。")
        proc = psutil.Process(pid)
        if proc.create_time() != receipt["created"]:
            raise IdentityError("进程编号已被复用，未操作现有进程。")
        command = proc.cmdline()
        work = None
        if artifact:
            if len(command) != 5 or command[1] != "-jar" or command[3:] != [
                    f"--server.address={HOST}", f"--server.port={port}"]:
                raise IdentityError("启动参数已变化，无法接管该进程。")
            jar = Path(command[2])
            work = jar.parent.parent.parent
            if (not jar.is_absolute() or jar.parent.parts[-2:] != ("project", "target")
                    or any(build._linked(item) for item in (jar, jar.parent, jar.parent.parent))
                    or _copy_id(work) != receipt["copy_id"] or jar_hash(jar) != artifact):
                raise IdentityError("未能核对本次构建产物，未操作现有进程。")
        elif command[1:] != ["-B", "-E", "-s", "-m", "startup.demo_server", str(port)]:
            raise IdentityError("无法核对演示进程的启动参数。")
        marker = proc.environ().get("TRACELOOP_INSTANCE", "")
        if not marker or not secrets.compare_digest(fingerprint(marker), receipt["proof"]):
            raise IdentityError("无法核对实例标识，未操作现有进程。")
        return Instance(proc, receipt["created"], port, marker, work=work, copy_id=receipt.get("copy_id"))
    except psutil.NoSuchProcess:
        return None
    except (KeyError, TypeError, ValueError, OverflowError, psutil.Error, OSError):
        raise IdentityError("启动凭据不完整或不可读，未操作现有进程。") from None
