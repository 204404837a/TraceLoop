"""Acceptance/regression tests use isolated databases and no outside services."""
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

import engine
import workflow
from app import create_app
from store import digest


@pytest.fixture
def client(tmp_path):
    app = create_app(tmp_path / "runs.db", delay=0, start_worker=False)
    with TestClient(app) as c:
        yield c


def create(client, scenario="A", **extra):
    r = client.post("/api/runs", json=dict(scenario=scenario, **extra))
    assert r.status_code == 202, r.text[:300]
    return r.json()["id"]


def drain(client, rid):
    worker = client.app.state.worker
    for _ in range(20):
        if not worker.step(rid):
            return client.get("/api/runs/" + rid).json()
    pytest.fail("worker did not stop")


@pytest.mark.parametrize("scenario,rounds", [("A", 3), ("B", 2), ("C", 1)])
def test_success_and_repeat_download(client, scenario, rounds):
    rid = create(client, scenario)
    url = "/api/runs/" + rid
    assert client.get(url + "/export").status_code == 409
    run = drain(client, rid)
    assert run["status"] == "SUCCEEDED"
    assert [v["round"] for v in run["history"]] == list(range(1, rounds + 1))
    assert all(v["changed"] == ["C06"] for v in run["history"][1:])
    first = client.get(url + "/export")
    assert first.status_code == 200 and first.content.startswith(b"PK")
    assert client.get(url + "/export").content == first.content
    assert run["artifact_sha256"] == digest(first.content)
    assert client.post(url + "/resume").status_code == 409
    assert client.post(url + "/cancel").status_code == 409


def test_custom_two_defects(client):
    cases = engine.generate(engine.default_spec(), "C")
    cases[5]["checks"].pop()
    cases[8]["checks"].append("必须返回 HTTP 400。")
    rid = create(client, "CUSTOM", cases=cases)
    run = drain(client, rid)
    assert run["status"] == "SUCCEEDED"
    assert [v["report"]["effective"] for v in run["history"]] == [8, 10]
    assert run["history"][1]["changed"] == ["C06", "C09"]


def test_t07_new_scheduler_recovers_review_without_regenerating(client, monkeypatch):
    rid = create(client)
    worker = client.app.state.worker
    worker.step(rid)
    worker.step(rid)
    assert worker.ledger.get(rid)["stage"] == "REPAIR"
    monkeypatch.setattr(engine, "generate", lambda *args: pytest.fail("regenerated"))
    app2 = create_app(worker.ledger.path, delay=0)
    with TestClient(app2) as restarted:
        for _ in range(150):
            data = restarted.get("/api/runs/" + rid).json()
            if data["status"] == "SUCCEEDED":
                break
            time.sleep(0.02)
        assert data["status"] == "SUCCEEDED"
        assert [h["round"] for h in data["history"]] == [1, 2, 3]


def test_t08_timeout_stops_replay(client, monkeypatch):
    rid = create(client)
    def timeout(*_):
        raise TimeoutError
    monkeypatch.setattr(engine, "generate", timeout)
    worker = client.app.state.worker
    worker.step(rid)
    assert worker.ledger.get(rid)["status"] == "PAUSED"
    assert worker.ledger.next_id() is None
    assert not worker.step(rid)


def test_t09_cancel_during_export_discards_late_result(client, monkeypatch):
    rid = create(client, "C")
    worker = client.app.state.worker
    worker.step(rid)
    worker.step(rid)
    assert worker.ledger.get(rid)["stage"] == "EXPORT"
    original = workflow.render_xlsx

    def interrupt(run):
        worker.ledger.control(rid, "cancel")
        return original(run)
    monkeypatch.setattr(workflow, "render_xlsx", interrupt)
    assert not worker.step(rid)
    assert worker.ledger.get(rid)["status"] == "CANCELLED"
    assert client.get(f"/api/runs/{rid}/export").status_code == 409
    with worker.ledger.connection() as db:
        assert not db.execute("SELECT 1 FROM exports").fetchone()


