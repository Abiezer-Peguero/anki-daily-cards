"""Pruebas de la etapa 5a en la API: GET /jobs/pendientes, source_name, source_job y el `match` de los documentos
que llegan por POST /telegram/recibir. Sin red, sin GPU (Telegram falso, trabajos creados a mano en el store)."""
import pytest
from fastapi.testclient import TestClient

from service import telegram
from service.jobs import FAILED, SUCCEEDED, JobStore
from service.main import create_app

KEY = "clave-de-prueba"
HEADERS = {"X-API-Key": KEY}
TOKEN = "123456:SECRETO-DEL-BOT"
OP = 1000
SENTENCES = "@deck: podcast\nI would like a loan. | Quisiera un préstamo.\n"


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("SERVICE_API_KEY", KEY)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("TELEGRAM_OPERATOR_CHAT_ID", str(OP))
    monkeypatch.setenv("INBOX_DIR", str(tmp_path / "inbox"))


class FakeTelegram:
    """Un Telegram falso: entrega las actualizaciones una vez, y los archivos que se le indiquen."""

    def __init__(self, updates=(), files=None):
        self.updates, self.files = list(updates), files or {}

    def get_updates(self, offset=None, limit=100):
        return list(self.updates) if offset is None else []

    def get_file(self, file_id):
        return {"file_path": f"documents/{file_id}.txt"}

    def download_file(self, file_path, max_bytes):
        return self.files[file_path.split("/")[-1].removesuffix(".txt")]

    def close(self):
        pass


def doc_update(update_id, file_name, caption=None, file_id="F1"):
    document = {"file_id": file_id, "mime_type": "text/plain"}
    if file_name:
        document["file_name"] = file_name
    msg = {"message_id": update_id, "from": {"id": OP}, "date": 1700000000, "chat": {"id": OP, "type": "private"},
           "document": document}
    if caption:
        msg["caption"] = caption
    return {"update_id": update_id, "message": msg}


@pytest.fixture
def store(tmp_path):
    return JobStore(tmp_path / "jobs")


@pytest.fixture
def make_api(store):
    clients = []

    def factory(fake=None, start_worker=False):
        app = create_app(store=store, runners={}, start_worker=start_worker,
                         telegram_client=(lambda token: fake) if fake else None)
        client = TestClient(app)
        client.__enter__()
        clients.append(client)
        return client

    yield factory
    for client in clients:
        client.__exit__(None, None, None)


def transcription(store, name, client="prueba01", when="2026-12-09T10:00:00+00:00", status=SUCCEEDED):
    job = store.create("transcribir", client_ref=client, language="en", source_name=name)
    store.update(job.job_id, status=status, finished_at=when)
    return job


# ------------------------------------------------------------------ GET /jobs/pendientes
def test_pendientes_requires_the_api_key(make_api):
    c = make_api()
    assert c.get("/jobs/pendientes").status_code == 401
    assert c.get("/jobs/pendientes", headers={"X-API-Key": "otra"}).status_code == 401


def test_pendientes_is_not_swallowed_by_the_job_id_route(make_api):
    r = make_api().get("/jobs/pendientes", headers=HEADERS)
    assert r.status_code == 200 and r.json() == {"count": 0, "pending": []}


def test_pendientes_lists_finished_transcriptions_newest_first(make_api, store):
    old = transcription(store, "a014__uno.mp3", client="a014", when="2026-12-01T10:00:00+00:00")
    new = transcription(store, "b002__dos.mp3", client="b002", when="2026-12-05T10:00:00+00:00")
    transcription(store, "c003__rota.mp3", status=FAILED)
    store.create("transcribir", client_ref="viejo")  # sin nombre guardado (como los de antes de 5a) y sin terminar
    body = make_api().get("/jobs/pendientes", headers=HEADERS).json()
    assert body["count"] == 2
    assert body["pending"] == [
        {"job_id": new.job_id, "source_name": "b002__dos.mp3", "client_ref": "b002", "language": "en",
         "finished_at": "2026-12-05T10:00:00+00:00"},
        {"job_id": old.job_id, "source_name": "a014__uno.mp3", "client_ref": "a014", "language": "en",
         "finished_at": "2026-12-01T10:00:00+00:00"}]


def test_a_very_old_transcription_is_still_pending(make_api, store):
    transcription(store, "a014__tema.mp3", when="2020-01-01T00:00:00+00:00")
    assert make_api().get("/jobs/pendientes", headers=HEADERS).json()["count"] == 1


