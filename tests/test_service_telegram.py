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
    assert inbox.messages == [{"update_id": 9, "chat_id": OP, "text": "a.mp3", "date": 1700000123}]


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
    assert r.json() == {"chat_id": OP, "messages": [{"update_id": 2, "chat_id": OP, "text": "prueba01__bank-loan.mp3",
                                                     "date": 1700000000}], "ignored": 1}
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
