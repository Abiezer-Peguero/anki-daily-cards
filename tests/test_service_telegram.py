"""Pruebas de la lectura de Telegram (POST /telegram/recibir): sin red, con un Telegram falso."""
import logging

import httpx
import pytest
from fastapi.testclient import TestClient

from service import telegram
from service.jobs import JobStore
from service.main import create_app

KEY = "clave-de-prueba"
HEADERS = {"X-API-Key": KEY}
TOKEN = "123456:SECRETO-DEL-BOT"
OP = 1000  # ID del chat del operador en estas pruebas


def upd(update_id, text="prueba01__bank-loan.mp3", chat=OP, sender=None, chat_type="private", date=1700000000):
    msg = {"message_id": update_id, "from": {"id": chat if sender is None else sender}, "date": date,
           "chat": {"id": chat, "type": chat_type}}
    if text is not None:
        msg["text"] = text
    return {"update_id": update_id, "message": msg}


class FakeClient:
    """Imita a TelegramClient: sin offset devuelve lo pendiente; con offset (confirmar) no devuelve nada."""

    def __init__(self, updates=(), error=None):
        self.updates, self.error = list(updates), error
        self.calls, self.closed = [], False

    def get_updates(self, offset=None, limit=100):
        self.calls.append((offset, limit))
        if self.error:
            raise self.error
        return list(self.updates) if offset is None else []

    def close(self):
        self.closed = True


# ------------------------------------------------------------------ receive_next (la logica)
def test_delivers_the_first_operator_text_and_confirms_up_to_it():
    fake = FakeClient([upd(5, "uno.mp3"), upd(6, "dos.mp3")])
    inbox = telegram.receive_next(fake, OP)
    assert [m["text"] for m in inbox.messages] == ["uno.mp3"] and inbox.ignored == 0
    assert fake.calls == [(None, 100), (6, 1)]  # confirma el 5 (offset 6); el 6 queda pendiente


def test_discards_other_chats_and_non_text_but_confirms_them():
    fake = FakeClient([upd(1, chat=999), upd(2, text=None), upd(3, chat_type="group"), upd(4, sender=77), upd(5, "a.mp3")])
    inbox = telegram.receive_next(fake, OP)
    assert inbox.messages[0]["update_id"] == 5 and inbox.ignored == 4
    assert fake.calls[-1] == (6, 1)


def test_message_fields_and_text_is_stripped():
    inbox = telegram.receive_next(FakeClient([upd(9, "  a.mp3 \n", date=1700000123)]), OP)
    assert inbox.messages == [{"update_id": 9, "chat_id": OP, "kind": "text", "text": "a.mp3", "date": 1700000123,
                               "message_id": 9, "file_name": None, "caption": None, "problem": None}]


def test_nothing_from_the_operator_returns_empty_and_confirms_everything():
    fake = FakeClient([upd(1, chat=999), upd(2, text="   ")])
    inbox = telegram.receive_next(fake, OP)
    assert inbox.messages == [] and inbox.ignored == 2
    assert fake.calls == [(None, 100), (3, 1)]


def test_no_updates_means_no_confirmation_call():
    fake = FakeClient([])
    inbox = telegram.receive_next(fake, OP)
    assert inbox.messages == [] and inbox.ignored == 0 and fake.calls == [(None, 100)]


def test_updates_are_processed_in_update_id_order():
    inbox = telegram.receive_next(FakeClient([upd(8, "segundo.mp3"), upd(7, "primero.mp3")]), OP)
    assert inbox.messages[0]["text"] == "primero.mp3"


# ------------------------------------------------------------------ TelegramClient (HTTP, con transporte falso)
def make_client(handler):
    return telegram.TelegramClient(TOKEN, transport=httpx.MockTransport(handler))


def test_get_updates_puts_the_token_in_the_path_and_keeps_only_valid_updates():
    seen = {}

    def handler(request):
        seen["path"], seen["query"] = request.url.path, dict(request.url.params)
        return httpx.Response(200, json={"ok": True, "result": [{"update_id": 5}, "basura", {"sin": "id"}]})

    assert make_client(handler).get_updates(offset=7, limit=1) == [{"update_id": 5}]
    assert seen["path"] == f"/bot{TOKEN}/getUpdates"
    assert seen["query"] == {"limit": "1", "timeout": "0", "offset": "7"}