@pytest.mark.parametrize("scenario,settings,rounds,reason", [
    ("A", {"max_rounds": 2}, 2, "用完审查轮次"),
    ("B", {"auto_repair": False}, 1, "已关闭"),
    ("STUCK", {"max_rounds": 6}, 3, "连续两次修订无进展"),
])
def test_t10_failed_review_only_draft(client, scenario, settings, rounds, reason):
    rid = create(client, scenario, **settings)
    run = drain(client, rid)
    assert run["status"] == "INCOMPLETE"
    assert run["round"] == rounds and reason in run["message"]
    assert run["report"]["issues"]
    assert client.get(f"/api/runs/{rid}/export").status_code == 409
    draft = client.get(f"/api/runs/{rid}/export?draft=true")
    assert draft.status_code == 200 and "draft" in draft.headers["content-disposition"]


def test_t11_template_and_state_versions(client):
    template = client.get("/api/template")
    body = {"spec": template.json()}
    assert client.post("/api/runs", headers={"If-Match": '"stale"'}, json=body).status_code == 409
    accepted = client.post("/api/runs", headers={"If-Match": template.headers["etag"]}, json=body)
    url = "/api/runs/" + accepted.json()["id"]
    tag = client.get(url).headers["etag"]
    assert client.post(url + "/pause", headers={"If-Match": tag}).json()["status"] == "PAUSED"
    assert client.post(url + "/resume", headers={"If-Match": tag}).status_code == 409
    assert client.app.state.ledger.next_id() is None
    assert client.post(url + "/resume").json()["status"] == "QUEUED"


def test_t12_concurrent_idempotency(client):
    def post(scenario):
        return client.post("/api/runs", headers={"Idempotency-Key": "same"}, json={"scenario": scenario})
    with ThreadPoolExecutor(max_workers=4) as pool:
        ids = {res.json()["id"] for res in pool.map(post, ["A"] * 8)}
    assert len(ids) == len(client.get("/api/runs").json()) == 1
    assert post("B").status_code == 409


def test_patch_rejected_keeps_review(client, monkeypatch):
    rid = create(client, "B")
    original = engine.repair

    def inject(*args):
        cases = original(*args)
        cases[2]["title"] = "越权改动"
        return cases
    monkeypatch.setattr(engine, "repair", inject)
    run = drain(client, rid)
    assert run["status"] == "FAILED" and "C03" in run["message"]
    assert run["cases"] == run["history"][0]["cases"]


def test_technical_retry_and_deadline(client, monkeypatch):
    rid = create(client)
    def faulty(*_):
        raise OSError
    monkeypatch.setattr(engine, "generate", faulty)
    run = drain(client, rid)
    assert run["status"] == "FAILED" and run["retries"] == 2 and run["round"] == 0
    rid = create(client)
    monkeypatch.setattr(workflow, "MAX_ACTIVE_MS", 0)
    run = drain(client, rid)
    assert run["status"] == "INCOMPLETE" and run["round"] == 0


def test_corrupt_publication_blocked(client, monkeypatch):
    rid = create(client, "C")
    monkeypatch.setattr(workflow, "render_xlsx", lambda _: b"not an xlsx")
    run = drain(client, rid)
    assert run["status"] == "FAILED" and not run["artifact_sha256"]
    assert client.get(f"/api/runs/{rid}/export").status_code == 409


def test_origin_responses_and_inputs(client):
    assert client.get("/").status_code == 200
    assert client.get("/static/app.js").status_code == 200
    assert client.get("/static/style.css").status_code == 200
    assert client.get("/api/runs/unseen").status_code == 404
    assert client.post("/api/runs", headers={"Origin": "https://other.example"}, json={}).status_code == 403
    assert client.post("/api/runs", json={"max_rounds": 0}).status_code == 422
    assert client.post("/api/runs", json={"spec": {}}).status_code == 422
    assert client.post("/api/runs", json={"spec": {"title": "X" * 530000}}).status_code == 413
    assert client.post("/api/runs", json={"scenario": "CUSTOM", "cases": []}).status_code == 422
    assert client.get("/api/runs").json() == []