def test_a_finished_armar_takes_its_transcription_off_the_list_but_a_failed_one_does_not(make_api, store):
    t1, t2 = transcription(store, "a014__uno.mp3"), transcription(store, "a014__dos.mp3")
    done = store.create("armar", source_job=t1.job_id)
    store.update(done.job_id, status=SUCCEEDED)
    broken = store.create("armar", source_job=t2.job_id)
    store.update(broken.job_id, status=FAILED)
    names = [p["source_name"] for p in make_api().get("/jobs/pendientes", headers=HEADERS).json()["pending"]]
    assert names == ["a014__dos.mp3"]


def test_the_same_content_transcribed_three_times_leaves_the_list_when_one_is_armed(make_api, store):
    for minute in (16, 17, 18):
        transcription(store, "prueba01__bank-loan.mp3", when=f"2026-12-12T00:{minute}:00+00:00")
    c = make_api()
    assert c.get("/jobs/pendientes", headers=HEADERS).json()["count"] == 3
    newest = c.get("/jobs/pendientes", headers=HEADERS).json()["pending"][0]["job_id"]
    r = c.post("/jobs/armar", headers=HEADERS, json={"sentences": SENTENCES, "client_ref": "prueba01", "source_job": newest})
    assert r.status_code == 202
    assert c.get("/jobs/pendientes", headers=HEADERS).json() == {"count": 0, "pending": []}


# ------------------------------------------------------------------ source_name al transcribir
def test_transcribing_by_name_saves_the_audio_name(make_api, store, tmp_path):
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    (inbox / "prueba01__bank-loan.mp3").write_bytes(b"AUDIO")
    r = make_api().post("/jobs/transcribir-inbox", headers=HEADERS,
                        json={"file_name": "prueba01__bank-loan.mp3", "client_ref": "prueba01"})
    assert r.status_code == 202
    job_id = r.json()["job_id"]
    assert store.get(job_id).source_name == "prueba01__bank-loan.mp3"
    assert make_api().get(f"/jobs/{job_id}", headers=HEADERS).json()["source_name"] == "prueba01__bank-loan.mp3"


def test_an_uploaded_audio_saves_only_its_file_name(make_api, store):
    r = make_api().post("/jobs/transcribir", headers=HEADERS,
                        files={"file": ("C:\\clases\\a014__tema.mp3", b"AUDIO", "audio/mpeg")})
    assert r.status_code == 202
    assert store.get(r.json()["job_id"]).source_name == "a014__tema.mp3"


# ------------------------------------------------------------------ source_job al armar
def test_armar_with_a_valid_source_job_saves_it_and_consumes_the_transcription(make_api, store):
    t = transcription(store, "prueba01__bank-loan.mp3")
    c = make_api()
    r = c.post("/jobs/armar", headers=HEADERS, json={"sentences": SENTENCES, "client_ref": "prueba01",
                                                     "source_job": t.job_id})
    assert r.status_code == 202
    job_id = r.json()["job_id"]
    assert c.get(f"/jobs/{job_id}", headers=HEADERS).json()["source_job"] == t.job_id
    assert c.get("/jobs/pendientes", headers=HEADERS).json()["count"] == 0  # en cola ya cuenta como usada


@pytest.mark.parametrize("bad", ["job_aaaaaaaaaaaa", "job_123", "../x", "otra cosa"])
def test_armar_with_an_unknown_or_malformed_source_job_is_422_and_creates_no_job(make_api, store, bad):
    r = make_api().post("/jobs/armar", headers=HEADERS, json={"sentences": SENTENCES, "source_job": bad})
    assert r.status_code == 422 and store.all_jobs() == []


def test_armar_with_a_source_job_that_is_not_a_transcription_is_422(make_api, store):
    other = store.create("armar")
    before = len(store.all_jobs())
    r = make_api().post("/jobs/armar", headers=HEADERS, json={"sentences": SENTENCES, "source_job": other.job_id})
    assert r.status_code == 422 and "transcripcion" in r.json()["detail"] and len(store.all_jobs()) == before


def test_armar_without_source_job_still_works(make_api):
    assert make_api().post("/jobs/armar", headers=HEADERS, json={"sentences": SENTENCES}).status_code == 202


