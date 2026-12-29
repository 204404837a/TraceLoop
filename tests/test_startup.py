"""Real loopback servers, isolated workbench state and no external projects."""
import json
import socket
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread

import psutil
import pytest
from fastapi.testclient import TestClient

from app import create_app
from startup import HOST, checks, processes, verify
from startup.controller import Supervisor
from store import Conflict


SAMPLE = Path(__file__).resolve().parents[1] / "examples" / "orders-api"
API = "/api/startup"


def free_port():
    with socket.socket() as sock:
        sock.bind((HOST, 0))
        return sock.getsockname()[1]


def options(**overrides):
    return dict({"kind": "demo", "port": free_port(), "allow_alt": True, "trust": False}, **overrides)


@contextmanager
def workbench(path, project=None, peer=HOST):
    app = create_app(path, start_worker=False, startup_project=project)

    # TestClient otherwise inserts the literal name "testclient" in place of a TCP peer.
    async def transport(scope, receive, send):
        await app(dict(scope, client=(peer, 50000)), receive, send)

    with TestClient(transport) as client:
        yield client


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(verify, "SAMPLE_INTERVAL", .06)
    with workbench(tmp_path / "runs.db") as c:
        yield c


def status(client):
    data = client.get(API)
    assert data.status_code == 200, data.text[:100]
    return data.json()


def post(client, body, action="start", token=None):
    headers = {"X-TraceLoop-Token": token if token is not None else status(client)["token"]}
    return client.post(f"{API}/{action}", json=body, headers=headers)


