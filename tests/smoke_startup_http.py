"""Start the bundled Maven sample, interrupt only our launcher, then re-verify the same JVM."""
import http.client
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory

import psutil


ROOT = Path(__file__).resolve().parents[1]
HOST = "127.0.0.1"
API = "/api/startup"


def request(port, path=API, body=None, token=None):
    conn = http.client.HTTPConnection(HOST, port, timeout=5)
    try:
        if body is None:
            conn.request("GET", path)
        else:
            conn.request("POST", path, json.dumps(body), {"Content-Type": "application/json",
                         "Origin": f"http://{HOST}:{port}", "X-TraceLoop-Token": token})
        response = conn.getresponse()
        assert response.status == (200 if body is None else 202), (path, response.status)
        return json.loads(response.read())
    finally:
        conn.close()


def launch(root, temp):
    with socket.socket() as s:
        s.bind((HOST, 0))
        port = s.getsockname()[1]
    env = dict(os.environ, TMP=temp, TEMP=temp, TMPDIR=temp)
    process = subprocess.Popen([sys.executable, "-B", "-X", "utf8", "start.py", "--no-browser",
                                "--port", str(port), "--startup-project", "examples/orders-api"],
                               cwd=root, env=env, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        for _ in range(100):
            assert process.poll() is None, "workbench exited early"
            try:
                return process, port, request(port)
            except OSError:
                time.sleep(.1)
        raise TimeoutError("local workbench unavailable")
    except BaseException:
        process.terminate()
        process.wait(timeout=5)
        raise


def until(port, ready, seconds):
    stop = time.monotonic() + seconds
    while time.monotonic() < stop:
        state = request(port)
        run = state["run"]
        if ready(run):
            return state
        if run["state"] in {"BLOCKED", "FAILED", "EXITED", "CANCELLED"}:
            raise RuntimeError(run["message"])
        if run["state"] == "PARTIAL" and run["stage"] != "正在停止":
            raise RuntimeError(run["message"])
        time.sleep(.15)
    raise TimeoutError(run["stage"])


def smoke(tmp):
    root = Path(tmp) / "workbench"
    root.mkdir()
    for name in ("static", "startup", "examples/orders-api"):
        shutil.copytree(ROOT / name, root / name, ignore=shutil.ignore_patterns("__pycache__", "target"))
    for source in ROOT.glob("*.py"):
        shutil.copyfile(source, root / source.name)
    process, port, initial = launch(root, tmp)
    jvm = None
    try:
        assert initial["project"] == "orders-api" and initial["run"] is None
        # The workbench itself occupies the requested port and must remain untouched.
        cfg = dict(kind="project", port=port, allow_alt=True, trust=True)
        accepted = request(port, API + "/start", cfg, initial["token"])
        assert accepted["run"]["state"] == "RUNNING"
        first = until(port, lambda run: run["samples"] == 1, 420)["run"]
        assert first["state"] == "RUNNING" and first["url"] is None and first["port"] != port
        jvm = psutil.Process(first["pid"])
        assert jvm.ppid() == process.pid
        assert request(first["port"], "/api/info") == {"service": "orders-api"}
        print("First response, no premature delivery. Interrupting workbench only.", flush=True)
        process.terminate()
        process.wait(timeout=6)
        assert jvm.is_running()
        process, port, restored = launch(root, tmp)
        assert restored["token"] != accepted["token"]
        assert restored["run"]["state"] == "RUNNING" and restored["run"]["url"] is None
        verified = until(port, lambda run: run["state"] == "VERIFIED", 40)
        run = verified["run"]
        assert run["id"] == first["id"] and run["pid"] == jvm.pid and jvm.is_running()
        assert run["samples"] == 3 and run["port"] == first["port"]
        assert [c["status"] for c in run["checks"]] == ["PASS"] * 4
        assert sum("已记录 PID" in event["text"] for event in run["events"]) == 1
        assert request(run["port"], "/api/info") == {"service": "orders-api"}
        assert run["url"] == f"http://{HOST}:{run['port']}/api/info"
        print("Recovered same JVM and rechecked K1-K4.", run["checks"][3]["detail"], flush=True)
        request(port, API + "/stop", {}, verified["token"])
        stopped = until(port, lambda run: run["state"] == "STOPPED", 12)
        assert not jvm.is_running() and stopped["run"]["url"] is None
        assert not (root / "examples/orders-api/target").exists()
        assert not list(Path(tmp).glob("TraceLoop-startup-*")), "temporary project still present"
        # A live HTTP service without a documented readiness contract is only partially verified.
        (root / "examples/orders-api/README.md").write_text("No readiness path declared.", encoding="utf-8")
        cfg["port"] = port
        request(port, API + "/start", cfg, stopped["token"])
        partial = until(port, lambda run: run["state"] == "PARTIAL", 420)
        run = partial["run"]
        jvm = psutil.Process(run["pid"])
        assert jvm.ppid() == process.pid and run["url"] is None and run["samples"] == 0
        assert [c["status"] for c in run["checks"]] == ["PASS", "PASS", "UNKNOWN", "UNKNOWN"]
        assert request(run["port"], "/api/info") == {"service": "orders-api"}
        request(port, API + "/stop", {}, partial["token"])
        until(port, lambda run: run["state"] == "STOPPED", 12)
        assert not jvm.is_running() and not list(Path(tmp).glob("TraceLoop-startup-*"))
        print("No documented probe: PARTIAL despite real HTTP 200.")
        print("Startup HTTP smoke OK")
    finally:
        if process.poll() is None:
            # This temporary workbench has no other clients, projects or jobs.
            for child in psutil.Process(process.pid).children(recursive=True):
                if child.is_running():
                    child.terminate()
            process.terminate()
            process.wait(timeout=5)
        if jvm is not None and jvm.is_running():
            jvm.terminate()
            jvm.wait(timeout=5)


if __name__ == "__main__":
    with TemporaryDirectory(prefix="TraceLoop-smoke-") as work:
        smoke(work)