def test_the_token_never_reaches_the_logs(caplog):
    caplog.set_level(logging.DEBUG)  # httpx escribiria la URL completa en INFO si no estuviera silenciado
    make_client(lambda request: httpx.Response(200, json={"ok": True, "result": []})).get_updates()
    assert "SECRETO" not in caplog.text


def test_telegram_refusal_is_reported_without_the_token():
    body = {"ok": False, "error_code": 409, "description": f"Conflict: webhook is active ({TOKEN})"}
    with pytest.raises(telegram.TelegramError) as exc:
        make_client(lambda request: httpx.Response(409, json=body)).get_updates()
    assert "webhook" in str(exc.value) and "SECRETO" not in str(exc.value)


def test_connection_error_is_reported_without_the_token():
    def handler(request):
        raise httpx.ConnectError(f"fallo en {request.url}", request=request)

    with pytest.raises(telegram.TelegramError) as exc:
        make_client(handler).get_updates()
    assert "ConnectError" in str(exc.value) and "SECRETO" not in str(exc.value)


def test_non_json_and_malformed_answers_are_errors():
    with pytest.raises(telegram.TelegramError, match="no es JSON"):
        make_client(lambda request: httpx.Response(502, text="<html>")).get_updates()
    with pytest.raises(telegram.TelegramError, match="sin la lista"):
        make_client(lambda request: httpx.Response(200, json={"ok": True, "result": "x"})).get_updates()


# ------------------------------------------------------------------ el endpoint
@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setenv("SERVICE_API_KEY", KEY)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("TELEGRAM_OPERATOR_CHAT_ID", str(OP))


@pytest.fixture
def make_api(tmp_path):
    clients = []

    def factory(fake):
        app = create_app(store=JobStore(tmp_path / "jobs"), runners={}, start_worker=False,
                         telegram_client=lambda token: fake)
        client = TestClient(app)
        client.__enter__()
        clients.append(client)
        return client

    yield factory
    for client in clients:
        client.__exit__(None, None, None)


def test_endpoint_requires_the_api_key(make_api):
    assert make_api(FakeClient()).post("/telegram/recibir").status_code == 401


@pytest.mark.parametrize("name, value", [("TELEGRAM_BOT_TOKEN", ""), ("TELEGRAM_OPERATOR_CHAT_ID", ""),
                                         ("TELEGRAM_OPERATOR_CHAT_ID", "abc")])