def wait_for(client, wanted, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        run = status(client)["run"]
        if run["state"] == wanted:
            return run
        if run["state"] in {"BLOCKED", "CANCELLED", "EXITED", "FAILED", "STOPPED"}:
            break
        time.sleep(.025)
    pytest.fail(f"expected {wanted}, got {run['state']}: {run['message']}")


def test_page_auth_boundaries_and_strict_inputs(client, tmp_path):
    assert 'href="/startup"' in client.get("/").text
    assert "启动助手" in client.get("/startup").text
    assert client.get("/static/startup.js").status_code == 200
    assert client.get("/static/startup.css").status_code == 200
    assert client.get(API).headers["cache-control"] == "no-store"
    assert status(client)["run"] is None
    assert status(client)["project"] is None
    assert client.get(API, headers={"Origin": "https://example.invalid"}).status_code == 403
    assert client.get(API, headers={"Sec-Fetch-Site": "same-site"}).status_code == 403
    assert client.get(API, headers={"Host": "example.invalid"}).status_code == 400
    assert client.post(API + "/start", json=options()).status_code == 403
    assert post(client, options(), token="invalid").status_code == 403
    assert post(client, options(kind="project", trust=True)).status_code == 403
    assert post(client, {}, "stop").status_code == 409
    assert post(client, {"pid": 1}, "stop").status_code == 422
    assert client.post(API + "/start", content="{}").status_code == 422
    assert client.post(API + "/start", json={"oversize": "a" * 525000}).status_code == 413
    for bad in ({}, options(port=True), options(port=1023), options(port=65536),
                options(allow_alt="true"), options(trust=1), options(kind="shell"),
                options(path="untrusted"), options(command="arbitrary")):
        reply = post(client, bad)
        assert reply.status_code == 422 and "detail" in reply.json()
    assert status(client)["run"] is None
    with workbench(tmp_path / "external.db", peer="192.0.2.1") as remote:
        assert remote.get(API).status_code == 403
    with workbench(tmp_path / "project.db", SAMPLE) as trusted:
        assert status(trusted)["project"] == "orders-api"
        assert post(trusted, options(kind="project")).status_code == 403


def test_conflict_is_real_and_token_does_not_appear_in_reports(client, tmp_path):
    cfg = options()
    initial = status(client)["token"]
    r = post(client, cfg, token=initial)
    assert r.status_code == 202
    started = r.json()
    assert started["run"]["state"] == "RUNNING" and started["token"] != initial
    assert post(client, cfg).status_code == 409
    assert post(client, {}, "stop", initial).status_code == 403
    run = wait_for(client, "VERIFIED")
    assert run["samples"] == 3 and run["port"] != cfg["port"]
    assert run["url"] == f"http://{HOST}:{run['port']}/api/info"
    assert checks.listener(run["port"], run["pid"]) == "owned"
    assert checks.listener(cfg["port"], run["pid"]) == "other"
    assert all(c["status"] == "PASS" for c in run["checks"])
    assert any("同名 HTTP 200" in e["text"] for e in run["events"])
    journal = (tmp_path / "runs.startup.json").read_text(encoding="utf-8")
    marker = psutil.Process(run["pid"]).environ()["TRACELOOP_INSTANCE"]
    for secret in (initial, started["token"], marker):
        assert secret not in journal and secret not in json.dumps(run)
    assert post(client, {}, "stop").status_code == 202
    stopped = wait_for(client, "STOPPED")
    assert stopped["url"] is None and stopped["samples"] == 3
    assert not psutil.pid_exists(run["pid"])
    assert not psutil.pid_exists(json.loads(journal)["fixture"]["pid"])


def test_preserve_an_independent_service_with_and_without_fallback(client):
    old = processes.launch(free_port())
    try:
        wait_listener(old)
        assert post(client, options(port=old.port, allow_alt=False)).status_code == 202
        blocked = wait_for(client, "BLOCKED")
        assert blocked["url"] is None and blocked["checks"][1]["status"] == "FAIL"
        assert post(client, options(port=old.port)).status_code == 202
        run = wait_for(client, "VERIFIED")
        assert run["port"] != old.port and run["pid"] != old.pid
        assert post(client, {}, "stop").status_code == 202
        wait_for(client, "STOPPED")
        assert old.alive() and checks.response(old.port, checks.DEMO, old.marker)[0]
    finally:
        old.stop()


def test_concurrent_start_and_cancel_during_observation(client, monkeypatch):
    monkeypatch.setattr(verify, "SAMPLE_INTERVAL", 4)
    token = status(client)["token"]
    with ThreadPoolExecutor(max_workers=4) as pool:
        replies = list(pool.map(lambda _: post(client, options(), token=token), range(4)))
    assert sorted(r.status_code for r in replies) == [202, 403, 403, 403]
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        run = status(client)["run"]
        if run["samples"] == 1:
            break
        time.sleep(.04)
    assert run["samples"] == 1 and run["url"] is None
    assert post(client, {}, "stop").status_code == 202
    assert post(client, {}, "stop").status_code in (403, 409)
    cancelled = wait_for(client, "CANCELLED")
    assert cancelled["url"] is None and not psutil.pid_exists(run["pid"])
    assert cancelled["checks"][3]["status"] == "UNKNOWN"
    assert all("三次采样均通过" not in e["text"] for e in cancelled["events"])


def wait_listener(instance):
    for _ in range(100):
        if checks.listener(instance.port, instance.pid) == "owned":
            return
        time.sleep(.04)
    pytest.fail("Demo process did not start")


def test_reject_wrong_instance_header_and_stale_receipt():
    app = processes.launch(free_port())
    try:
        wait_listener(app)
        assert not checks.response(app.port, checks.DEMO, "previous")[0]
        assert processes.recover(app.receipt()).pid == app.pid
        for bad in [dict(app.receipt(), proof="bad"), dict(app.receipt(), created=0),
                    dict(app.receipt(), port=1)]:
            with pytest.raises(processes.IdentityError):
                processes.recover(bad)
            assert app.alive()
    finally:
        app.stop()


def test_process_exits_after_first_valid_response(monkeypatch):
    monkeypatch.setattr(verify, "SAMPLE_INTERVAL", .01)
    app = processes.launch(free_port())
    evidence = []

    def record(index, status, detail, samples):
        evidence.append((index, status, samples))
        if index == 4 and samples == 1:
            app.stop()

    try:
        with pytest.raises(verify.VerificationError, match="退出"):
            verify.verify(app, checks.DEMO, Event(), time.monotonic() + 10, record)
        assert (3, "PASS", 1) in evidence
        assert (4, "FAIL", 1) in evidence
        assert not any(i == 4 and state == "PASS" for i, state, n in evidence)
    finally:
        app.stop()


def test_unverified_project_never_gets_a_deliverable_address():
    app = processes.launch(free_port())
    records = []
    try:
        assert not verify.verify(app, None, Event(), time.monotonic() + 8,
                                 lambda *args: records.append(args))
        assert [item[1] for item in records] == ["PASS", "PASS", "UNKNOWN", "UNKNOWN"]
    finally:
        app.stop()


def test_project_readiness_requires_a_single_documented_check(tmp_path):
    assert checks.project_probe(SAMPLE, "orders-api") == checks.DEMO
    assert not checks.project_probe(SAMPLE, "other")
    doc = tmp_path / "README.md"
    valid = '只读 GET /actuator/health HTTP 200 {"status":"UP"}'
    doc.write_text(valid, encoding="utf-8")
    assert checks.project_probe(tmp_path, "app") == checks.Probe("/actuator/health", "status", "UP")
    for content in (valid.replace("只读", ""), valid.replace("/actuator/", "//remote/"),
                    valid.replace("/health ", "/health?delete=true "), valid.replace("UP", "DOWN"),
                    valid + "\n" + valid.replace("health", "ready")):
        doc.write_text(content, encoding="utf-8")
        assert checks.project_probe(tmp_path, "app") is None


@pytest.mark.parametrize("status_code,body,mime", [
    (302, b'{"status":"UP"}', "application/json"),
    (503, b'{"status":"UP"}', "application/json"),
    (200, b'{"status":"UP"}', "text/html"),
    (200, b'{"status":"DOWN"}', "application/json"),
    (200, b'{"status":"DOWN","status":"UP"}', "application/json"),
    (200, b'not json', "application/json"),
    (200, b'{"status":"UP"}' + b' ' * 65536, "application/json"),
], ids=["redirect", "unavailable", "html", "down", "duplicate", "malformed", "oversized"])
def test_no_redirect_or_false_positive(status_code, body, mime):
    hits = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            self.send_response(status_code)
            self.send_header("Content-Type", mime)
            self.send_header("Location", "/forbidden")
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer((HOST, 0), Handler) as server:
        thread = Thread(target=server.serve_forever, args=(.02,))
        thread.start()
        try:
            probe = checks.Probe("/health", "status", "UP")
            assert not checks.response(server.server_port, probe, "")[0]
            assert hits == ["/health"]
        finally:
            server.shutdown()
            thread.join()


def test_one_controller_per_store_and_safe_reopen(tmp_path):
    path = tmp_path / "last.json"
    first = Supervisor(path, None)
    second = Supervisor(path, None)
    try:
        assert first.block is None and second.block
    finally:
        first.close()
        second.close()
    path.write_text("{", encoding="utf-8")
    invalid = Supervisor(path, None)
    try:
        assert invalid.block and path.read_text() == "{"
    finally:
        invalid.close()


def test_a_missing_receipt_cannot_start_a_process(tmp_path, monkeypatch):
    supervisor = Supervisor(tmp_path / "last.json", None)

    def disk_full(_):
        raise OSError("sensitive path")

    monkeypatch.setattr(supervisor.journal, "save", disk_full)
    try:
        with pytest.raises(Conflict, match="无法保存"):
            supervisor.start(supervisor.token, **options())
        assert supervisor.thread is None
        assert supervisor.snapshot()["run"]["state"] == "BLOCKED"
        assert "sensitive path" not in str(supervisor.snapshot()["run"])
    finally:
        supervisor.close()


def test_recovered_copy_must_have_the_same_directory_identity(tmp_path, monkeypatch):
    monkeypatch.setattr(processes.tempfile, "gettempdir", lambda: str(tmp_path))
    unowned = tmp_path / "TraceLoop-startup-not-ours"
    unowned.mkdir()
    dummy = processes.Instance(psutil.Process(), 0, free_port(), "unused", work=unowned,
                               copy_id="different")
    with pytest.raises(processes.IdentityError, match="归属"):
        dummy.clean_recovered_copy()
    assert unowned.exists()
    with pytest.raises(processes.IdentityError, match="位置"):
        processes._copy_id(tmp_path)


def test_monitor_revokes_url_after_exit(client):
    assert post(client, options()).status_code == 202
    run = wait_for(client, "VERIFIED")
    process = psutil.Process(run["pid"])
    assert process.ppid() == psutil.Process().pid
    process.terminate()
    process.wait(timeout=5)
    exited = wait_for(client, "EXITED")
    assert exited["url"] is None and exited["samples"] == 3


def test_unverifiable_or_lost_port_never_contacts_a_service(monkeypatch):
    app = processes.launch(free_port())
    monkeypatch.setattr(checks, "response", lambda *_: pytest.fail("contacted unproven listener"))
    try:
        for value in ("unknown", "exposed", "other"):
            monkeypatch.setattr(checks, "listener", lambda *_: value)
            err = verify.PortTaken if value == "other" else verify.VerificationError
            with pytest.raises(err):
                verify.verify(app, checks.DEMO, Event(), time.monotonic() + 2, lambda *_: None)
    finally:
        app.stop()


@pytest.mark.parametrize("signature,expected", [
    (b"Communications link failure", "数据库连接失败"),
    (b"Failed to configure a DataSource", "数据源配置"),
    (b"java.lang.UnsupportedClassVersionError", "JDK"),
    (b"Address already in use", "监听地址"),
])
def test_jvm_diagnostics_keep_only_failure_categories(signature, expected):
    raw = b"sensitive-value " + signature + b" jdbc:private-data"
    result = processes.diagnosis(raw.lower())
    assert expected in result
    assert "sensitive-value" not in result and "private-data" not in result
    assert processes.diagnosis(b"arbitrary service log") is None


def test_stolen_candidate_restarts_with_fresh_evidence(client, monkeypatch):
    original = verify.verify
    attempts = []

    def verify_or_lose_port(instance, probe, cancel, deadline, record):
        attempts.append(instance)
        if len(attempts) == 1:
            record(2, "FAIL", "测试中模拟端口被抢占。", 0)
            raise verify.PortTaken("occupied")
        assert not attempts[0].alive()
        return original(instance, probe, cancel, deadline, record)

    monkeypatch.setattr(verify, "verify", verify_or_lose_port)
    assert post(client, options()).status_code == 202
    run = wait_for(client, "VERIFIED")
    assert len(attempts) == 2 and attempts[0].port != attempts[1].port
    assert run["pid"] == attempts[1].pid and run["samples"] == 3
    assert all(item["status"] == "PASS" for item in run["checks"])


def test_repeated_port_races_are_bounded(client, monkeypatch):
    attempts = []

    def occupied(instance, *_):
        attempts.append(instance)
        raise verify.PortTaken("occupied")

    monkeypatch.setattr(verify, "verify", occupied)
    assert post(client, options()).status_code == 202
    run = wait_for(client, "BLOCKED")
    assert len(attempts) == 3 and all(not instance.alive() for instance in attempts)
    assert run["url"] is None and run["samples"] == 0
