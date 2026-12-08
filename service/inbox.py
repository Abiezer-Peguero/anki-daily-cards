"""Busqueda de un audio por su NOMBRE EXACTO dentro de la carpeta de entrada (INBOX_DIR).

Para que sirve: en vez de subir el audio por un formulario, quien opera deja el archivo en esa carpeta
y pide el trabajo por su nombre (por ejemplo, desde un bot). El servicio vive en Windows y ve la carpeta;
n8n, que corre en Docker, no. Por eso la busqueda esta aqui y no en n8n.

Seguridad: lo que llega es solo un NOMBRE, nunca una ruta. Se rechaza todo lo que tenga carpetas,
unidades, comodines, enlaces simbolicos o una extension que no sea de audio/video, de modo que
la peticion jamas pueda leer un archivo fuera de INBOX_DIR.
"""
from __future__ import annotations

import difflib
import os
import re
from pathlib import Path
from typing import Iterable


class InboxError(Exception):
    """Error de busqueda con el codigo HTTP que le corresponde y un mensaje claro para el cliente."""

    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


# Separadores de ruta, unidad (:), comodines y los caracteres que Windows no permite en un nombre, mas control.
_FORBIDDEN = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
_MAX_SUGGESTIONS = 5


def _audio_names(inbox: Path, allowed_extensions: Iterable[str]) -> list[str]:
    allowed = set(allowed_extensions)
    try:
        return sorted(p.name for p in inbox.iterdir() if p.is_file() and p.suffix.lower() in allowed)
    except OSError:
        return []


def resolve_inbox_file(file_name: str, inbox: Path, *, allowed_extensions: Iterable[str], max_bytes: int) -> Path:
    """Devuelve la ruta del archivo dentro de `inbox`, o lanza InboxError (422 / 404 / 413)."""
    allowed = frozenset(allowed_extensions)

    if (not file_name or file_name != file_name.strip() or file_name in {".", ".."}
            or _FORBIDDEN.search(file_name)):
        raise InboxError(422, "El nombre del archivo no es valido: debe ser solo el nombre, "
                              "sin carpetas, sin unidad (C:) y sin caracteres especiales.")

    ext = Path(file_name).suffix.lower()
    if ext not in allowed:
        raise InboxError(422, f"Extension no permitida ({ext or 'sin extension'}). "
                              f"Permitidas: {', '.join(sorted(allowed))}.")

    inbox.mkdir(parents=True, exist_ok=True)  # si aun no existe, se crea: asi sabes donde dejar los audios
    candidate = inbox / file_name

    if candidate.is_symlink():
        raise InboxError(422, "No se permiten enlaces simbolicos en la carpeta de entrada.")

    if not candidate.is_file():
        similar = difflib.get_close_matches(file_name, _audio_names(inbox, allowed), n=_MAX_SUGGESTIONS, cutoff=0.5)
        hint = f" Nombres parecidos: {', '.join(similar)}." if similar else ""
        raise InboxError(404, "No hay un archivo con ese nombre en la carpeta de entrada." + hint)

    # Defensa extra: el archivo realmente esta dentro de la carpeta (por si hubiera un atajo del sistema).
    if not os.path.samefile(candidate.resolve().parent, inbox.resolve()):
        raise InboxError(422, "El archivo no esta dentro de la carpeta de entrada.")

    size = candidate.stat().st_size
    if size == 0:
        raise InboxError(422, "El archivo esta vacio.")
    if size > max_bytes:
        raise InboxError(413, f"El archivo supera el maximo de {max_bytes // (1024 * 1024)} MB.")
    return candidate
