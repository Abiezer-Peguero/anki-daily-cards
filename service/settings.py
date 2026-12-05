"""Configuracion del servicio: se lee del entorno (y de .env). Ningun secreto va en el codigo."""
from __future__ import annotations

import os
from pathlib import Path

from anki_pipeline import config

# Limites de la entrada de 'armar mazo' (protegen al servicio de peticiones enormes).
MAX_CHARS = 30_000
MAX_LINES = 300


def load_env() -> None:
    """Carga PROJECT_ROOT/.env si existe. No pisa variables que ya estan definidas en el entorno."""
    from dotenv import load_dotenv

    load_dotenv(config.PROJECT_ROOT / ".env", override=False)


def api_key() -> str | None:
    key = os.environ.get("SERVICE_API_KEY", "").strip()
    return key or None


def jobs_dir() -> Path:
    raw = os.environ.get("JOBS_DIR", "").strip()
    return Path(raw) if raw else config.DATA_DIR / "jobs"


def stage_timeout_s() -> int:
    """Tiempo maximo de CADA etapa (segundos). Por defecto 30 minutos."""
    try:
        value = int(os.environ.get("STAGE_TIMEOUT_S", "1800"))
    except ValueError:
        value = 1800
    return max(value, 1)