def test_endpoint_is_503_when_telegram_is_not_configured(make_api, monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    fake = FakeClient()
    r = make_api(fake).post("/telegram/recibir", headers=HEADERS)
    assert r.status_code == 503 and fake.calls == []
    assert "SECRETO" not in r.text and "abc" not in r.text


def test_endpoint_returns_the_next_operator_message(make_api):
    fake = FakeClient([upd(1, chat=999), upd(2, "prueba01__bank-loan.mp3"), upd(3, "otro.mp3")])
    r = make_api(fake).post("/telegram/recibir", headers=HEADERS)
    assert r.status_code == 200
    assert r.json() == {"chat_id": OP, "messages": [{"update_id": 2, "chat_id": OP, "kind": "text",
                                                     "text": "prueba01__bank-loan.mp3", "date": 1700000000,
                                                     "message_id": 2, "file_name": None, "caption": None, "problem": None,
                                                     "match": None}], "ignored": 1}
    assert fake.calls == [(None, 100), (3, 1)] and fake.closed


def test_endpoint_with_nothing_new_returns_an_empty_list(make_api):
    r = make_api(FakeClient()).post("/telegram/recibir", headers=HEADERS)
    # El chat_id llega aunque no haya mensajes: n8n lo necesita para avisarle al operador que no hay peticiones.
    assert r.status_code == 200 and r.json() == {"chat_id": OP, "messages": [], "ignored": 0}


def test_endpoint_is_502_and_hides_the_token_when_telegram_fails(make_api):
    fake = FakeClient(error=telegram.TelegramError("Telegram rechazo la peticion (HTTP 401): Unauthorized."))
    r = make_api(fake).post("/telegram/recibir", headers=HEADERS)
    assert r.status_code == 502 and "Unauthorized" in r.json()["detail"] and "SECRETO" not in r.text
    assert fake.closed


# ====================================================================== 5a: documentos .txt (D5-3)
def doc_upd(update_id, file_name="prueba01__bank-loan.txt", caption=None, file_id="F1", file_size=None,
            mime="text/plain", chat=OP, with_text=None):
    document = {"file_id": file_id, "file_unique_id": "u" + file_id, "mime_type": mime}
    if file_name is not None:
        document["file_name"] = file_name
    if file_size is not None:
        document["file_size"] = file_size
    msg = {"message_id": update_id, "from": {"id": chat}, "date": 1700000000,
           "chat": {"id": chat, "type": "private"}, "document": document}
    if caption is not None:
        msg["caption"] = caption
    if with_text is not None:
        msg["text"] = with_text
    return {"update_id": update_id, "message": msg}


class FakeDocClient(FakeClient):
    """Como FakeClient, y ademas entrega archivos: files = {file_id: bytes | excepcion a lanzar}."""

    def __init__(self, updates=(), files=None, download_error=None):
        super().__init__(updates)
        self.files, self.download_error = files or {}, download_error
        self.events = []

    def get_updates(self, offset=None, limit=100):
        self.events.append("confirm" if offset is not None else "read")
        return super().get_updates(offset, limit)

    def get_file(self, file_id):
        self.events.append(f"get_file:{file_id}")
        entry = self.files[file_id]
        if isinstance(entry, Exception):
            raise entry
        return {"file_id": file_id, "file_path": f"documents/{file_id}.txt", "file_size": len(entry)}

    def download_file(self, file_path, max_bytes):
        self.events.append(f"download:{file_path}")
        if self.download_error:
            raise self.download_error
        data = self.files[file_path.split("/")[-1].removesuffix(".txt")]
        if len(data) > max_bytes:
            raise telegram.TelegramProblem("El archivo pesa mas del maximo.")
        return data


SENTENCES = "@deck: podcast\nI would like a loan. | Quisiera un préstamo.\n".encode("utf-8")


def test_a_txt_document_is_downloaded_and_confirmed_afterwards():
    fake = FakeDocClient([doc_upd(5, caption="a014")], {"F1": SENTENCES})
    inbox = telegram.receive_next(fake, OP)
    assert inbox.messages == [{"update_id": 5, "chat_id": OP, "kind": "document", "text": SENTENCES.decode("utf-8"),
                               "date": 1700000000, "message_id": 5, "file_name": "prueba01__bank-loan.txt",
                               "caption": "a014", "problem": None}]
    # primero se baja, DESPUES se confirma (D5-3)
    assert fake.events == ["read", "get_file:F1", "download:documents/F1.txt", "confirm"]


def test_a_utf8_bom_from_windows_is_removed():
    fake = FakeDocClient([doc_upd(5)], {"F1": b"\xef\xbb\xbf" + SENTENCES})
    assert telegram.receive_next(fake, OP).messages[0]["text"] == SENTENCES.decode("utf-8")


def test_a_document_without_a_name_is_accepted_only_if_it_is_plain_text():
    ok = telegram.receive_next(FakeDocClient([doc_upd(5, file_name=None)], {"F1": SENTENCES}), OP).messages[0]
    assert ok["problem"] is None and ok["file_name"] is None and ok["text"]
    fake = FakeDocClient([doc_upd(6, file_name=None, mime="application/pdf")], {"F1": SENTENCES})
    bad = telegram.receive_next(fake, OP).messages[0]
    assert "texto plano" in bad["problem"] and bad["text"] == ""
    assert fake.events == ["read", "confirm"]  # no se bajo nada


def test_a_document_that_is_not_txt_is_a_permanent_problem_and_is_not_downloaded():
    fake = FakeDocClient([doc_upd(5, file_name="oraciones.pdf", mime="application/pdf")], {"F1": SENTENCES})
    message = telegram.receive_next(fake, OP).messages[0]
    assert message["kind"] == "document" and message["text"] == ""
    assert ".txt" in message["problem"] and "oraciones.pdf" in message["problem"]
    assert fake.events == ["read", "confirm"]  # se confirma: no se queda atascado


def test_the_txt_extension_is_checked_without_regard_to_case():
    fake = FakeDocClient([doc_upd(5, file_name="ORACIONES.TXT")], {"F1": SENTENCES})
    assert telegram.receive_next(fake, OP).messages[0]["problem"] is None


def test_a_declared_size_over_the_limit_is_rejected_before_downloading():
    fake = FakeDocClient([doc_upd(5, file_size=3 * 1024 * 1024)], {"F1": SENTENCES})
    message = telegram.receive_next(fake, OP).messages[0]
    assert "3.0 MB" in message["problem"] and "2.0 MB" in message["problem"]
    assert fake.events == ["read", "confirm"]


def test_the_size_limit_can_be_changed_and_is_enforced_while_downloading():
    fake = FakeDocClient([doc_upd(5)], {"F1": b"x" * 100})  # sin file_size declarado
    message = telegram.receive_next(fake, OP, max_document_bytes=50).messages[0]
    assert message["problem"] and message["text"] == ""
    assert fake.events[-1] == "confirm"


def test_a_file_telegram_refuses_to_give_is_a_permanent_problem():
    refusal = telegram.TelegramProblem("Telegram rechazo la peticion (HTTP 400): Bad Request: file is too big.")
    fake = FakeDocClient([doc_upd(5)], {"F1": refusal})
    message = telegram.receive_next(fake, OP).messages[0]
    assert "file is too big" in message["problem"]
    assert fake.events == ["read", "get_file:F1", "confirm"]


@pytest.mark.parametrize("data, why", [(b"\xff\xfe\x00bad", "UTF-8"), (b"   \n \n", "vacio")])
def test_a_file_that_is_not_utf8_or_is_empty_is_a_permanent_problem(data, why):
    message = telegram.receive_next(FakeDocClient([doc_upd(5)], {"F1": data}), OP).messages[0]
    assert why in message["problem"] and message["text"] == ""


def test_a_network_failure_does_not_confirm_the_document_so_it_is_retried():
    fake = FakeDocClient([doc_upd(5)], {"F1": telegram.TelegramError("No se pudo conectar con Telegram (ReadTimeout).")})
    with pytest.raises(telegram.TelegramError):
        telegram.receive_next(fake, OP)
    assert fake.events == ["read", "get_file:F1"]  # nunca se confirmo
    # la siguiente llamada lo entrega completo
    retry = FakeDocClient([doc_upd(5)], {"F1": SENTENCES})
    assert telegram.receive_next(retry, OP).messages[0]["text"]


def test_a_failure_during_the_download_does_not_confirm_either():
    fake = FakeDocClient([doc_upd(5)], {"F1": SENTENCES},
                         download_error=telegram.TelegramError("Telegram rechazo la descarga (HTTP 502).", 502))
    with pytest.raises(telegram.TelegramError):
        telegram.receive_next(fake, OP)
    assert "confirm" not in fake.events


def test_documents_and_text_keep_their_order_and_one_is_delivered_per_call():
    fake = FakeDocClient([upd(4, "a.mp3"), doc_upd(5), upd(6, "b.mp3")], {"F1": SENTENCES})
    assert telegram.receive_next(fake, OP).messages[0]["text"] == "a.mp3"
    fake2 = FakeDocClient([doc_upd(5), upd(6, "b.mp3")], {"F1": SENTENCES})
    assert telegram.receive_next(fake2, OP).messages[0]["kind"] == "document"
    assert fake2.calls[-1] == (6, 1)  # confirma el documento (5); el texto 6 queda pendiente


def test_a_document_from_another_chat_or_a_group_is_discarded_and_never_downloaded():
    from_group = doc_upd(2)
    from_group["message"]["chat"]["type"] = "group"
    fake = FakeDocClient([doc_upd(1, chat=999), from_group, upd(3, "a.mp3")], {"F1": SENTENCES})
    inbox = telegram.receive_next(fake, OP)
    assert inbox.messages[0]["update_id"] == 3 and inbox.ignored == 2
    assert not any(e.startswith("get_file") for e in fake.events)


def test_photos_and_stickers_are_still_discarded():
    photo = {"update_id": 1, "message": {"message_id": 1, "from": {"id": OP}, "date": 1, "chat": {"id": OP, "type": "private"},
                                         "photo": [{"file_id": "P"}]}}
    inbox = telegram.receive_next(FakeDocClient([photo]), OP)
    assert inbox.messages == [] and inbox.ignored == 1


def test_a_message_with_text_is_text_even_if_it_also_has_a_document_field():
    fake = FakeDocClient([doc_upd(5, with_text="hola")], {"F1": SENTENCES})
    message = telegram.receive_next(fake, OP).messages[0]
    assert message["kind"] == "text" and message["text"] == "hola"


# ------------------------------------------------------------------ TelegramClient: getFile y descarga (HTTP falso)
def test_get_file_sends_the_file_id_and_returns_the_file_object():
    seen = {}

    def handler(request):
        seen["path"], seen["query"] = request.url.path, dict(request.url.params)
        return httpx.Response(200, json={"ok": True, "result": {"file_id": "F1", "file_path": "documents/file_7.txt"}})

    assert make_client(handler).get_file("F1")["file_path"] == "documents/file_7.txt"
    assert seen["path"] == f"/bot{TOKEN}/getFile" and seen["query"] == {"file_id": "F1"}


def test_get_file_400_is_permanent_and_does_not_leak_the_token():
    body = {"ok": False, "error_code": 400, "description": f"Bad Request: file is too big ({TOKEN})"}
    with pytest.raises(telegram.TelegramProblem) as exc:
        make_client(lambda request: httpx.Response(400, json=body)).get_file("F1")
    assert "too big" in str(exc.value) and "SECRETO" not in str(exc.value)


@pytest.mark.parametrize("status", [401, 429, 500, 502])
def test_get_file_other_failures_are_transient(status):
    body = {"ok": False, "error_code": status, "description": "algo"}
    with pytest.raises(telegram.TelegramError) as exc:
        make_client(lambda request: httpx.Response(status, json=body)).get_file("F1")
    assert not isinstance(exc.value, telegram.TelegramProblem)


def test_get_file_without_the_file_object_is_transient():
    with pytest.raises(telegram.TelegramError, match="sin los datos"):
        make_client(lambda request: httpx.Response(200, json={"ok": True, "result": "x"})).get_file("F1")


def test_download_uses_the_file_url_with_the_token_and_returns_the_bytes():
    seen = {}

    def handler(request):
        seen["path"] = request.url.path
        return httpx.Response(200, content=SENTENCES)

    assert make_client(handler).download_file("documents/file_7.txt", 1000) == SENTENCES
    assert seen["path"] == f"/file/bot{TOKEN}/documents/file_7.txt"


def test_download_over_the_limit_is_permanent():
    with pytest.raises(telegram.TelegramProblem, match="mas de"):
        make_client(lambda request: httpx.Response(200, content=b"x" * 5000)).download_file("d/f.txt", 1000)


def test_download_404_is_permanent_and_5xx_is_transient():
    with pytest.raises(telegram.TelegramProblem):
        make_client(lambda request: httpx.Response(404)).download_file("d/f.txt", 1000)
    with pytest.raises(telegram.TelegramError) as exc:
        make_client(lambda request: httpx.Response(502)).download_file("d/f.txt", 1000)
    assert not isinstance(exc.value, telegram.TelegramProblem)


def test_download_connection_error_is_transient_and_hides_the_token():
    def handler(request):
        raise httpx.ReadTimeout(f"tiempo agotado en {request.url}", request=request)

    with pytest.raises(telegram.TelegramError) as exc:
        make_client(handler).download_file("d/f.txt", 1000)
    assert "ReadTimeout" in str(exc.value) and "SECRETO" not in str(exc.value)


def test_the_token_never_reaches_the_logs_when_downloading(caplog):
    caplog.set_level(logging.DEBUG)
    client = make_client(lambda request: httpx.Response(200, content=SENTENCES)
                         if "/file/" in request.url.path
                         else httpx.Response(200, json={"ok": True, "result": {"file_path": "d/f.txt"}}))
    client.get_file("F1")
    client.download_file("d/f.txt", 1000)
    assert "SECRETO" not in caplog.text


def test_el_mensaje_trae_su_message_id_para_poder_borrarlo(tmp_path):
    """P39: n8n borra el mensaje del operador que lleva una cedula; sin message_id (raro) llega None, nunca falla."""
    assert telegram.receive_next(FakeClient([upd(7, "pago a014 850")]), OP).messages[0]["message_id"] == 7
    sin_id = upd(8, "hoy")
    sin_id["message"].pop("message_id")
    assert telegram.receive_next(FakeClient([sin_id]), OP).messages[0]["message_id"] is None
