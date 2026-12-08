"""Pruebas de POST /jobs/transcribir-inbox (audio pedido por nombre; runner falso, sin GPU)."""
import os
import time

import pytest
from fastapi.testclient import TestClient

from service.jobs import JobStore
from service.main import create_app

KEY = "clave-de-prueba"
HEADERS = {"X-API-Key": KEY}
URL = "/jobs/transcribir-inbox"
AUDIO_BYTES = b"BYTES-DE-AUDIO"


def fake_transcribe_runner(job, store):
    """Imita al runner real: lee la copia, escribe la transcripcion y borra la copia."""
    folder = store.job_dir(job.job_id)
    assert (folder / job.input_file).read_bytes() == AUDIO_BYTES  # la copia llego completa
    (folder / "transcripcion.txt").write_bytes(b"Hello there.\n")
    (folder / job.input_file).unlink()
    return "transcripcion.txt"


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("SERVICE_API_KEY", KEY)
    monkeypatch.setenv("INBOX_DIR", str(tmp_path / "inbox"))


@pytest.fixture
def inbox(tmp_path):
    folder = tmp_path / "inbox"
    folder.mkdir()
    return folder


@pytest.fixture
def make_client(tmp_path):
    clients = []

    def factory(start_worker=True):
        app = create_app(store=JobStore(tmp_path / "jobs"), runners={"transcribir": fake_transcribe_runner},
                         start_worker=start_worker)
        client = TestClient(app)
        client.__enter__()
        clients.append(client)
        return client

    yield factory
    for client in clients:
        client.__exit__(None, None, None)


def wait_for(client, job_id, wanted, timeout=5.0):
    end = time.time() + timeout
    body = {}
    while time.time() < end:
        body = client.get(f"/jobs/{job_id}", headers=HEADERS).json()
        if body["status"] in wanted:
            return body
        time.sleep(0.02)
    raise AssertionError(f"no llego a {wanted}: {body}")


def jobs_on_disk(tmp_path):
    return list((tmp_path / "jobs").iterdir())


def test_requires_the_api_key(make_client, inbox, tmp_path):
    (inbox / "clase.mp3").write_bytes(AUDIO_BYTES)
    c = make_client()
    assert c.post(URL, json={"file_name": "clase.mp3"}).status_code == 401
    assert c.post(URL, json={"file_name": "clase.mp3"}, headers={"X-API-Key": "otra"}).status_code == 401
    assert jobs_on_disk(tmp_path) == []


@pytest.mark.parametrize("name", ["a014__bank-loan.mp3", "A014__Clase Número 2.MP3"])
def test_full_flow_by_name_and_the_original_stays_in_the_inbox(make_client, inbox, name):
    (inbox / name).write_bytes(AUDIO_BYTES)
    c = make_client()
    r = c.post(URL, json={"file_name": name, "language": "EN", "client_ref": "a014"}, headers=HEADERS)
    assert r.status_code == 202
    accepted = r.json()
    assert r.headers["location"] == f"/jobs/{accepted['job_id']}"

    body = wait_for(c, accepted["job_id"], {"succeeded", "failed"})
    assert body["status"] == "succeeded", body
    assert body["client_ref"] == "a014" and body["language"] == "en"

    res = c.get(body["result_url"], headers=HEADERS)
    assert res.status_code == 200 and res.text == "Hello there.\n"
    assert f"transcripcion_{accepted['job_id']}.txt" in res.headers["content-disposition"]
    assert (inbox / name).read_bytes() == AUDIO_BYTES  # decision P30: se copia, el original no se toca


def test_the_job_gets_a_copy_under_a_fixed_name(make_client, inbox, tmp_path):
    (inbox / "Clase.MP3").write_bytes(AUDIO_BYTES)
    c = make_client(start_worker=False)  # el trabajo se queda en cola: se ve lo que hay en su carpeta
    job_id = c.post(URL, json={"file_name": "Clase.MP3"}, headers=HEADERS).json()["job_id"]
    names = sorted(p.name for p in (tmp_path / "jobs" / job_id).iterdir())
    assert names == ["entrada.mp3", "job.json"]  # nombre fijo, extension en minusculas
    assert (inbox / "Clase.MP3").is_file()