# ------------------------------------------------------------------ POST /telegram/recibir: el match de los documentos
def test_a_document_gets_its_client_and_transcription_by_file_name(make_api, store):
    t = transcription(store, "prueba01__bank-loan.mp3", client="prueba01")
    fake = FakeTelegram([doc_update(7, "prueba01__bank-loan.txt")], {"F1": SENTENCES.encode("utf-8")})
    body = make_api(fake).post("/telegram/recibir", headers=HEADERS).json()
    message = body["messages"][0]
    assert message["kind"] == "document" and message["text"] == SENTENCES and message["problem"] is None
    assert message["file_name"] == "prueba01__bank-loan.txt"
    assert message["match"] == {"status": "name", "client_ref": "prueba01", "source_job": t.job_id,
                                "already_armed": False, "candidates": []}


def test_a_document_with_several_pending_and_no_hint_is_ambiguous(make_api, store):
    transcription(store, "a014__uno.mp3", client="a014")
    transcription(store, "b002__dos.mp3", client="b002")
    fake = FakeTelegram([doc_update(7, "oraciones.txt")], {"F1": SENTENCES.encode("utf-8")})
    match = make_api(fake).post("/telegram/recibir", headers=HEADERS).json()["messages"][0]["match"]
    assert match["status"] == "ambiguous" and sorted(match["candidates"]) == ["a014__uno.mp3", "b002__dos.mp3"]
    assert match["client_ref"] is None and match["source_job"] is None


def test_a_document_with_no_pending_at_all_arms_without_a_client(make_api):
    fake = FakeTelegram([doc_update(7, "oraciones.txt")], {"F1": SENTENCES.encode("utf-8")})
    match = make_api(fake).post("/telegram/recibir", headers=HEADERS).json()["messages"][0]["match"]
    assert match["status"] == "none" and match["client_ref"] is None


def test_the_caption_is_used_as_the_client(make_api, store):
    t = transcription(store, "a014__uno.mp3", client="a014")
    transcription(store, "b002__dos.mp3", client="b002")
    fake = FakeTelegram([doc_update(7, "oraciones.txt", caption="a014")], {"F1": SENTENCES.encode("utf-8")})
    match = make_api(fake).post("/telegram/recibir", headers=HEADERS).json()["messages"][0]["match"]
    assert (match["status"], match["client_ref"], match["source_job"]) == ("caption", "a014", t.job_id)


def test_a_text_message_has_no_match(make_api, store):
    transcription(store, "a014__uno.mp3")
    text = {"update_id": 3, "message": {"message_id": 3, "from": {"id": OP}, "date": 1700000000,
                                        "chat": {"id": OP, "type": "private"}, "text": "a014__uno.mp3 podcast 8"}}
    message = make_api(FakeTelegram([text])).post("/telegram/recibir", headers=HEADERS).json()["messages"][0]
    assert message["kind"] == "text" and message["match"] is None and message["problem"] is None
    assert message["file_name"] is None and message["caption"] is None


def test_a_document_with_a_problem_is_delivered_with_the_reason_and_no_match(make_api, store):
    transcription(store, "a014__uno.mp3")
    fake = FakeTelegram([doc_update(7, "oraciones.pdf")])
    message = make_api(fake).post("/telegram/recibir", headers=HEADERS).json()["messages"][0]
    assert message["kind"] == "document" and message["text"] == "" and ".txt" in message["problem"]
    assert message["match"] is None


def test_a_network_failure_downloading_the_document_is_502_without_the_token(make_api):
    class Failing(FakeTelegram):
        def download_file(self, file_path, max_bytes):
            raise telegram.TelegramError("No se pudo descargar el archivo de Telegram (ReadTimeout).")

    r = make_api(Failing([doc_update(7, "a014__uno.txt")])).post("/telegram/recibir", headers=HEADERS)
    assert r.status_code == 502 and "ReadTimeout" in r.json()["detail"] and "SECRETO" not in r.text


# ------------------------------------------------------------------ la cadena completa de 5a
def test_chain_transcription_then_document_then_armar_leaves_nothing_pending(make_api, store):
    t = transcription(store, "prueba01__bank-loan.mp3", client="prueba01")
    c = make_api(FakeTelegram([doc_update(7, "prueba01__bank-loan.txt")], {"F1": SENTENCES.encode("utf-8")}))
    assert c.get("/jobs/pendientes", headers=HEADERS).json()["count"] == 1
    message = c.post("/telegram/recibir", headers=HEADERS).json()["messages"][0]
    match = message["match"]
    r = c.post("/jobs/armar", headers=HEADERS, json={"sentences": message["text"], "client_ref": match["client_ref"],
                                                     "source_job": match["source_job"]})
    assert r.status_code == 202
    assert c.get("/jobs/pendientes", headers=HEADERS).json()["count"] == 0
    assert store.get(r.json()["job_id"]).source_job == t.job_id
