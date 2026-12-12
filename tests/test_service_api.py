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


def transcribe_runner(job, store):
    folder = store.job_dir(job.job_id)
    assert (folder / job.input_file).read_bytes() == b"BYTES-DE-AUDIO"  # llego completo
    (folder / "transcripcion.txt").write_bytes(b"Hello there.\n")  # bytes: igual en Windows y Linux
    (folder / job.input_file).unlink()
    return "transcripcion.txt"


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
        app = create_app(store=JobStore(tmp_path / "jobs"),
                         runners={"armar": runner, "transcribir": transcribe_runner}, start_worker=start_worker)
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
    {"sentences": "A sentence. | Una oración."},  # sin deck ni linea @deck
    {"sentences": "@deck: podcast\nA sentence. | Una oración.", "deck": "aula"},  # no coinciden
    {"sentences": "@deck podcast\nA sentence. | Una oración."},  # linea @deck mal escrita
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
    assert 'filename="alumno_42_aula.apkg"' in res.headers["content-disposition"]  # D5b-1


def test_armar_takes_the_deck_from_the_deck_line_when_no_deck_is_sent(make_client):
    c = make_client()
    r = c.post("/jobs/armar", json={"sentences": "@deck: blogs\n" + GOOD["sentences"]}, headers=HEADERS)
    assert r.status_code == 202
    job_id = r.json()["job_id"]
    body = wait_for(c, job_id, {"succeeded", "failed"})
    assert body["status"] == "succeeded" and body["deck"] == "blogs"
    saved = (c.app.state.store.job_dir(job_id) / "oraciones.txt").read_text(encoding="utf-8")
    assert saved.splitlines()[0] == "@deck: blogs"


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


# ---------------- transcribir ----------------

AUDIO = {"file": ("clase.mp3", b"BYTES-DE-AUDIO", "audio/mpeg")}


def jobs_on_disk(tmp_path):
    return list((tmp_path / "jobs").iterdir())


def test_transcribir_requires_the_api_key_before_reading_the_upload(make_client, tmp_path):
    c = make_client()
    assert c.post("/jobs/transcribir", files=AUDIO).status_code == 401
    assert c.post("/jobs/transcribir", files=AUDIO, headers={"X-API-Key": "otra"}).status_code == 401
    assert jobs_on_disk(tmp_path) == []


def test_transcribir_full_flow_upload_poll_and_download(make_client):
    c = make_client()
    r = c.post("/jobs/transcribir", files=AUDIO, data={"language": "en", "client_ref": "alumno_7"}, headers=HEADERS)
    assert r.status_code == 202
    accepted = r.json()
    assert r.headers["location"] == f"/jobs/{accepted['job_id']}"

    body = wait_for(c, accepted["job_id"], {"succeeded", "failed"})
    assert body["status"] == "succeeded", body
    assert body["client_ref"] == "alumno_7" and body["language"] == "en"

    res = c.get(body["result_url"], headers=HEADERS)
    assert res.status_code == 200 and res.text == "Hello there.\n"
    assert res.headers["content-type"].startswith("text/plain")
    assert f"transcripcion_{accepted['job_id']}.txt" in res.headers["content-disposition"]


def test_transcribir_stores_the_upload_under_a_fixed_name_never_the_client_filename(make_client, tmp_path):
    c = make_client(start_worker=False)
    evil = {"file": ("../../etc/pasaporte.MP3", b"BYTES-DE-AUDIO", "audio/mpeg")}
    job_id = c.post("/jobs/transcribir", files=evil, headers=HEADERS).json()["job_id"]
    names = sorted(p.name for p in (tmp_path / "jobs" / job_id).iterdir())
    assert names == ["entrada.mp3", "job.json"]  # extension en minusculas, nombre fijo