@pytest.mark.parametrize("name", [
    "../secreto.mp3",
    "..\\secreto.mp3",
    "sub/clase.mp3",
    "sub\\clase.mp3",
    "C:\\Windows\\clase.mp3",
    "C:clase.mp3",
    "/etc/clase.mp3",
    "clase.mp3 ",
    " clase.mp3",
    "cla*se.mp3",
    "clase?.mp3",
    "clase\x00.mp3",
    "..",
    "nota.txt",
    "sin_extension",
    "clase.mp3.exe",
])
def test_names_that_are_not_a_plain_audio_name_are_422_and_create_nothing(make_client, inbox, tmp_path, name):
    (tmp_path / "secreto.mp3").write_bytes(b"NO-DEBE-LEERSE")  # fuera de la carpeta de entrada
    (inbox / "clase.mp3").write_bytes(AUDIO_BYTES)
    r = make_client().post(URL, json={"file_name": name}, headers=HEADERS)
    assert r.status_code == 422, r.text
    assert jobs_on_disk(tmp_path) == []


@pytest.mark.parametrize("payload", [
    {},
    {"file_name": ""},
    {"file_name": "clase.mp3", "language": "ingles!"},
    {"file_name": "clase.mp3", "client_ref": "con espacios"},
    {"file_name": "x" * 201 + ".mp3"},
])
def test_invalid_bodies_are_422(make_client, inbox, tmp_path, payload):
    (inbox / "clase.mp3").write_bytes(AUDIO_BYTES)
    assert make_client().post(URL, json=payload, headers=HEADERS).status_code == 422
    assert jobs_on_disk(tmp_path) == []


def test_unknown_name_is_404_and_suggests_similar_names(make_client, inbox, tmp_path):
    (inbox / "a014__bank-loan.mp3").write_bytes(AUDIO_BYTES)
    (inbox / "zzz__otra-cosa.wav").write_bytes(AUDIO_BYTES)
    r = make_client().post(URL, json={"file_name": "a014__bank-lone.mp3"}, headers=HEADERS)
    assert r.status_code == 404
    detail = r.json()["detail"]
    assert "No hay un archivo con ese nombre" in detail and "a014__bank-loan.mp3" in detail
    assert str(inbox) not in detail  # nunca se muestra la ruta del disco
    assert jobs_on_disk(tmp_path) == []


def test_missing_inbox_folder_is_created_and_answers_404(make_client, tmp_path):
    assert not (tmp_path / "inbox").exists()
    r = make_client().post(URL, json={"file_name": "clase.mp3"}, headers=HEADERS)
    assert r.status_code == 404
    assert (tmp_path / "inbox").is_dir()


def test_a_folder_named_like_an_audio_is_not_a_file(make_client, inbox, tmp_path):
    (inbox / "carpeta.mp3").mkdir()
    assert make_client().post(URL, json={"file_name": "carpeta.mp3"}, headers=HEADERS).status_code == 404
    assert jobs_on_disk(tmp_path) == []


def test_symlink_to_a_file_outside_is_rejected(make_client, inbox, tmp_path):
    outside = tmp_path / "secreto.mp3"
    outside.write_bytes(b"NO-DEBE-LEERSE")
    try:
        os.symlink(outside, inbox / "atajo.mp3")
    except (OSError, NotImplementedError):
        pytest.skip("este sistema no permite crear enlaces simbolicos")
    r = make_client().post(URL, json={"file_name": "atajo.mp3"}, headers=HEADERS)
    assert r.status_code == 422
    assert jobs_on_disk(tmp_path) == []


def test_empty_and_oversized_files(make_client, inbox, tmp_path, monkeypatch):
    monkeypatch.setenv("MAX_UPLOAD_MB", "1")
    (inbox / "vacio.mp3").write_bytes(b"")
    (inbox / "justo.mp3").write_bytes(b"0" * 1024 * 1024)
    (inbox / "grande.mp3").write_bytes(b"0" * (1024 * 1024 + 1))
    c = make_client(start_worker=False)
    assert c.post(URL, json={"file_name": "vacio.mp3"}, headers=HEADERS).status_code == 422
    assert c.post(URL, json={"file_name": "grande.mp3"}, headers=HEADERS).status_code == 413
    assert jobs_on_disk(tmp_path) == []
    assert c.post(URL, json={"file_name": "justo.mp3"}, headers=HEADERS).status_code == 202


def test_copy_failure_is_409_and_leaves_no_job(make_client, inbox, tmp_path, monkeypatch):
    (inbox / "clase.mp3").write_bytes(AUDIO_BYTES)

    def boom(src, dst):
        raise PermissionError("archivo en uso")

    monkeypatch.setattr("service.main.shutil.copyfile", boom)
    r = make_client().post(URL, json={"file_name": "clase.mp3"}, headers=HEADERS)
    assert r.status_code == 409
    assert jobs_on_disk(tmp_path) == []


def test_uploading_still_works_next_to_the_new_endpoint(make_client):
    r = make_client(start_worker=False).post("/jobs/transcribir", headers=HEADERS,
                                             files={"file": ("clase.mp3", AUDIO_BYTES, "audio/mpeg")})
    assert r.status_code == 202
