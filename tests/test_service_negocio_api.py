"""Pruebas de los endpoints que usan la base de datos (DF3-35). Sin Postgres real: la conexion es falsa.

La conexion falsa devuelve filas como diccionarios, igual que `service.db.connect`.
"""
from contextlib import contextmanager
from datetime import date, timedelta

import psycopg
import pytest
from fastapi.testclient import TestClient

from service import repo
from service.jobs import JobStore
from service.main import create_app
from service.settings import ConfigError
from tests.test_service_repo import (  # noqa: F401  (fixtures y ayudas con Postgres)
    cliente,
    conn,
    contenido,
    test_db,
)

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


# ------------------------------------------------------------------ POST /clientes/{codigo}/lote (DF3-35)
@pytest.fixture
def api(make_client, conn):  # noqa: F811
    """Cliente HTTP cuya conexion es la MISMA transaccion de la prueba (se deshace al terminar)."""

    @contextmanager
    def misma_conexion():
        yield conn

    return make_client(misma_conexion)


def pedir_lote(api, codigo="cristofer", headers=HEADERS):
    return api.post(f"/clientes/{codigo}/lote", headers=headers)


def test_lote_pide_la_api_key(api):
    assert pedir_lote(api, headers={}).status_code == 401
    assert pedir_lote(api, headers={"X-API-Key": "otra"}).status_code == 401


def test_lote_de_un_cliente_que_no_existe_es_404(api):
    r = pedir_lote(api, "nadie")
    assert r.status_code == 404 and r.json()["detail"] == "No existe ese cliente."


@pytest.mark.parametrize("codigo", ["con espacio", "a" * 65, "ñandú", "a.b"])
def test_lote_con_un_codigo_mal_escrito_es_422(api, codigo):
    assert pedir_lote(api, codigo).status_code == 422


def test_genera_el_primer_lote_y_luego_devuelve_el_mismo_sin_enviar(api, conn):  # noqa: F811
    cliente(conn, n=10)
    contenido(conn, conn.execute("SELECT id FROM clientes").fetchone()["id"], 25, alias="aula")
    r = pedir_lote(api)
    assert r.status_code == 200
    cuerpo = r.json()
    lote = cuerpo["lote"]
    assert (lote["numero_lote"], lote["desde_pos"], lote["hasta_pos"], lote["n_oraciones"]) == (1, 1, 10, 10)
    assert (lote["indice_en_contenido"], lote["total_lotes_contenido"], lote["faltan_despues"]) == (1, 2, 15)
    assert (lote["codigo"], lote["deck_alias"], lote["estado"], lote["ya_generado"]) == ("cristofer", "aula", "generado", False)
    assert "cliente_id" not in lote
    assert cuerpo["motivo"] is None
    assert cuerpo["vence_el"] == (date.today() + timedelta(days=31)).isoformat()  # noqa: DTZ011
    otra = pedir_lote(api).json()["lote"]
    assert (otra["entrega_id"], otra["numero_lote"], otra["ya_generado"]) == (lote["entrega_id"], 1, True)
    assert conn.execute("SELECT count(*) AS n FROM entregas").fetchone()["n"] == 1


def test_el_codigo_se_acepta_en_mayusculas(api, conn):  # noqa: F811
    cid = cliente(conn)
    contenido(conn, cid, 12)
    assert pedir_lote(api, "CRISTOFER").json()["lote"]["codigo"] == "cristofer"


def test_sin_lote_responde_200_con_el_motivo(api, conn):  # noqa: F811
    cliente(conn, "ana", cedula="001-1234567-8", estado="inactivo")
    cliente(conn, "luis", cedula="002-1234567-9", prueba=date.today() - timedelta(days=2))  # noqa: DTZ011
    cliente(conn, "rosa", cedula="003-1234567-0")
    inactivo = pedir_lote(api, "ana")
    vencido = pedir_lote(api, "luis")
    vacio = pedir_lote(api, "rosa")
    assert [r.status_code for r in (inactivo, vencido, vacio)] == [200, 200, 200]
    assert (inactivo.json()["lote"], inactivo.json()["motivo"]) == (None, "cliente_inactivo")
    assert (vencido.json()["lote"], vencido.json()["motivo"]) == (None, "periodo_vencido")
    assert vencido.json()["vence_el"] == (date.today() - timedelta(days=1)).isoformat()  # noqa: DTZ011
    assert (vacio.json()["lote"], vacio.json()["motivo"]) == (None, "sin_contenido")


def test_lote_con_la_base_caida_es_503(make_client):
    cliente_http = make_client(conexion_que_falla(psycopg.OperationalError("clave-secreta 127.0.0.1")))
    r = pedir_lote(cliente_http)
    assert r.status_code == 503 and r.json()["detail"] == "La base de datos no responde."
    assert "clave-secreta" not in r.text


# ------------------------------------------------------------------ POST /clientes/{codigo}/lotes/{n}/enviado (DF3-35, etapa 3)
def marcar(api, codigo="cristofer", numero=1, headers=HEADERS):
    return api.post(f"/clientes/{codigo}/lotes/{numero}/enviado", headers=headers)


