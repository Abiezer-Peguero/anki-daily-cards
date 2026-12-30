"""Lectura de los mensajes del operador desde Telegram (getUpdates), para el endpoint POST /telegram/recibir.

Reglas (decisiones D4-1 a D4-3 de la etapa 4 del bot y D5-3 de la etapa 5):
  - El token vive en .env (TELEGRAM_BOT_TOKEN) y no sale del servicio: ni en respuestas, ni en logs, ni en errores.
  - Cuentan los mensajes de TEXTO y los DOCUMENTOS del chat privado del operador (TELEGRAM_OPERATOR_CHAT_ID).
    Todo lo demas se descarta en silencio, pero se confirma para que no se acumule en Telegram.
  - Se entrega UN mensaje por llamada y se confirma ANTES de devolverlo (como mucho una vez): si algo falla despues,
    el operador reenvia el nombre y no se transcribe dos veces. Los mensajes posteriores quedan para la siguiente llamada.
  - Un documento se descarga ANTES de confirmarlo (D5-3, opcion A: lo descarga el servicio). Si falla la red o Telegram
    (TelegramError) no se confirma y se reintenta en la siguiente llamada. Si el problema es permanente (no es .txt,
    pesa demasiado, no es UTF-8, esta vacio, Telegram ya no lo entrega) se confirma y el mensaje lleva `problem`
    para que el bot se lo explique al operador.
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
UPLOAD_TIMEOUT_S = 180.0  # subir un archivo tarda mas que preguntar
LIMIT = 100  # actualizaciones que se piden por llamada (el valor por defecto de Telegram)
MAX_DOCUMENT_BYTES = 2 * 1024 * 1024  # tope del .txt de oraciones (5-defaults). Telegram deja bajar hasta 20 MB a un bot.
MAX_FILE_NAME_CHARS = 200


class TelegramError(Exception):
    """Fallo al hablar con Telegram (red, 5xx, clave...). Su mensaje nunca lleva el token.

    `status` es el codigo HTTP cuando Telegram llego a responder."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class TelegramProblem(Exception):
    """Problema PERMANENTE con un archivo (Telegram no lo entrega, pesa demasiado...). Reintentar no lo arregla."""


class TelegramClient:
    def __init__(self, token: str, *, base_url: str = API_BASE, transport: httpx.BaseTransport | None = None) -> None:
        self._token = token
        self._http = httpx.Client(base_url=base_url, timeout=TIMEOUT_S, transport=transport)

    def close(self) -> None:
        self._http.close()

    def _clean(self, text: str) -> str:
        return text.replace(self._token, "<token>")

    def _get(self, path: str, params: dict | None = None) -> httpx.Response:
        try:
            return self._http.get(path, params=params)
        except httpx.HTTPError as exc:
            # No se usa str(exc): podria traer la URL, y la URL lleva el token.
            raise TelegramError(f"No se pudo conectar con Telegram ({type(exc).__name__}).") from None

    def _body(self, response: httpx.Response) -> dict:
        """El JSON de una respuesta de la Bot API, o TelegramError si no es una respuesta valida."""
        try:
            body = response.json()
        except ValueError:
            raise TelegramError(f"Telegram respondio algo que no es JSON (HTTP {response.status_code}).",
                                response.status_code) from None
        if response.status_code != 200 or not isinstance(body, dict) or body.get("ok") is not True:
            description = body.get("description") if isinstance(body, dict) else None
            raise TelegramError(self._clean(
                f"Telegram rechazo la peticion (HTTP {response.status_code}): {description or 'sin detalle'}."),
                response.status_code)
        return body

    def get_updates(self, offset: int | None = None, limit: int = LIMIT) -> list[dict]:
        """getUpdates sin espera. Llamarlo con offset=N confirma todas las actualizaciones con update_id menor que N."""
        params: dict[str, int] = {"limit": limit, "timeout": 0}
        if offset is not None:
            params["offset"] = offset
        body = self._body(self._get(f"/bot{self._token}/getUpdates", params))
        result = body.get("result")
        if not isinstance(result, list):
            raise TelegramError("Telegram respondio sin la lista de mensajes.")
        return [u for u in result if isinstance(u, dict) and isinstance(u.get("update_id"), int)]

    def get_file(self, file_id: str) -> dict:
        """getFile: devuelve el objeto File (con `file_path`). Un 400/404 (por ejemplo 'file is too big') es permanente."""
        try:
            body = self._body(self._get(f"/bot{self._token}/getFile", {"file_id": file_id}))
        except TelegramError as exc:
            if exc.status in (400, 404):
                raise TelegramProblem(str(exc)) from None
            raise
        result = body.get("result")
        if not isinstance(result, dict):
            raise TelegramError("Telegram respondio sin los datos del archivo.")
        return result

    def _post(self, method: str, **kwargs) -> None:
        try:
            response = self._http.post(f"/bot{self._token}/{method}", **kwargs)
        except httpx.HTTPError as exc:
            raise TelegramError(f"No se pudo conectar con Telegram ({type(exc).__name__}).") from None
        self._body(response)

    def send_message(self, chat_id: int, text: str) -> None:
        self._post("sendMessage", data={"chat_id": str(chat_id), "text": text})

    def send_document(self, chat_id: int, file_name: str, data: bytes, caption: str) -> None:
        """Manda un archivo sin sonido (se usa para las copias de la base)."""
        self._post("sendDocument", timeout=UPLOAD_TIMEOUT_S,
                   data={"chat_id": str(chat_id), "caption": caption, "disable_notification": "true"},
                   files={"document": (file_name, data, "application/octet-stream")})

    def download_file(self, file_path: str, max_bytes: int) -> bytes:
        """Baja el archivo de `file_path` (el que devolvio getFile) y corta si pasa de `max_bytes`."""
        try:
            with self._http.stream("GET", f"/file/bot{self._token}/{file_path}") as response:
                if response.status_code != 200:
                    if response.status_code in (400, 404):
                        raise TelegramProblem(f"Telegram ya no entrega ese archivo (HTTP {response.status_code}).")
                    raise TelegramError(f"Telegram rechazo la descarga (HTTP {response.status_code}).",
                                        response.status_code)
                data = bytearray()
                for chunk in response.iter_bytes():
                    data.extend(chunk)
                    if len(data) > max_bytes:
                        raise TelegramProblem(f"El archivo pesa mas de {_mb(max_bytes)}.")
                return bytes(data)
        except httpx.HTTPError as exc:
            raise TelegramError(f"No se pudo descargar el archivo de Telegram ({type(exc).__name__}).") from None


