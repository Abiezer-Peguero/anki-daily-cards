"""Interruptor del antivirus para los audios que llegan por enlace (D25-2, etapa 25a).

ANTIVIRUS_PROVIDER en .env decide que se usa:
    off          (por defecto) no se analiza nada. Es la decision actual: VirusTotal esta aplazado a la Fase 4.
    virustotal   API publica de VirusTotal (etapa 25c).
    clamav       ClamAV local, sin limites de uso (etapa 25d). Es el relevo si VirusTotal bloquea la cuenta.

Falla CERRADO: si el proveedor configurado todavia no esta implementado (o el valor esta mal escrito), el trabajo se
rechaza con un mensaje claro. Nunca se salta el analisis en silencio: para no analizar hay que poner 'off' a proposito.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Callable

OFF = "off"
PROVIDER_NAMES = (OFF, "virustotal", "clamav")


class AntivirusError(Exception):
    """El analisis no se pudo hacer o el archivo no paso. El mensaje se muestra tal cual al operador."""


# Cada etapa (25c, 25d) pone aqui su funcion; una funcion analiza el archivo y lanza AntivirusError si no pasa.
# None = todavia no implementado.
Scanner = Callable[[Path], None]
_SCANNERS: dict[str, Scanner | None] = {"virustotal": None, "clamav": None}
_ETAPA = {"virustotal": "25c", "clamav": "25d"}


def provider_name() -> str:
    """El proveedor configurado (por defecto 'off'). Un valor desconocido lanza AntivirusError."""
    name = os.environ.get("ANTIVIRUS_PROVIDER", "").strip().lower() or OFF
    if name not in PROVIDER_NAMES:
        raise AntivirusError(f"ANTIVIRUS_PROVIDER debe ser uno de: {', '.join(PROVIDER_NAMES)}.")
    return name


def _scanner_for(name: str, scanners: dict[str, Scanner | None] | None) -> Scanner:
    scanner = (_SCANNERS if scanners is None else scanners).get(name)
    if scanner is None:
        raise AntivirusError(f"ANTIVIRUS_PROVIDER={name} todavia no esta implementado (etapa {_ETAPA.get(name, '?')}). "
                             "Pon ANTIVIRUS_PROVIDER=off en .env o espera esa etapa.")
    return scanner


def ensure_ready(scanners: dict[str, Scanner | None] | None = None) -> str:
    """Comprueba la configuracion ANTES de descargar nada. Devuelve el nombre del proveedor."""
    name = provider_name()
    if name != OFF:
        _scanner_for(name, scanners)
    return name


def scan_file(path: Path, scanners: dict[str, Scanner | None] | None = None) -> str:
    """Analiza el archivo con el proveedor configurado y devuelve su nombre ('off' = no se analizo)."""
    name = provider_name()
    if name != OFF:
        _scanner_for(name, scanners)(path)
    return name