def cliente_con_lote(conn, total=25, **kw):  # noqa: F811
    """Un cliente con un contenido y su primer lote ya generado (sin enviar). Devuelve el id del cliente."""
    cid = cliente(conn, **kw)
    contenido(conn, cid, total)
    assert repo.siguiente_lote(conn, cid) is not None
    return cid


def estado_entrega(conn, numero=1):  # noqa: F811
    return conn.execute("SELECT estado, enviado_en FROM entregas WHERE numero_lote = %s", (numero,)).fetchone()


def test_enviado_pide_la_api_key(api, conn):  # noqa: F811
    cliente_con_lote(conn)
    assert marcar(api, headers={}).status_code == 401
    assert marcar(api, headers={"X-API-Key": "otra"}).status_code == 401
    assert estado_entrega(conn)["estado"] == "generado"


def test_enviado_de_un_cliente_o_un_lote_que_no_existe_es_404(api, conn):  # noqa: F811
    r = marcar(api, "nadie")
    assert r.status_code == 404 and r.json()["detail"] == "No existe ese cliente."
    cliente_con_lote(conn)
    r = marcar(api, numero=7)
    assert r.status_code == 404 and r.json()["detail"] == "Ese cliente no tiene ese lote."


@pytest.mark.parametrize("ruta", ["con espacio/lotes/1", "cristofer/lotes/0", "cristofer/lotes/-1",
                                  "cristofer/lotes/abc", "cristofer/lotes/100001"])
def test_enviado_con_codigo_o_numero_mal_escritos_es_422(api, ruta):
    assert api.post(f"/clientes/{ruta}/enviado", headers=HEADERS).status_code == 422


def test_marca_el_lote_como_enviado_y_el_siguiente_continua_donde_quedo(api, conn):  # noqa: F811
    cliente_con_lote(conn)
    r = marcar(api)
    assert r.status_code == 200
    cuerpo = r.json()
    lote = cuerpo["lote"]
    assert (lote["numero_lote"], lote["estado"], lote["desde_pos"], lote["hasta_pos"]) == (1, "enviado", 1, 10)
    assert lote["codigo"] == "cristofer" and "cliente_id" not in lote
    assert cuerpo["vence_el"] == (date.today() + timedelta(days=31)).isoformat()  # noqa: DTZ011
    fila = estado_entrega(conn)
    assert fila["estado"] == "enviado" and fila["enviado_en"] is not None
    siguiente = pedir_lote(api).json()["lote"]  # quedan 15 (< 2 x 10): el lote 2 se lleva todo lo que falta
    assert (siguiente["numero_lote"], siguiente["desde_pos"], siguiente["hasta_pos"]) == (2, 11, 25)
    assert siguiente["cierra_contenido"] is True and siguiente["ya_generado"] is False


def test_enviar_el_lote_que_cierra_el_contenido_lo_deja_completado(api, conn):  # noqa: F811
    cliente_con_lote(conn)
    assert marcar(api, numero=1).status_code == 200
    pedir_lote(api)
    assert conn.execute("SELECT estado FROM contenidos").fetchone()["estado"] != "completado"
    assert marcar(api, numero=2).status_code == 200
    assert conn.execute("SELECT estado FROM contenidos").fetchone()["estado"] == "completado"


def test_el_codigo_se_acepta_en_mayusculas_al_marcar_enviado(api, conn):  # noqa: F811
    cliente_con_lote(conn)
    assert marcar(api, "CRISTOFER").json()["lote"]["codigo"] == "cristofer"


def test_enviar_dos_veces_el_mismo_lote_es_409_y_no_cambia_nada(api, conn):  # noqa: F811
    cliente_con_lote(conn)
    assert marcar(api).status_code == 200
    antes = estado_entrega(conn)
    r = marcar(api)
    assert r.status_code == 409
    assert r.json()["detail"] == {"motivo": "lote_ya_enviado", "mensaje": "Ese lote ya se envio."}
    assert estado_entrega(conn) == antes


def test_con_el_periodo_vencido_es_409_con_vence_el_y_el_lote_queda_esperando(api, conn):  # noqa: F811
    cid = cliente_con_lote(conn)
    ayer = date.today() - timedelta(days=1)  # noqa: DTZ011
    conn.execute("UPDATE clientes SET prueba_hasta = %s WHERE id = %s", (ayer, cid))
    r = marcar(api)
    assert r.status_code == 409
    detalle = r.json()["detail"]
    assert detalle["motivo"] == "periodo_vencido"
    assert detalle["vence_el"] == date.today().isoformat()  # noqa: DTZ011  (primer dia sin cobertura)
    assert estado_entrega(conn) == {"estado": "generado", "enviado_en": None}
    # al pagar, el mismo lote se puede enviar
    conn.execute("INSERT INTO pagos (cliente_id, pagado_en, monto) VALUES (%s, now(), 850)", (cid,))
    r = marcar(api)
    assert r.status_code == 200 and r.json()["lote"]["estado"] == "enviado"


def test_marcar_enviado_con_la_base_caida_es_503(make_client):
    cliente_http = make_client(conexion_que_falla(psycopg.OperationalError("clave-secreta 127.0.0.1")))
    r = marcar(cliente_http)
    assert r.status_code == 503 and r.json()["detail"] == "La base de datos no responde."
    assert "clave-secreta" not in r.text