def _mb(n: int) -> str:
    return f"{n / (1024 * 1024):.1f} MB"


@dataclass(frozen=True)
class Inbox:
    messages: list[dict]  # a lo sumo un mensaje del operador
    ignored: int          # actualizaciones descartadas (otros chats, sin texto ni documento...) confirmadas por el camino


def _operator_message(update: dict, operator_chat_id: int) -> tuple[dict, dict | None] | None:
    """(mensaje, documento) si la actualizacion es un texto o un documento del operador; None si no lo es.

    El mensaje trae siempre las mismas claves; `document` es el objeto Document de Telegram (solo si hay documento).
    """
    msg = update.get("message")
    if not isinstance(msg, dict):
        return None
    chat, sender = msg.get("chat"), msg.get("from")
    if not (isinstance(chat, dict) and isinstance(sender, dict)):
        return None
    if chat.get("type") != "private" or chat.get("id") != operator_chat_id or sender.get("id") != operator_chat_id:
        return None
    date = msg.get("date")
    message_id = msg.get("message_id")  # para que n8n pueda borrar un mensaje con una cedula (P39)
    base = {"update_id": update["update_id"], "chat_id": operator_chat_id, "date": date if isinstance(date, int) else None,
            "message_id": message_id if isinstance(message_id, int) else None}

    text = msg.get("text")
    if isinstance(text, str):
        text = text.strip()
        if not text:
            return None
        return {**base, "kind": "text", "text": text, "file_name": None, "caption": None, "problem": None}, None

    document = msg.get("document")
    if isinstance(document, dict) and isinstance(document.get("file_id"), str):
        name = document.get("file_name")
        caption = msg.get("caption")
        return ({**base, "kind": "document", "text": "",
                 "file_name": name.strip()[:MAX_FILE_NAME_CHARS] or None if isinstance(name, str) else None,
                 "caption": caption.strip() or None if isinstance(caption, str) else None,
                 "problem": None}, document)
    return None


def _load_document(client: TelegramClient, message: dict, document: dict, max_bytes: int) -> dict:
    """Descarga el .txt y lo deja en `text`. Un problema permanente se anota en `problem` (y `text` queda vacio).

    Un fallo de red o de Telegram (TelegramError) NO se captura: sube para que no se confirme el mensaje.
    """
    def problem(why: str) -> dict:
        return {**message, "text": "", "problem": why}

    name, mime = message["file_name"], document.get("mime_type")
    if name is not None:
        if not name.lower().endswith(".txt"):
            return problem(f"Solo acepto archivos .txt (llego {name}).")
    elif mime != "text/plain":
        return problem("El documento no trae nombre ni es de texto plano. Envia un archivo .txt.")
    size = document.get("file_size")
    if isinstance(size, int) and size > max_bytes:
        return problem(f"El archivo pesa {_mb(size)} y el maximo es {_mb(max_bytes)}.")
    try:
        info = client.get_file(document["file_id"])
        file_path = info.get("file_path")
        if not isinstance(file_path, str) or not file_path:
            raise TelegramError("Telegram respondio sin la ruta del archivo.")
        data = client.download_file(file_path, max_bytes)
    except TelegramProblem as exc:
        return problem(str(exc))
    try:
        content = data.decode("utf-8-sig")  # el Bloc de notas de Windows puede guardar con BOM
    except UnicodeDecodeError:
        return problem("El archivo no esta en UTF-8. Guardalo como UTF-8 y reenvialo.")
    if not content.strip():
        return problem("El archivo esta vacio.")
    return {**message, "text": content}


_lock = threading.Lock()  # dos llamadas a la vez podrian entregar el mismo mensaje dos veces


def receive_next(client: TelegramClient, operator_chat_id: int, max_document_bytes: int = MAX_DOCUMENT_BYTES) -> Inbox:
    """Devuelve el siguiente mensaje (texto o documento) del operador y lo confirma antes de devolverlo."""
    with _lock:
        updates = sorted(client.get_updates(), key=lambda u: u["update_id"])
        ignored = 0
        for update in updates:
            found = _operator_message(update, operator_chat_id)
            if found:
                message, document = found
                if document is not None:
                    message = _load_document(client, message, document, max_document_bytes)  # puede subir TelegramError
                client.get_updates(offset=update["update_id"] + 1, limit=1)  # confirma hasta este mensaje
                log.info("Telegram: %s %s entregado (%d descartados antes).", message["kind"], update["update_id"], ignored)
                return Inbox([message], ignored)
            ignored += 1
        if updates:
            client.get_updates(offset=updates[-1]["update_id"] + 1, limit=1)  # confirma lo descartado
            log.info("Telegram: %d actualizaciones descartadas.", ignored)
        return Inbox([], ignored)
