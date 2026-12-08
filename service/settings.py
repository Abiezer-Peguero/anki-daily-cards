"""Configuracion del servicio: se lee del entorno (y de .env). Ningun secreto va en el codigo."""
from __future__ import annotations

import os
from pathlib import Path

from anki_pipeline import config

# Limites de la entrada de 'armar mazo' (protegen al servicio de peticiones enormes).
MAX_CHARS = 30_000
MAX_LINES = 300

# Subida de audio/video para transcribir. Se valida la extension (no se confia en el nombre que manda el cliente:
# el archivo se guarda siempre como 'entrada<ext>' dentro de la carpeta del trabajo).
AUDIO_EXTENSIONS = frozenset({
    ".mp3", ".wav", ".m4a", ".aac", ".ogg", ".opus", ".flac", ".wma", ".amr",
    ".mp4", ".mkv", ".webm", ".mov", ".avi", ".mpeg", ".mpg", ".mpga", ".3gp",
})
UPLOAD_OVERHEAD_BYTES = 64 * 1024  # margen del formulario multipart sobre el tamano del archivo
MAX_FILE_NAME_CHARS = 200  # largo maximo del nombre de un audio pedido por nombre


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


def inbox_dir() -> Path:
    """Carpeta donde se dejan los audios para pedirlos por nombre (INBOX_DIR, data/inbox por defecto)."""
    raw = os.environ.get("INBOX_DIR", "").strip()
    return Path(raw) if raw else config.DATA_DIR / "inbox"


def max_upload_bytes() -> int:
    """Tamano maximo del archivo subido (MAX_UPLOAD_MB, 200 MB por defecto)."""
    try:
        mb = int(os.environ.get("MAX_UPLOAD_MB", "200"))
    except ValueError:
        mb = 200
    return max(mb, 1) * 1024 * 1024


def stage_timeout_s() -> int:
    """Tiempo maximo de CADA etapa (segundos). Por defecto 30 minutos."""
    try:
        value = int(os.environ.get("STAGE_TIMEOUT_S", "1800"))
    except ValueError:
        value = 1800
    return max(value, 1)
