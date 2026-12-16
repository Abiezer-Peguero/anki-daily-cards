"""HMAC de la cedula (DF3-21, DF3-29). La cedula se pide en el registro pero NUNCA se guarda: solo su HMAC.

El HMAC-SHA256 con una clave secreta (CEDULA_HMAC_KEY, solo en .env) da siempre el mismo codigo para la misma
cedula, asi la base detecta un segundo registro con la misma cedula (UNIQUE), y quien robe la base no puede
recuperar las cedulas probando los 10^11 numeros posibles, porque no tiene la clave. Si la clave se pierde o se
cambia, los codigos viejos dejan de coincidir con los nuevos: debe tener respaldo fuera del repositorio.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import re

from service.settings import ConfigError

CEDULA_DIGITS = 11
MIN_KEY_CHARS = 32
_ALLOWED = re.compile(r"[0-9 .\-]+")  # digitos, espacios, puntos y guiones; nada mas


class CedulaInvalida(ValueError):
    """La cedula no tiene el formato esperado (el mensaje nunca lleva lo que se escribio)."""


def normalizar_cedula(texto: str) -> str:
    """Solo los 11 digitos: '001-1234567-8' y '00112345678' dan lo mismo."""
    if not isinstance(texto, str) or not _ALLOWED.fullmatch(texto.strip()):
        raise CedulaInvalida("La cedula solo puede llevar digitos, espacios, puntos y guiones.")
    digitos = re.sub(r"[^0-9]", "", texto)
    if len(digitos) != CEDULA_DIGITS:
        raise CedulaInvalida(f"La cedula debe tener {CEDULA_DIGITS} digitos.")
    return digitos


def clave_hmac() -> bytes:
    """La clave secreta de CEDULA_HMAC_KEY. Falla si falta o es demasiado corta; el mensaje no lleva su valor."""
    clave = os.environ.get("CEDULA_HMAC_KEY", "").strip()
    if len(clave) < MIN_KEY_CHARS:
        raise ConfigError(f"Falta CEDULA_HMAC_KEY en .env (minimo {MIN_KEY_CHARS} caracteres).")
    return clave.encode("utf-8")


def hmac_cedula(cedula: str, clave: bytes) -> str:
    """HMAC-SHA256 en hexadecimal minusculas (64 caracteres) de la cedula normalizada."""
    return hmac.new(clave, normalizar_cedula(cedula).encode("ascii"), hashlib.sha256).hexdigest()
