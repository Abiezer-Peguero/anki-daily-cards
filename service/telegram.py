"""Lectura de los mensajes del operador desde Telegram (getUpdates), para el endpoint POST /telegram/recibir.

Reglas (decisiones D4-1 a D4-3 de la etapa 4 del bot):
  - El token vive en .env (TELEGRAM_BOT_TOKEN) y no sale del servicio: ni en respuestas, ni en logs, ni en errores.
  - Solo cuentan los mensajes de TEXTO del chat privado del operador (TELEGRAM_OPERATOR_CHAT_ID). Todo lo demas se
    descarta en silencio, pero se confirma para que no se acumule en Telegram.
  - Se entrega UN mensaje por llamada y se confirma ANTES de devolverlo (como mucho una vez): si algo falla despues,
    el operador reenvia el nombre y no se transcribe dos veces. Los mensajes posteriores quedan para la siguiente llamada.
"""
from __future__ import annotations

import logging
import threading
from dataclasses import dataclass

import httpx

log = logging.getLogger("anki.service")

# httpx escribe en INFO la URL completa de cada peticion, y la de Telegram lleva el token: se silencia aqui.
for _noisy in ("httpx", "httpcore"):
    logging.getLogger(_noisy).setLevel(logging.WARNING)

API_BASE = "https://api.telegram.org"
TIMEOUT_S = 15.0
LIMIT = 100  # actualizaciones que se piden por llamada (el valor por defecto de Telegram)


class TelegramError(Exception):
    """Fallo al hablar con Telegram. Su mensaje nunca lleva el token."""


class TelegramClient:
    def __init__(self, token: str, *, base_url: str = API_BASE, transport: httpx.BaseTransport | None = None) -> None:
        self._token = token
        self._http = httpx.Client(base_url=base_url, timeout=TIMEOUT_S, transport=transport)

    def close(self) -> None:
        self._http.close()

    def _clean(self, text: str) -> str:
        return text.replace(self._token, "<token>")

    def get_updates(self, offset: int | None = None, limit: int = LIMIT) -> list[dict]:
        """getUpdates sin espera. Llamarlo con offset=N confirma todas las actualizaciones con update_id menor que N."""
        params: dict[str, int] = {"limit": limit, "timeout": 0}
        if offset is not None:
            params["offset"] = offset
        try:
            response = self._http.get(f"/bot{self._token}/getUpdates", params=params)
        except httpx.HTTPError as exc:
            # No se usa str(exc): podria traer la URL, y la URL lleva el token.
            raise TelegramError(f"No se pudo conectar con Telegram ({type(exc).__name__}).") from None
        try:
            body = response.json()
        except ValueError:
            raise TelegramError(f"Telegram respondio algo que no es JSON (HTTP {response.status_code}).") from None
        if response.status_code != 200 or not isinstance(body, dict) or body.get("ok") is not True:
            description = body.get("description") if isinstance(body, dict) else None
            raise TelegramError(self._clean(
                f"Telegram rechazo la peticion (HTTP {response.status_code}): {description or 'sin detalle'}."))
        result = body.get("result")
        if not isinstance(result, list):
            raise TelegramError("Telegram respondio sin la lista de mensajes.")
        return [u for u in result if isinstance(u, dict) and isinstance(u.get("update_id"), int)]


@dataclass(frozen=True)
class Inbox:
    messages: list[dict]  # a lo sumo un mensaje del operador
    ignored: int          # actualizaciones descartadas (otros chats, sin texto...) que se confirmaron por el camino


def _operator_text(update: dict, operator_chat_id: int) -> dict | None:
    """El mensaje de texto del operador dentro de la actualizacion, o None si no lo es."""
    msg = update.get("message")
    if not isinstance(msg, dict):
        return None
    chat, sender, text = msg.get("chat"), msg.get("from"), msg.get("text")
    if not (isinstance(chat, dict) and isinstance(sender, dict) and isinstance(text, str)):
        return None
    if chat.get("type") != "private" or chat.get("id") != operator_chat_id or sender.get("id") != operator_chat_id:
        return None
    text = text.strip()
    if not text:
        return None
    date = msg.get("date")
    return {"update_id": update["update_id"], "chat_id": operator_chat_id, "text": text,
            "date": date if isinstance(date, int) else None}


_lock = threading.Lock()  # dos llamadas a la vez podrian entregar el mismo mensaje dos veces


def receive_next(client: TelegramClient, operator_chat_id: int) -> Inbox:
    """Devuelve el siguiente mensaje de texto del operador y lo confirma antes de devolverlo."""
    with _lock:
        updates = sorted(client.get_updates(), key=lambda u: u["update_id"])
        ignored = 0
        for update in updates:
            found = _operator_text(update, operator_chat_id)
            if found:
                client.get_updates(offset=update["update_id"] + 1, limit=1)  # confirma hasta este mensaje
                log.info("Telegram: mensaje %s entregado (%d descartados antes).", update["update_id"], ignored)
                return Inbox([found], ignored)
            ignored += 1
        if updates:
            client.get_updates(offset=updates[-1]["update_id"] + 1, limit=1)  # confirma lo descartado
            log.info("Telegram: %d actualizaciones descartadas.", ignored)
        return Inbox([], ignored)