@pytest.mark.parametrize("files,data,detail", [
    ({"file": ("nota.txt", b"hola", "text/plain")}, {}, "Extension no permitida"),
    ({"file": ("sin_extension", b"hola", "audio/mpeg")}, {}, "sin extension"),
    ({"file": ("clase.mp3", b"", "audio/mpeg")}, {}, "vacio"),
    ({"otro": ("clase.mp3", b"hola", "audio/mpeg")}, {}, "Falta el archivo"),
    ({"file": ("clase.mp3", b"hola", "audio/mpeg")}, {"language": "ingles!"}, "language"),
    ({"file": ("clase.mp3", b"hola", "audio/mpeg")}, {"client_ref": "con espacios"}, "client_ref"),
])
def test_transcribir_invalid_uploads_are_422_and_leave_nothing_behind(make_client, tmp_path, files, data, detail):
    r = make_client().post("/jobs/transcribir", files=files, data=data, headers=HEADERS)
    assert r.status_code == 422
    assert detail in r.json()["detail"]
    assert jobs_on_disk(tmp_path) == []


def test_transcribir_without_multipart_body_is_422(make_client, tmp_path):
    r = make_client().post("/jobs/transcribir", json={"file": "x"}, headers=HEADERS)
    assert r.status_code == 422 and jobs_on_disk(tmp_path) == []


def test_transcribir_rejects_files_over_the_limit(make_client, tmp_path, monkeypatch):
    monkeypatch.setenv("MAX_UPLOAD_MB", "1")
    c = make_client()
    # Muy grande: se rechaza por Content-Length, sin leerlo
    big = {"file": ("clase.mp3", b"0" * (2 * 1024 * 1024), "audio/mpeg")}
    assert c.post("/jobs/transcribir", files=big, headers=HEADERS).status_code == 413
    # Apenas pasado del limite: se detecta mientras se guarda, y se borra lo guardado
    just_over = {"file": ("clase.mp3", b"0" * (1024 * 1024 + 100), "audio/mpeg")}
    assert c.post("/jobs/transcribir", files=just_over, headers=HEADERS).status_code == 413
    assert jobs_on_disk(tmp_path) == []
    # Justo en el limite si pasa
    ok = {"file": ("clase.mp3", b"0" * 1024 * 1024, "audio/mpeg")}
    assert c.post("/jobs/transcribir", files=ok, headers=HEADERS).status_code == 202


def _download_name(c, body):
    job_id = c.post("/jobs/armar", json=body, headers=HEADERS).json()["job_id"]
    wait_for(c, job_id, {"succeeded"})
    res = c.get(f"/jobs/{job_id}/result", headers=HEADERS)
    assert res.status_code == 200
    return res.headers["content-disposition"]


def test_armar_result_is_named_client_and_deck(make_client):
    # D5b-1: <cliente>_<mazo>.apkg
    disposition = _download_name(make_client(), {**GOOD, "client_ref": "prueba01"})
    assert 'filename="prueba01_aula.apkg"' in disposition


def test_armar_result_without_client_is_named_after_the_deck(make_client):
    disposition = _download_name(make_client(), GOOD)
    assert 'filename="aula.apkg"' in disposition
    assert "_aula" not in disposition


def test_armar_result_name_uses_the_deck_from_the_deck_line(make_client):
    body = {"sentences": "@deck: podcast\nI would like a loan. | Quisiera un préstamo.", "client_ref": "a014"}
    assert 'filename="a014_podcast.apkg"' in _download_name(make_client(), body)


def test_old_armar_job_without_deck_keeps_the_job_id_name(make_client):
    from service.main import _apkg_name
    from service.jobs import Job
    job = Job(job_id="job_abcdefabcdef", kind="armar", deck=None, client_ref="a014")
    assert _apkg_name(job) == "mazo_job_abcdefabcdef.apkg"


def test_apkg_name_cleans_odd_characters():
    from service.main import _apkg_name
    from service.jobs import Job
    job = Job(job_id="job_abcdefabcdef", kind="armar", deck="a b/c", client_ref="x.y")
    assert _apkg_name(job) == "x_y_a_b_c.apkg"


def test_transcription_result_keeps_its_txt_name(make_client):
    c = make_client()
    files = {"file": ("clase.mp3", b"BYTES-DE-AUDIO", "audio/mpeg")}
    job_id = c.post("/jobs/transcribir", files=files, data={"client_ref": "a014"}, headers=HEADERS).json()["job_id"]
    wait_for(c, job_id, {"succeeded"})
    res = c.get(f"/jobs/{job_id}/result", headers=HEADERS)
    assert f"transcripcion_{job_id}.txt" in res.headers["content-disposition"]
