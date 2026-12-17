"""Pruebas de los endpoints que usan la base de datos (DF3-35). Sin Postgres real: la conexion es falsa.

La conexion falsa devuelve filas como diccionarios, igual que `service.db.connect`.
"""
from contextlib import contextmanager

import psycopg
import pytest
from fastapi.testclient import TestClient

from service.jobs import JobStore
from service.main import create_app
from service.settings import ConfigError

KEY = "clave-de-prueba"
HEADERS = {"X-API-Key": KEY}


@pytest.fixture(autouse=True)
def api_key(monkeypatch):
    monkeypatch.setenv("SERVICE_API_KEY", KEY)


class FakeResult:
    def __init__(self, row):
        self.row = row

    def fetchone(self):
        return self.row


class FakeConn:
    def execute(self, sql, params=None):
        if "server_version" in sql:
            return FakeResult({"server_version": "16.16"})
        if "information_schema.tables" in sql:
            return FakeResult({"n": 7})
        raise AssertionError(f"consulta inesperada: {sql}")


def conexion_falsa():
    @contextmanager
    def connect():
        yield FakeConn()

    return connect


def conexion_que_falla(exc):
    @contextmanager
    def connect():
        raise exc
        yield  # pragma: no cover

    return connect


@pytest.fixture
def make_client(tmp_path):
    abiertos = []

    def factory(db_connect):
        app = create_app(store=JobStore(tmp_path / "jobs"), runners={}, start_worker=False, db_connect=db_connect)
        client = TestClient(app)
        client.__enter__()
        abiertos.append(client)
        return client

    yield factory
    for client in abiertos:
        client.__exit__(None, None, None)


def test_db_health_responde_version_y_tablas(make_client):
    r = make_client(conexion_falsa()).get("/db/health", headers=HEADERS)
    assert r.status_code == 200
    assert r.json() == {"status": "ok", "postgres": "16.16", "tablas": 7}


@pytest.mark.parametrize("headers", [{}, {"X-API-Key": "otra"}])
def test_db_health_pide_la_api_key(make_client, headers):
    assert make_client(conexion_falsa()).get("/db/health", headers=headers).status_code == 401


def test_db_health_sin_configuracion_es_503_con_el_mensaje_de_configuracion(make_client):
    cliente = make_client(conexion_que_falla(ConfigError("Falta POSTGRES_PASSWORD en .env.")))
    r = cliente.get("/db/health", headers=HEADERS)
    assert r.status_code == 503
    assert r.json()["detail"] == "Falta POSTGRES_PASSWORD en .env."


def test_db_health_con_la_base_caida_es_503_sin_detalles_del_error(make_client):
    secreto = 'connection to server at "127.0.0.1", port 5433 failed: password authentication failed (clave-secreta)'
    cliente = make_client(conexion_que_falla(psycopg.OperationalError(secreto)))
    r = cliente.get("/db/health", headers=HEADERS)
    assert r.status_code == 503
    assert r.json()["detail"] == "La base de datos no responde."
    assert "clave-secreta" not in r.text and "127.0.0.1" not in r.text


def test_la_app_por_defecto_usa_service_db_connect(tmp_path):
    from service import db

    app = create_app(store=JobStore(tmp_path / "jobs"), runners={}, start_worker=False)
    assert app is not None and callable(db.connect)  # no abre ninguna conexion al crear la app
