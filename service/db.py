"""Conexion a la base de datos del negocio (DF3-24, DF3-26).

Se arma con las mismas variables POSTGRES_* que usa docker-compose.yml, asi el secreto vive en un solo sitio.
Una conexion corta por operacion, sin pool. Ningun mensaje de error lleva la contrasena.
"""
from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import psycopg
from psycopg.rows import dict_row

from service.settings import ConfigError

HOST = "127.0.0.1"  # el compose publica el puerto solo en esta direccion
DEFAULT_PORT = 5433
DEFAULT_USER = "anki_admin"
DEFAULT_DB = "anki_negocio"
CONNECT_TIMEOUT_S = 5


def real_db_name() -> str:
    """Nombre de la base real (POSTGRES_DB, anki_negocio por defecto)."""
    return os.environ.get("POSTGRES_DB", "").strip() or DEFAULT_DB


def connection_kwargs(dbname: str | None = None) -> dict[str, Any]:
    """Argumentos de psycopg.connect leidos del entorno. `dbname` reemplaza a la base real (para las pruebas)."""
    password = os.environ.get("POSTGRES_PASSWORD", "").strip()
    if not password:
        raise ConfigError("Falta POSTGRES_PASSWORD en .env.")
    raw_port = os.environ.get("POSTGRES_HOST_PORT", "").strip() or str(DEFAULT_PORT)
    try:
        port = int(raw_port)
    except ValueError:
        raise ConfigError("POSTGRES_HOST_PORT debe ser un numero entero.") from None
    return {
        "host": HOST,
        "port": port,
        "user": os.environ.get("POSTGRES_USER", "").strip() or DEFAULT_USER,
        "password": password,
        "dbname": dbname or real_db_name(),
        "connect_timeout": CONNECT_TIMEOUT_S,
    }


@contextmanager
def connect(dbname: str | None = None) -> Iterator[psycopg.Connection]:
    """Abre una conexion (filas como diccionarios). Confirma al salir sin error; deshace si hubo una excepcion."""
    with psycopg.connect(**connection_kwargs(dbname), row_factory=dict_row) as conn:
        yield conn
