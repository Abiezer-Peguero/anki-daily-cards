"""Pruebas del prompt de arranque (etapa 6): mazo y cantidad al pedir la transcripcion y GET /jobs/{id}/prompt."""
import socket
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from anki_pipeline.prompt import build_prompt
from service import links
from service.jobs import JobStore
from service.main import create_app

KEY = "clave-de-prueba"
HEADERS = {"X-API-Key": KEY}
LINK = "https://youtu.be/sLaoFiVnJJc"
TRANSCRIPT = "Hello {{DECK}} there.\nThe bank approved my loan.\n"


def fake_runner(job, store):
    """Imita a un runner de transcripcion: deja la transcripcion como resultado."""
    folder = store.job_dir(job.job_id)
    (folder / "transcripcion.txt").write_text(TRANSCRIPT, encoding="utf-8", newline="\n")
    for leftover in ("entrada.mp3", "enlace.txt"):
        (folder / leftover).unlink(missing_ok=True)
    return "transcripcion.txt"


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("SERVICE_API_KEY", KEY)
    monkeypatch.setenv("INBOX_DIR", str(tmp_path / "inbox"))
    monkeypatch.delenv("ANTIVIRUS_PROVIDER", raising=False)
    (tmp_path / "inbox").mkdir()
    (tmp_path / "inbox" / "clase.mp3").write_bytes(b"AUDIO")
    monkeypatch.setattr(links.socket, "getaddrinfo",
                        lambda host, port, type=0: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("142.250.80.46", port))])


@pytest.fixture
def make_client(tmp_path):
    clients = []

    def factory(start_worker=True):
        app = create_app(store=JobStore(tmp_path / "jobs"), start_worker=start_worker,
                         runners={"transcribir": fake_runner, "descargar": fake_runner, "armar": fake_runner})
        client = TestClient(app)
        client.__enter__()
        clients.append(client)
        return client

    yield factory
    for client in clients:
        client.__exit__(None, None, None)


def wait_done(client, job_id, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        body = client.get(f"/jobs/{job_id}", headers=HEADERS).json()
        if body["status"] in ("succeeded", "failed"):
            return body
        time.sleep(0.02)
    raise AssertionError("el trabajo no termino")


def submit(client, kind, **extra):
    if kind == "inbox":
        r = client.post("/jobs/transcribir-inbox", json={"file_name": "clase.mp3", **extra}, headers=HEADERS)
    else:
        r = client.post("/jobs/descargar", json={"url": LINK, **extra}, headers=HEADERS)
    assert r.status_code == 202, r.text
    return r.json()["job_id"]


@pytest.mark.parametrize("kind", ["inbox", "link"])
def test_prompt_uses_the_deck_and_count_of_the_request(make_client, kind):
    c = make_client()
    job_id = submit(c, kind, deck="Podcast", n_sentences=8)
    body = wait_done(c, job_id)
    assert body["deck"] == "podcast" and body["n_sentences"] == 8  # el alias se guarda en minusculas

    r = c.get(f"/jobs/{job_id}/prompt", headers=HEADERS)
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/plain")
    text = r.text
    assert text.startswith("Voy a pegarte la transcripción de un video en inglés.")
    assert "Mazo: podcast" in text and "@deck: podcast" in text and "Cantidad: hasta 8 oraciones." in text
    assert text.rstrip().endswith("Transcripción:\nHello {{DECK}} there.\nThe bank approved my loan.")  # la transcripcion no se toca
    assert "\r" not in text and "{{N}}" not in text and "{{TEXT}}" not in text


@pytest.mark.parametrize("kind", ["inbox", "link"])
def test_prompt_defaults_to_aula_and_10(make_client, kind):
    c = make_client()
    job_id = submit(c, kind)
    wait_done(c, job_id)
    text = c.get(f"/jobs/{job_id}/prompt", headers=HEADERS).text
    assert "Mazo: aula" in text and "Cantidad: hasta 10 oraciones." in text


@pytest.mark.parametrize("kind", ["inbox", "link"])
@pytest.mark.parametrize(("extra", "esperado"), [({"client_ref": "a014"}, 100), ({"client_ref": "a014", "n_sentences": 8}, 8)])
def test_prompt_of_a_client_asks_up_to_100_unless_a_count_is_given(make_client, kind, extra, esperado):
    c = make_client()
    job_id = submit(c, kind, **extra)
    wait_done(c, job_id)
    text = c.get(f"/jobs/{job_id}/prompt", headers=HEADERS).text
    assert f"Cantidad: hasta {esperado} oraciones." in text


def test_prompt_template_and_the_copy_to_paste_by_hand_are_the_same():
    raiz = Path(__file__).resolve().parents[1]
    manual = (raiz / "prompts" / "generar_oraciones.md").read_text(encoding="utf-8")
    bloque = manual.split("\n```\n")[1]
    assert bloque == build_prompt("blogs", 100, "PEGA AQUÍ EL TEXTO").rstrip("\n")


@pytest.mark.parametrize("kind", ["inbox", "link"])
@pytest.mark.parametrize("payload", [{"deck": "auls"}, {"deck": "mazo malo!"}, {"n_sentences": 0}, {"n_sentences": 301},
                                     {"n_sentences": "diez"}])
def test_bad_deck_or_count_is_422_and_creates_nothing(make_client, tmp_path, kind, payload):
    c = make_client()
    body = {"file_name": "clase.mp3"} if kind == "inbox" else {"url": LINK}
    url = "/jobs/transcribir-inbox" if kind == "inbox" else "/jobs/descargar"
    r = c.post(url, json={**body, **payload}, headers=HEADERS)
    assert r.status_code == 422, r.text
    assert list((tmp_path / "jobs").iterdir()) == []


def test_an_unknown_deck_lists_the_valid_ones(make_client):
    r = make_client().post("/jobs/descargar", json={"url": LINK, "deck": "auls"}, headers=HEADERS)
    assert r.status_code == 422 and "Mazo desconocido 'auls'" in r.json()["detail"] and "aula" in r.json()["detail"]


def test_prompt_requires_the_api_key(make_client):
    c = make_client()
    job_id = submit(c, "link")
    wait_done(c, job_id)
    assert c.get(f"/jobs/{job_id}/prompt").status_code == 401
    assert c.get(f"/jobs/{job_id}/prompt", headers={"X-API-Key": "otra"}).status_code == 401


def test_prompt_of_an_unknown_job_is_404(make_client):
    assert make_client().get("/jobs/job_aaaaaaaaaaaa/prompt", headers=HEADERS).status_code == 404


def test_prompt_of_a_job_that_has_not_finished_is_409(make_client):
    c = make_client(start_worker=False)  # se queda en cola
    job_id = submit(c, "link")
    r = c.get(f"/jobs/{job_id}/prompt", headers=HEADERS)
    assert r.status_code == 409 and "queued" in r.json()["detail"]


def test_prompt_of_an_armar_job_is_409(make_client):
    c = make_client()
    r = c.post("/jobs/armar", json={"sentences": "@deck: aula\nHello there. | Hola.\n"}, headers=HEADERS)
    assert r.status_code == 202
    job_id = r.json()["job_id"]
    wait_done(c, job_id)
    r = c.get(f"/jobs/{job_id}/prompt", headers=HEADERS)
    assert r.status_code == 409 and "solo existe para transcripciones" in r.json()["detail"]
