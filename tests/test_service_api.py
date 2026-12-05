"""Pruebas de los endpoints (TestClient, runner falso: no usa GPU ni Kokoro)."""
import time

import pytest
from fastapi.testclient import TestClient

from service.jobs import JobStore
from service.main import create_app
from service.worker import JobError

KEY = "clave-de-prueba"
HEADERS = {"X-API-Key": KEY}
GOOD = {"sentences": "I would like a loan. | Quisiera un préstamo.\nWhat is the rate? | ¿Cuál es la tasa?", "deck": "aula"}


def ok_runner(job, store):
    (store.job_dir(job.job_id) / "mazo.apkg").write_bytes(b"APKG-FALSO")
    return "mazo.apkg"


def failing_runner(job, store):
    (store.job_dir(job.job_id) / "log.txt").write_text("linea 1\nExplotó la etapa\n", encoding="utf-8")
    raise JobError("La etapa 'audios' fallo (codigo 1).")


@pytest.fixture(autouse=True)
def api_key(monkeypatch):
    monkeypatch.setenv("SERVICE_API_KEY", KEY)


@pytest.fixture
def make_client(tmp_path):
    clients = []

    def factory(runner=ok_runner, start_worker=True):
        app = create_app(store=JobStore(tmp_path / "jobs"), runners={"armar": runner}, start_worker=start_worker)
        client = TestClient(app)
        client.__enter__()  # arranca el lifespan (y el worker)
        clients.append(client)
        return client

    yield factory
    for client in clients:
        client.__exit__(None, None, None)


def wait_for(client, job_id, wanted, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        body = client.get(f"/jobs/{job_id}", headers=HEADERS).json()
        if body["status"] in wanted:
            return body
        time.sleep(0.02)
    raise AssertionError(f"no llego a {wanted}: {body}")


def test_health_is_open_and_unchanged(make_client):
    r = make_client().get("/health")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok" and body["service"] == "anki-pipeline" and "time_utc" in body


def test_jobs_require_the_api_key(make_client):
    c = make_client()
    assert c.post("/jobs/armar", json=GOOD).status_code == 401
    assert c.post("/jobs/armar", json=GOOD, headers={"X-API-Key": "otra"}).status_code == 401
    assert c.get("/jobs/job_abcdefabcdef").status_code == 401
    assert c.get("/jobs/job_abcdefabcdef/result", headers={"X-API-Key": ""}).status_code == 401


def test_service_without_configured_key_refuses_everything(make_client, monkeypatch):
    monkeypatch.delenv("SERVICE_API_KEY", raising=False)
    r = make_client().post("/jobs/armar", json=GOOD, headers=HEADERS)
    assert r.status_code == 503


@pytest.mark.parametrize("payload", [
    {"sentences": "sin separador", "deck": "aula"},
    {"sentences": "A sentence. | Una oración.", "deck": "no_existe"},
    {"sentences": "", "deck": "aula"},
    {"sentences": "A sentence. | Una oración.", "deck": "aula", "client_ref": "con espacios!"},
])
def test_invalid_requests_are_422_and_create_no_job(make_client, tmp_path, payload):
    r = make_client().post("/jobs/armar", json=payload, headers=HEADERS)
    assert r.status_code == 422
    assert not any((tmp_path / "jobs").iterdir())


def test_full_flow_submit_poll_and_download(make_client):
    c = make_client()
    r = c.post("/jobs/armar", json={**GOOD, "client_ref": "alumno_42"}, headers=HEADERS)
    assert r.status_code == 202
    accepted = r.json()
    assert r.headers["location"] == accepted["status_url"] == f"/jobs/{accepted['job_id']}"

    body = wait_for(c, accepted["job_id"], {"succeeded", "failed"})
    assert body["status"] == "succeeded"
    assert body["deck"] == "aula" and body["n_sentences"] == 2 and body["client_ref"] == "alumno_42"
    assert body["result_url"] == f"/jobs/{accepted['job_id']}/result"

    res = c.get(body["result_url"], headers=HEADERS)
    assert res.status_code == 200 and res.content == b"APKG-FALSO"
    assert accepted["job_id"] in res.headers["content-disposition"]


def test_queued_job_has_no_result_yet(make_client):
    c = make_client(start_worker=False)  # el trabajo se queda en cola
    job_id = c.post("/jobs/armar", json=GOOD, headers=HEADERS).json()["job_id"]
    assert c.get(f"/jobs/{job_id}", headers=HEADERS).json()["status"] == "queued"
    assert c.get(f"/jobs/{job_id}/result", headers=HEADERS).status_code == 409


def test_failed_job_reports_error_and_log_tail(make_client):
    c = make_client(runner=failing_runner)
    job_id = c.post("/jobs/armar", json=GOOD, headers=HEADERS).json()["job_id"]
    body = wait_for(c, job_id, {"succeeded", "failed"})
    assert body["status"] == "failed"
    assert "'audios' fallo" in body["error"]
    assert "Explotó la etapa" in body["log_tail"]
    assert body["result_url"] is None
    assert c.get(f"/jobs/{job_id}/result", headers=HEADERS).status_code == 409


def test_unknown_and_malformed_ids_are_404(make_client):
    c = make_client()
    assert c.get("/jobs/job_000000000000", headers=HEADERS).status_code == 404
    assert c.get("/jobs/..%2F..%2Fsecreto", headers=HEADERS).status_code == 404
    assert c.get("/jobs/job_000000000000/result", headers=HEADERS).status_code == 404
