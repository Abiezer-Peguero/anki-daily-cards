"""Autenticacion por API key: solo quien conoce la clave puede crear o consultar trabajos.

n8n manda la clave en la cabecera  X-API-Key.  Si el servicio no tiene SERVICE_API_KEY configurada,
rechaza todo (503) en vez de quedar abierto por descuido.
"""
from __future__ import annotations

import hmac

from fastapi import Header, HTTPException

from service import settings


def require_api_key(x_api_key: str | None = Header(default=None)) -> None:
    expected = settings.api_key()
    if expected is None:
        raise HTTPException(status_code=503, detail="El servicio no tiene SERVICE_API_KEY configurada.")
    if x_api_key is None or not hmac.compare_digest(x_api_key.encode("utf-8"), expected.encode("utf-8")):
        # Mismo mensaje si falta o si es incorrecta: no se da pistas.
        raise HTTPException(status_code=401, detail="API key invalida o ausente.", headers={"WWW-Authenticate": "ApiKey"})
