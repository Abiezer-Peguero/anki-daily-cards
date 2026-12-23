"""Pruebas de los endpoints que usan la base de datos (DF3-35). Sin Postgres real: la conexion es falsa.

La conexion falsa devuelve filas como diccionarios, igual que `service.db.connect`.
"""
from contextlib import contextmanager
from datetime import date, timedelta

import psycopg
import pytest
from fastapi.testclient import TestClient

from service import repo
from service.jobs import FAILED, QUEUED, RUNNING, SUCCEEDED, JobStore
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
        conn.execute("SELECT 1")  # asegura una transaccion abierta: lo que sigue es un punto de guardado
        with conn.transaction():  # si el endpoint falla se deshace, como hace service.db.connect con su rollback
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


# ------------------------------------------------------------------ el .apkg de cada lote (DF3-36, etapa 4)
def trabajos(api):
    return api.app.state.store.all_jobs()


def cola(api):
    """Los job_id que `/lote` mando a la cola del worker (que en estas pruebas no esta corriendo)."""
    pendientes = []
    while not api.app.state.worker._queue.empty():
        pendientes.append(api.app.state.worker._queue.get_nowait())
    return pendientes


def job_de_la_base(conn, numero=1):  # noqa: F811
    return conn.execute("SELECT job_id FROM entregas WHERE numero_lote = %s", (numero,)).fetchone()["job_id"]


def test_un_lote_nuevo_crea_su_trabajo_armar_con_sus_oraciones_y_lo_encola(api, conn):  # noqa: F811
    cliente_con_lote_sin_job(conn)
    lote = pedir_lote(api).json()["lote"]
    job_id = lote["job_id"]
    assert job_id and job_id == job_de_la_base(conn)
    [job] = trabajos(api)
    assert (job.job_id, job.kind, job.status, job.deck, job.n_sentences, job.client_ref) == (
        job_id, "armar", QUEUED, "aula", 10, "cristofer")
    texto = (api.app.state.store.job_dir(job_id) / "oraciones.txt").read_text(encoding="utf-8")
    assert texto == "@deck: aula\n" + "".join(f"Sentence {i}. | Oracion {i}.\n" for i in range(1, 11))
    assert cola(api) == [job_id]


def cliente_con_lote_sin_job(conn, total=25, **kw):  # noqa: F811
    """Un cliente con un contenido, listo para pedir su primer lote por la API."""
    cid = cliente(conn, **kw)
    contenido(conn, cid, total)
    return cid


def poner_estado(api, job_id, estado, con_archivo=True):
    store = api.app.state.store
    if estado == SUCCEEDED:
        if con_archivo:
            (store.job_dir(job_id) / "mazo.apkg").write_bytes(b"APKG-FALSO")
        store.update(job_id, status=SUCCEEDED, result_file="mazo.apkg")
    else:
        store.update(job_id, status=estado)


@pytest.mark.parametrize("estado", [QUEUED, RUNNING, SUCCEEDED])
def test_pedir_el_lote_otra_vez_no_crea_otro_trabajo_si_el_primero_sigue_vigente(api, conn, estado):  # noqa: F811
    cliente_con_lote_sin_job(conn)
    primero = pedir_lote(api).json()["lote"]["job_id"]
    cola(api)
    poner_estado(api, primero, estado)
    otra = pedir_lote(api).json()["lote"]
    assert (otra["job_id"], otra["ya_generado"]) == (primero, True)
    assert [j.job_id for j in trabajos(api)] == [primero] and cola(api) == []


@pytest.mark.parametrize("caso", ["fallido", "sin_archivo", "perdido"])
def test_si_el_trabajo_fallo_o_se_perdio_se_crea_otro_y_se_anota_en_la_base(api, conn, caso):  # noqa: F811
    cliente_con_lote_sin_job(conn)
    primero = pedir_lote(api).json()["lote"]["job_id"]
    cola(api)
    if caso == "fallido":
        poner_estado(api, primero, FAILED)
    elif caso == "sin_archivo":
        poner_estado(api, primero, SUCCEEDED, con_archivo=False)
    else:
        api.app.state.store.discard(primero)  # como si la carpeta de trabajos se hubiera borrado
    r = pedir_lote(api).json()["lote"]
    assert r["ya_generado"] is True and r["job_id"] != primero
    assert job_de_la_base(conn) == r["job_id"] and cola(api) == [r["job_id"]]
    assert conn.execute("SELECT count(*) AS n FROM entregas").fetchone()["n"] == 1  # el mismo lote, no uno nuevo


def test_cada_lote_nuevo_tiene_su_propio_trabajo_y_el_enviado_conserva_el_suyo(api, conn):  # noqa: F811
    cliente_con_lote_sin_job(conn)
    uno = pedir_lote(api).json()["lote"]["job_id"]
    assert marcar(api, numero=1).status_code == 200
    dos = pedir_lote(api).json()["lote"]
    assert dos["numero_lote"] == 2 and dos["job_id"] not in (None, uno)
    assert (job_de_la_base(conn, 1), job_de_la_base(conn, 2)) == (uno, dos["job_id"])
    assert cola(api) == [uno, dos["job_id"]]


def test_sin_lote_no_se_crea_ningun_trabajo(api, conn):  # noqa: F811
    cliente(conn, "luis", prueba=date.today() - timedelta(days=2))  # noqa: DTZ011
    r = pedir_lote(api, "luis").json()
    assert (r["lote"], r["motivo"]) == (None, "periodo_vencido")
    assert trabajos(api) == [] and cola(api) == []


def test_un_mazo_que_no_existe_es_409_y_no_deja_reservado_el_lote_ni_el_trabajo(api, conn):  # noqa: F811
    cid = cliente(conn)
    repo.cargar_oraciones(conn, repo.crear_contenido(conn, cliente_id=cid, titulo="x", origen="texto",
                                                     deck_alias="mazo_que_no_existe"), [("Hello there.", "Hola.")] * 1)
    r = pedir_lote(api)
    assert r.status_code == 409
    assert r.json()["detail"]["motivo"] == "lote_no_armable" and "mazo_que_no_existe" in r.json()["detail"]["mensaje"]
    assert conn.execute("SELECT count(*) AS n FROM entregas").fetchone()["n"] == 0
    assert trabajos(api) == [] and cola(api) == []


def test_si_falla_al_anotar_el_trabajo_no_queda_ni_lote_ni_trabajo_suelto(api, conn, monkeypatch):  # noqa: F811
    cliente_con_lote_sin_job(conn)

    def explota(*args, **kwargs):
        raise RuntimeError("falla simulada")

    monkeypatch.setattr(repo, "guardar_job", explota)
    with pytest.raises(RuntimeError):
        pedir_lote(api)
    assert conn.execute("SELECT count(*) AS n FROM entregas").fetchone()["n"] == 0
    assert trabajos(api) == [] and cola(api) == []
    assert list(api.app.state.store.root.iterdir()) == []  # tampoco queda su carpeta


def test_el_trabajo_solo_entra_a_la_cola_despues_de_confirmar_la_base(make_client, conn):  # noqa: F811
    visto = []
    cliente_http = {}

    @contextmanager
    def connect():
        conn.execute("SELECT 1")
        with conn.transaction():
            yield conn
        # aqui se confirma la base: en este momento el trabajo todavia no debe estar en la cola
        visto.append(cliente_http["c"].app.state.worker._queue.qsize())

    cliente_http["c"] = make_client(connect)
    cliente_con_lote_sin_job(conn)
    assert pedir_lote(cliente_http["c"]).status_code == 200
    assert visto == [0] and cliente_http["c"].app.state.worker._queue.qsize() == 1


# ------------------------------------------------------------------ POST /lotes/hoy (DF3-37)
MIERCOLES = date(2026, 12, 16)
DOMINGO = date(2026, 12, 20)
LEJOS = date(2099, 12, 31)  # prueba_hasta lejana: que ni el reloj ni el paso del tiempo cambien estas pruebas


@pytest.fixture
def es_miercoles(monkeypatch):
    dia = {"hoy": MIERCOLES}
    monkeypatch.setattr(repo, "hoy", lambda conn: dia["hoy"])  # noqa: F811
    return dia


def reparto(api, headers=HEADERS):
    return api.post("/lotes/hoy", headers=headers)


def generado_el(conn, dia):  # noqa: F811
    conn.execute("UPDATE entregas SET generado_en = (%s::date + time '12:00') AT TIME ZONE 'America/Santo_Domingo'", (dia,))


def cliente_n(conn, i, total=25, estado=None, prueba=LEJOS, alias="aula"):  # noqa: F811
    """Cliente de prueba numero i (codigo `cli<i>`) con un contenido de `total` oraciones (0 = sin contenido)."""
    cid = cliente(conn, f"cli{i}", cedula=f"00{i}-1234567-{i}", estado=estado, prueba=prueba)
    if total:
        repo.cargar_oraciones(
            conn,
            repo.crear_contenido(conn, cliente_id=cid, titulo="t", origen="texto", deck_alias=alias),
            [(f"Sentence {k}.", f"Oracion {k}.") for k in range(1, total + 1)],
        )
    return cid


def test_el_reparto_pide_la_api_key(api, es_miercoles):
    assert reparto(api, headers={}).status_code == 401
    assert reparto(api, headers={"X-API-Key": "otra"}).status_code == 401


def test_el_domingo_no_se_genera_nada(api, conn, es_miercoles):  # noqa: F811
    cliente_n(conn, 1)
    es_miercoles["hoy"] = DOMINGO
    r = reparto(api)
    assert r.status_code == 200
    assert r.json() == {"fecha": "2026-12-20", "dia_habil": False, "lotes": [], "sin_lote": []}
    assert conn.execute("SELECT count(*) AS n FROM entregas").fetchone()["n"] == 0
    assert trabajos(api) == [] and cola(api) == []


def test_de_lunes_a_sabado_genera_el_lote_de_cada_cliente_con_su_apkg_y_dice_por_que_a_los_demas(api, conn, es_miercoles):  # noqa: F811
    cliente_n(conn, 1, total=25)                                  # lote 1 de 10
    cliente_n(conn, 2, total=12)                                  # 12 < 2 x 10: se lleva todo
    cliente_n(conn, 3, estado="inactivo")                         # no sale en ningun lado
    cliente_n(conn, 4, total=0)                                   # sin contenido
    cliente_n(conn, 5, prueba=date(2026, 12, 10))                 # periodo vencido
    cuerpo = reparto(api).json()
    assert (cuerpo["fecha"], cuerpo["dia_habil"]) == ("2026-12-16", True)
    assert [(x["codigo"], x["numero_lote"], x["desde_pos"], x["hasta_pos"], x["ya_generado"]) for x in cuerpo["lotes"]] == [
        ("cli1", 1, 1, 10, False), ("cli2", 1, 1, 12, False)]
    assert all(x["vence_el"] == "2100-01-01" and "cliente_id" not in x for x in cuerpo["lotes"])
    assert cuerpo["sin_lote"] == [
        {"codigo": "cli4", "motivo": "sin_contenido", "vence_el": "2100-01-01"},
        {"codigo": "cli5", "motivo": "periodo_vencido", "vence_el": "2026-12-11"},
    ]
    ids = [x["job_id"] for x in cuerpo["lotes"]]
    assert all(ids) and len(set(ids)) == 2
    assert sorted(j.job_id for j in trabajos(api)) == sorted(ids) and cola(api) == ids
    assert conn.execute("SELECT count(*) AS n FROM entregas").fetchone()["n"] == 2


def test_llamarlo_dos_veces_el_mismo_dia_devuelve_los_mismos_lotes_sin_crear_nada(api, conn, es_miercoles):  # noqa: F811
    cliente_n(conn, 1)
    cliente_n(conn, 2)
    primero = reparto(api).json()["lotes"]
    cola(api)
    segundo = reparto(api).json()["lotes"]
    assert [x["ya_generado"] for x in segundo] == [True, True]
    assert [x["job_id"] for x in segundo] == [x["job_id"] for x in primero]
    assert len(trabajos(api)) == 2 and cola(api) == []
    assert conn.execute("SELECT count(*) AS n FROM entregas").fetchone()["n"] == 2


def test_quien_ya_recibio_el_de_hoy_no_recibe_otro_pero_si_manana(api, conn, es_miercoles):  # noqa: F811
    cliente_n(conn, 1)
    reparto(api)
    generado_el(conn, MIERCOLES)
    assert marcar(api, "cli1", 1).status_code == 200
    cuerpo = reparto(api).json()
    assert cuerpo["lotes"] == [] and cuerpo["sin_lote"] == [
        {"codigo": "cli1", "motivo": "ya_tiene_el_de_hoy", "vence_el": "2100-01-01"}]
    assert conn.execute("SELECT count(*) AS n FROM entregas").fetchone()["n"] == 1
    es_miercoles["hoy"] = date(2026, 12, 17)
    jueves = reparto(api).json()["lotes"]
    assert [(x["codigo"], x["numero_lote"], x["desde_pos"], x["hasta_pos"]) for x in jueves] == [("cli1", 2, 11, 25)]


def test_el_endpoint_por_cliente_no_tiene_limite_diario(api, conn, es_miercoles):  # noqa: F811
    cliente_n(conn, 1)
    reparto(api)
    generado_el(conn, MIERCOLES)
    assert marcar(api, "cli1", 1).status_code == 200
    extra = pedir_lote(api, "cli1").json()["lote"]  # el operador pide un lote extra a mano
    assert extra["numero_lote"] == 2 and extra["job_id"]


def test_un_cliente_cuyo_lote_no_se_puede_armar_no_frena_a_los_demas(api, conn, es_miercoles):  # noqa: F811
    cliente_n(conn, 1, alias="mazo_que_no_existe")
    cliente_n(conn, 2)
    cuerpo = reparto(api).json()
    assert [x["codigo"] for x in cuerpo["lotes"]] == ["cli2"]
    [malo] = cuerpo["sin_lote"]
    assert (malo["codigo"], malo["motivo"], malo["vence_el"]) == ("cli1", "lote_no_armable", None)
    assert "mazo_que_no_existe" in malo["mensaje"]
    assert conn.execute("SELECT count(*) AS n FROM entregas").fetchone()["n"] == 1  # nada reservado para el que fallo
    assert [j.client_ref for j in trabajos(api)] == ["cli2"]


def test_el_reparto_con_la_base_caida_es_503(make_client, es_miercoles):
    cliente_http = make_client(conexion_que_falla(psycopg.OperationalError("clave-secreta 127.0.0.1")))
    r = reparto(cliente_http)
    assert r.status_code == 503 and r.json()["detail"] == "La base de datos no responde."
    assert "clave-secreta" not in r.text


# ------------------------------------------------------------------ GET /clientes/{codigo}/lotes/{n}/envio (DF3-38, etapa a)
def envio(api, codigo="cristofer", numero=1, headers=HEADERS):
    return api.get(f"/clientes/{codigo}/lotes/{numero}/envio", headers=headers)


def lote_listo(api, conn, total=25, **kw):  # noqa: F811
    """Un cliente con su lote 1 generado y su .apkg terminado en disco. Devuelve el job_id."""
    cliente_con_lote_sin_job(conn, total, **kw)
    job_id = pedir_lote(api).json()["lote"]["job_id"]
    poner_estado(api, job_id, SUCCEEDED)
    return job_id


def estado_de_la_entrega(conn, numero=1):  # noqa: F811
    return conn.execute("SELECT estado FROM entregas WHERE numero_lote = %s", (numero,)).fetchone()["estado"]


def test_el_envio_pide_la_api_key(api):
    assert envio(api, headers={}).status_code == 401
    assert envio(api, headers={"X-API-Key": "otra"}).status_code == 401


def test_el_envio_da_a_n8n_lo_que_necesita_para_mandar_el_correo(api, conn):  # noqa: F811
    job_id = lote_listo(api, conn, email="Ana.Perez@Example.com")
    r = envio(api)
    assert r.status_code == 200
    assert r.json() == {
        "codigo": "cristofer", "nombre": "Cliente cristofer", "email": "ana.perez@example.com", "numero_lote": 1,
        "asunto": "Tarjetas de Anki hoy",
        "texto": "Hola Cliente cristofer. Adjunto tu paquete de tarjetas Anki de hoy: ábrelo con Anki para importarlo. "
                 "Que lo disfrutes.",
        "job_id": job_id, "nombre_archivo": "cristofer_lote1.apkg", "cierra_contenido": False,
        "vence_el": (date.today() + timedelta(days=31)).isoformat(),  # noqa: DTZ011
        "soporte": None,
    }


def test_el_envio_solo_lee_no_marca_nada(api, conn):  # noqa: F811
    lote_listo(api, conn)
    assert envio(api).status_code == 200 and envio(api).status_code == 200
    assert estado_de_la_entrega(conn) == "generado"
    assert conn.execute("SELECT count(*) AS n FROM entregas WHERE enviado_en IS NOT NULL").fetchone()["n"] == 0


def test_el_ultimo_lote_del_contenido_agrega_el_aviso_de_ultimo_lote(api, conn):  # noqa: F811
    lote_listo(api, conn, total=8)  # 8 < 2 x 10: un solo lote, que cierra el contenido
    r = envio(api).json()
    assert r["cierra_contenido"] is True
    assert r["texto"].endswith("\n\n" + repo.mensaje(conn, "ultimo_lote", "Cliente cristofer"))
    assert r["texto"].startswith("Hola Cliente cristofer. Adjunto tu paquete")


def test_el_texto_sale_de_la_tabla_mensajes(api, conn):  # noqa: F811
    lote_listo(api, conn)
    conn.execute("UPDATE mensajes SET texto = 'Asunto para {nombre}' WHERE clave = 'correo_asunto'")
    conn.execute("UPDATE mensajes SET texto = 'Cuerpo para {nombre}' WHERE clave = 'correo_cuerpo'")
    r = envio(api).json()
    assert (r["asunto"], r["texto"]) == ("Asunto para Cliente cristofer", "Cuerpo para Cliente cristofer")


def test_el_codigo_se_acepta_en_mayusculas_en_el_envio(api, conn):  # noqa: F811
    lote_listo(api, conn)
    assert envio(api, "CRISTOFER").json()["codigo"] == "cristofer"


def test_el_envio_de_un_cliente_o_un_lote_que_no_existen_es_404(api, conn):  # noqa: F811
    lote_listo(api, conn)
    assert envio(api, "nadie").status_code == 404
    assert envio(api, numero=2).status_code == 404


def test_el_envio_de_un_lote_ya_enviado_es_409(api, conn):  # noqa: F811
    lote_listo(api, conn)
    assert marcar(api).status_code == 200
    r = envio(api)
    assert r.status_code == 409 and r.json()["detail"]["motivo"] == "lote_ya_enviado"


def test_el_envio_con_el_periodo_vencido_es_409_con_vence_el(api, conn):  # noqa: F811
    lote_listo(api, conn)
    conn.execute("UPDATE clientes SET prueba_hasta = %s", (date.today() - timedelta(days=2),))  # noqa: DTZ011
    r = envio(api)
    assert r.status_code == 409
    assert r.json()["detail"] == {
        "motivo": "periodo_vencido", "mensaje": "El periodo de pago del cliente esta vencido.",
        "vence_el": (date.today() - timedelta(days=1)).isoformat(),  # noqa: DTZ011
    }


@pytest.mark.parametrize("estado", [QUEUED, RUNNING, FAILED])
def test_el_envio_sin_el_apkg_terminado_es_409_con_el_estado_del_trabajo(api, conn, estado):  # noqa: F811
    cliente_con_lote_sin_job(conn)
    job_id = pedir_lote(api).json()["lote"]["job_id"]
    poner_estado(api, job_id, estado)
    r = envio(api)
    assert r.status_code == 409
    assert (r.json()["detail"]["motivo"], r.json()["detail"]["estado"]) == ("apkg_no_listo", estado)


def test_el_envio_con_el_apkg_borrado_del_disco_es_409_sin_archivo(api, conn):  # noqa: F811
    cliente_con_lote_sin_job(conn)
    job_id = pedir_lote(api).json()["lote"]["job_id"]
    poner_estado(api, job_id, SUCCEEDED, con_archivo=False)
    assert envio(api).json()["detail"] == {
        "motivo": "apkg_no_listo", "estado": "sin_archivo", "mensaje": envio(api).json()["detail"]["mensaje"]}


def test_el_envio_de_un_lote_sin_trabajo_es_409_sin_trabajo(api, conn):  # noqa: F811
    cid = cliente(conn)
    contenido(conn, cid, 25)
    repo.siguiente_lote(conn, cid)  # el lote existe, pero nadie le creo su .apkg
    r = envio(api)
    assert r.status_code == 409 and r.json()["detail"]["estado"] == "sin_trabajo"


def test_despues_de_mandar_el_correo_marcar_enviado_sigue_funcionando(api, conn):  # noqa: F811
    lote_listo(api, conn)
    assert envio(api).status_code == 200
    assert marcar(api).status_code == 200
    assert estado_de_la_entrega(conn) == "enviado"


def test_el_envio_con_la_base_caida_es_503(make_client):
    cliente_http = make_client(conexion_que_falla(psycopg.OperationalError("clave-secreta 127.0.0.1")))
    r = envio(cliente_http)
    assert r.status_code == 503 and r.json()["detail"] == "La base de datos no responde."
    assert "clave-secreta" not in r.text


def test_el_envio_usa_el_correo_y_el_nombre_del_cliente_pedido_no_los_de_otro(api, conn):  # noqa: F811
    lote_listo(api, conn, email="primero@example.com")
    cliente(conn, "luis", cedula="002-1234567-9", email="segundo@example.com")  # el mas nuevo
    r = envio(api).json()
    assert (r["email"], r["nombre"], r["codigo"]) == ("primero@example.com", "Cliente cristofer", "cristofer")


# ------------------------------------------------------------------ POST /reparto/iniciar (DF3-40)
SABADO = date(2026, 12, 19)


def iniciar(api, headers=HEADERS):
    return api.post("/reparto/iniciar", headers=headers)


def test_iniciar_el_reparto_pide_la_api_key(api, es_miercoles):
    assert iniciar(api, headers={}).status_code == 401
    assert iniciar(api, headers={"X-API-Key": "otra"}).status_code == 401


def test_solo_la_primera_llamada_del_dia_recibe_primera_vez(api, conn, es_miercoles):  # noqa: F811
    r = iniciar(api)
    assert r.status_code == 200
    assert r.json() == {"fecha": "2026-12-16", "dia_habil": True, "primera_vez": True}
    for _ in range(2):
        assert iniciar(api).json() == {"fecha": "2026-12-16", "dia_habil": True, "primera_vez": False}
    assert conn.execute("SELECT count(*) AS n FROM repartos").fetchone()["n"] == 1


def test_al_dia_siguiente_vuelve_a_ser_primera_vez(api, es_miercoles):
    assert iniciar(api).json()["primera_vez"] is True
    es_miercoles["hoy"] = date(2026, 12, 17)
    assert iniciar(api).json() == {"fecha": "2026-12-17", "dia_habil": True, "primera_vez": True}
    assert iniciar(api).json()["primera_vez"] is False


def test_el_sabado_es_dia_habil(api, es_miercoles):
    es_miercoles["hoy"] = SABADO
    assert iniciar(api).json() == {"fecha": "2026-12-19", "dia_habil": True, "primera_vez": True}


def test_el_domingo_no_es_habil_y_no_anota_nada(api, conn, es_miercoles):  # noqa: F811
    es_miercoles["hoy"] = DOMINGO
    for _ in range(2):
        r = iniciar(api)
        assert r.status_code == 200
        assert r.json() == {"fecha": "2026-12-20", "dia_habil": False, "primera_vez": False}
    assert conn.execute("SELECT count(*) AS n FROM repartos").fetchone()["n"] == 0


def test_iniciar_solo_anota_el_dia_no_genera_lotes(api, conn, es_miercoles):  # noqa: F811
    cliente_n(conn, 1, total=25)
    assert iniciar(api).json()["primera_vez"] is True
    assert conn.execute("SELECT count(*) AS n FROM entregas").fetchone()["n"] == 0
    assert trabajos(api) == [] and cola(api) == []


def test_el_reparto_se_puede_pedir_despues_de_reclamar_el_dia(api, conn, es_miercoles):  # noqa: F811
    """Reclamar el dia no impide el reparto (ni `hoy` a mano): POST /lotes/hoy sigue funcionando."""
    cliente_n(conn, 1, total=25)
    assert iniciar(api).json()["primera_vez"] is True
    r = reparto(api)
    assert r.status_code == 200 and [l["codigo"] for l in r.json()["lotes"]] == ["cli1"]


def test_iniciar_con_la_base_caida_es_503_sin_detalles(make_client, es_miercoles):
    cliente_http = make_client(conexion_que_falla(psycopg.OperationalError("clave-secreta 127.0.0.1")))
    r = iniciar(cliente_http)
    assert r.status_code == 503 and r.json()["detail"] == "La base de datos no responde."
    assert "clave-secreta" not in r.text and "127.0.0.1" not in r.text


def test_iniciar_sin_configuracion_es_503_con_el_mensaje_de_configuracion(make_client, es_miercoles):
    r = iniciar(make_client(conexion_que_falla(ConfigError("Falta POSTGRES_PASSWORD en .env."))))
    assert r.status_code == 503 and r.json()["detail"] == "Falta POSTGRES_PASSWORD en .env."


# ------------------------------------------------------------------ aviso de vencimiento (DF3-49, P38)
FIN_PRUEBA_AVISO = date(2026, 12, 25)  # vence_el = 26 dic; el aviso sale del 23 al 25


def avisos(api, headers=HEADERS):
    return api.get("/avisos/vencimiento", headers=headers)


def aviso_enviado(api, codigo="cristofer", vence_el="2026-12-26", headers=HEADERS):
    return api.post(f"/clientes/{codigo}/avisos/vencimiento/enviado", headers=headers, json={"vence_el": vence_el})


@pytest.fixture
def en_ventana(es_miercoles):
    es_miercoles["hoy"] = date(2026, 12, 24)
    return es_miercoles


def test_los_avisos_piden_la_api_key(api, en_ventana):
    for headers in ({}, {"X-API-Key": "otra"}):
        assert avisos(api, headers=headers).status_code == 401
        assert aviso_enviado(api, headers=headers).status_code == 401


def test_sin_clientes_por_vencer_no_hay_avisos(api, conn, en_ventana):  # noqa: F811
    cliente(conn, prueba=date(2027, 3, 1))
    assert avisos(api).json() == {"fecha": "2026-12-24", "avisos": []}


def test_los_avisos_traen_lo_que_n8n_necesita_para_mandar_el_correo(api, conn, en_ventana):  # noqa: F811
    cliente(conn, prueba=FIN_PRUEBA_AVISO, email="luis@example.com")
    r = avisos(api)
    assert r.status_code == 200 and r.json()["fecha"] == "2026-12-24"
    (a,) = r.json()["avisos"]
    assert set(a) == {"codigo", "nombre", "email", "tipo", "vence_el", "cubierto_hasta", "asunto", "texto", "soporte"}
    assert a["soporte"] is None
    assert (a["codigo"], a["email"], a["tipo"]) == ("cristofer", "luis@example.com", "prueba")
    assert (a["vence_el"], a["cubierto_hasta"]) == ("2026-12-26", "2026-12-25")
    assert a["asunto"] == "Vencimiento de capa gratuita Anki" and "25 de diciembre de 2026" in a["texto"]
    assert conn.execute("SELECT count(*) AS n FROM avisos").fetchone()["n"] == 0  # pedirlos no registra nada


def test_marcar_el_aviso_lo_saca_de_la_lista(api, conn, en_ventana):  # noqa: F811
    cliente(conn, prueba=FIN_PRUEBA_AVISO)
    r = aviso_enviado(api, codigo="CRISTOFER")
    assert r.status_code == 200 and r.json() == {"codigo": "cristofer", "tipo": "prueba", "vence_el": "2026-12-26"}
    assert avisos(api).json()["avisos"] == []


def test_marcar_dos_veces_el_mismo_aviso_es_409(api, conn, en_ventana):  # noqa: F811
    cliente(conn, prueba=FIN_PRUEBA_AVISO)
    assert aviso_enviado(api).status_code == 200
    r = aviso_enviado(api)
    assert r.status_code == 409 and r.json()["detail"]["motivo"] == "aviso_ya_enviado"


def test_marcar_el_aviso_de_otro_periodo_o_fuera_de_la_ventana_es_409(api, conn, en_ventana):  # noqa: F811
    cliente(conn, prueba=FIN_PRUEBA_AVISO)
    r = aviso_enviado(api, vence_el="2027-01-26")
    assert r.status_code == 409 and r.json()["detail"]["motivo"] == "aviso_no_vigente"
    en_ventana["hoy"] = date(2026, 12, 20)
    r = aviso_enviado(api)
    assert r.status_code == 409 and r.json()["detail"]["motivo"] == "aviso_no_vigente"
    assert conn.execute("SELECT count(*) AS n FROM avisos").fetchone()["n"] == 0


def test_marcar_el_aviso_de_un_cliente_que_no_existe_es_404(api, en_ventana):
    assert aviso_enviado(api, codigo="no_existe").status_code == 404


@pytest.mark.parametrize("cuerpo", [None, {}, {"vence_el": "no es fecha"}, {"vence_el": "2026-13-45"}])
def test_marcar_el_aviso_con_un_cuerpo_malo_es_422(api, conn, en_ventana, cuerpo):  # noqa: F811
    cliente(conn, prueba=FIN_PRUEBA_AVISO)
    r = api.post("/clientes/cristofer/avisos/vencimiento/enviado", headers=HEADERS, json=cuerpo)
    assert r.status_code == 422


def test_los_avisos_con_la_base_caida_son_503_sin_detalles(make_client):
    cliente_http = make_client(conexion_que_falla(psycopg.OperationalError("clave-secreta 127.0.0.1")))
    for r in (cliente_http.get("/avisos/vencimiento", headers=HEADERS),
              cliente_http.post("/clientes/x/avisos/vencimiento/enviado", headers=HEADERS, json={"vence_el": "2026-12-26"})):
        assert r.status_code == 503 and r.json()["detail"] == "La base de datos no responde."
        assert "clave-secreta" not in r.text and "127.0.0.1" not in r.text


# ------------------------------------------------------------------ correo de soporte (DF3-52)
PIE_SOPORTE = "Si tienes algún problema o duda, escríbenos a ayuda@example.com."


def test_el_envio_lleva_el_correo_de_soporte_al_final_y_para_el_reply_to(api, conn):  # noqa: F811
    lote_listo(api, conn)
    conn.execute("INSERT INTO mensajes (clave, texto) VALUES ('correo_soporte', ' ayuda@example.com ')")
    r = envio(api).json()
    assert r["soporte"] == "ayuda@example.com"
    assert r["texto"].endswith("Que lo disfrutes.\n\n" + PIE_SOPORTE)


def test_el_ultimo_lote_lleva_el_pie_de_soporte_despues_del_aviso_de_ultimo_lote(api, conn):  # noqa: F811
    lote_listo(api, conn, total=8)
    conn.execute("INSERT INTO mensajes (clave, texto) VALUES ('correo_soporte', 'ayuda@example.com')")
    texto = envio(api).json()["texto"]
    assert texto.endswith(repo.mensaje(conn, "ultimo_lote", "Cliente cristofer") + "\n\n" + PIE_SOPORTE)
    assert texto.count("ayuda@example.com") == 1


def test_los_avisos_llevan_el_correo_de_soporte_al_final(api, conn, en_ventana):  # noqa: F811
    cliente(conn, prueba=FIN_PRUEBA_AVISO)
    conn.execute("INSERT INTO mensajes (clave, texto) VALUES ('correo_soporte', 'ayuda@example.com')")
    (a,) = avisos(api).json()["avisos"]
    assert a["soporte"] == "ayuda@example.com" and a["texto"].endswith("\n\n" + PIE_SOPORTE)


# ------------------------------------------------------------------ POST /pagos (P39, paso 1)
CEDULA = "001-1234567-8"
CED2_API = "002-7654321-0"


@pytest.fixture
def con_clave(monkeypatch):
    monkeypatch.setenv("CEDULA_HMAC_KEY", "k" * 32)  # la de `cliente(...)`


def pagar(api, headers=HEADERS, **cuerpo):
    return api.post("/pagos", headers=headers, json=cuerpo)


def test_pagos_pide_la_api_key(api, con_clave):
    for headers in ({}, {"X-API-Key": "otra"}):
        assert pagar(api, headers=headers, cliente="cristofer", monto="850").status_code == 401


def test_un_pago_por_codigo_devuelve_lo_que_se_registro(api, conn, con_clave):  # noqa: F811
    cliente(conn, prueba=None)
    r = pagar(api, cliente="Cristofer", monto="850")
    assert r.status_code == 200
    j = r.json()
    hoy = repo.hoy(conn)
    assert (j["codigo"], j["nombre"], j["monto"], j["fecha"], j["por_cedula"]) == ("cristofer", "Cliente cristofer", "850.00", hoy.isoformat(), False)
    assert (j["estado_antes"], j["estado_despues"], j["precio_mensual"], j["meses"], j["cubre_mes"]) == ("activo", "activo", "850.00", 1, True)
    assert j["vence_el"] == repo.vence_el(conn, repo.id_por_codigo(conn, "cristofer")).isoformat()
    assert j["cubierto_hasta"] == (date.fromisoformat(j["vence_el"]) - timedelta(days=1)).isoformat()
    assert conn.execute("SELECT count(*) AS n FROM pagos").fetchone()["n"] == 1


def test_un_pago_por_cedula_con_fecha_y_la_respuesta_no_lleva_la_cedula(api, conn, con_clave):  # noqa: F811
    cliente(conn, prueba=None)
    antes = (repo.hoy(conn) - timedelta(days=3)).isoformat()
    r = pagar(api, cliente=CEDULA, monto=850, fecha=antes)
    assert r.status_code == 200 and r.json()["por_cedula"] is True and r.json()["fecha"] == antes
    assert "1234567" not in r.text


def test_un_pago_menor_al_precio_se_guarda_y_dice_que_no_cubre_un_mes(api, conn, con_clave):  # noqa: F811
    cliente(conn, prueba=None)
    j = pagar(api, cliente="cristofer", monto="500").json()
    assert (j["meses"], j["cubre_mes"], j["vence_el"], j["cubierto_hasta"]) == (0, False, None, None)


def test_un_pago_reactiva_a_un_cancelado(api, conn, con_clave):  # noqa: F811
    cliente(conn, prueba=None, estado="cancelado")
    j = pagar(api, cliente="cristofer", monto="850").json()
    assert (j["estado_antes"], j["estado_despues"]) == ("cancelado", "activo")


def test_cliente_inexistente_es_404_sin_repetir_la_cedula(api, conn, con_clave):  # noqa: F811
    cliente(conn, prueba=None)
    r = pagar(api, cliente="002-7654321-0", monto="850")
    assert r.status_code == 404 and "7654321" not in r.text
    assert pagar(api, cliente="nadie", monto="850").status_code == 404


def test_pago_repetido_es_409_con_el_pago_anterior(api, conn, con_clave):  # noqa: F811
    cliente(conn, prueba=None)
    primero = pagar(api, cliente="cristofer", monto="850").json()
    r = pagar(api, cliente=CEDULA, monto="850")
    assert r.status_code == 409 and "1234567" not in r.text
    d = r.json()["detail"]
    assert (d["motivo"], d["pago_id"], d["codigo"], d["monto"], d["fecha"]) == ("pago_duplicado", primero["pago_id"], "cristofer", "850.00", primero["fecha"])
    assert conn.execute("SELECT count(*) AS n FROM pagos").fetchone()["n"] == 1


def test_monto_o_fecha_no_validos_son_422_y_no_guardan_nada(api, conn, con_clave):  # noqa: F811
    cliente(conn, prueba=None)
    manana = (repo.hoy(conn) + timedelta(days=1)).isoformat()
    for cuerpo in ({"monto": "0"}, {"monto": "850.123"}, {"monto": "2000000"}, {"monto": "850", "fecha": manana}, {"monto": "abc"}):
        assert pagar(api, cliente="cristofer", **cuerpo).status_code == 422, cuerpo
    assert conn.execute("SELECT count(*) AS n FROM pagos").fetchone()["n"] == 0


def test_buscar_por_cedula_sin_la_clave_es_503_sin_repetir_la_cedula(api, conn, monkeypatch):  # noqa: F811
    cliente(conn, prueba=None)
    monkeypatch.delenv("CEDULA_HMAC_KEY", raising=False)
    r = pagar(api, cliente=CEDULA, monto="850")
    assert r.status_code == 503 and "1234567" not in r.text


# ------------------------------------------------------------------ POST /clientes y GET .../bienvenida (P39, paso 2; DF3-56)
def registrar(api, headers=HEADERS, **cuerpo):
    datos = {"cedula": CEDULA, "email": "ana@example.com", "nombre": "Ana Pérez"}
    datos.update(cuerpo)
    return api.post("/clientes", headers=headers, json=datos)


def test_registrar_pide_la_api_key(api, con_clave):
    for headers in ({}, {"X-API-Key": "otra"}):
        assert registrar(api, headers=headers).status_code == 401
        assert api.get("/clientes/ana/bienvenida", headers=headers).status_code == 401


def test_registrar_devuelve_el_cliente_y_su_correo_de_bienvenida_sin_la_cedula(api, conn, con_clave):  # noqa: F811
    r = registrar(api, lote=15)
    assert r.status_code == 200 and "1234567" not in r.text
    j = r.json()
    hoy = repo.hoy(conn)
    assert (j["codigo"], j["nombre"], j["email"], j["oraciones_por_lote"], j["prueba_hasta"]) == ("ana", "Ana Pérez", "ana@example.com", 15, (hoy + timedelta(days=14)).isoformat())
    b = j["bienvenida"]
    assert set(b) == {"codigo", "nombre", "email", "asunto", "texto", "soporte"} and b["soporte"] is None
    assert b["asunto"] == "Bienvenido/a a tus tarjetas Anki" and b["email"] == "ana@example.com" and "Hola Ana Pérez." in b["texto"]
    assert conn.execute("SELECT count(*) AS n FROM clientes").fetchone()["n"] == 1


def test_registrar_con_soporte_cargado_lo_incluye(api, conn, con_clave):  # noqa: F811
    conn.execute("INSERT INTO mensajes (clave, texto) VALUES ('correo_soporte', 'ayuda@example.com')")
    b = registrar(api).json()["bienvenida"]
    assert b["soporte"] == "ayuda@example.com" and b["texto"].endswith("escríbenos a ayuda@example.com.")


def test_registrar_con_datos_repetidos_es_409_con_el_campo_y_sin_repetir_valores(api, conn, con_clave):  # noqa: F811
    registrar(api)
    for cuerpo, campo in (({"email": "otro@example.com"}, "cedula"), ({"cedula": "002-7654321-0"}, "email")):
        r = registrar(api, **cuerpo)
        assert r.status_code == 409 and "1234567" not in r.text and "7654321" not in r.text
        assert (r.json()["detail"]["motivo"], r.json()["detail"]["campo"]) == ("dato_repetido", campo)
    assert conn.execute("SELECT count(*) AS n FROM clientes").fetchone()["n"] == 1


def test_registrar_con_un_dato_no_valido_es_422_con_el_campo(api, conn, con_clave):  # noqa: F811
    for cuerpo, campo in (({"cedula": "001-1234567"}, "cedula"), ({"lote": 0}, "lote"), ({"nombre": " "}, "nombre"), ({"codigo": "a b"}, "codigo")):
        r = registrar(api, **cuerpo)
        assert r.status_code == 422 and r.json()["detail"]["campo"] == campo, cuerpo
        assert "1234567" not in r.text  # una cedula mal escrita tampoco se repite
    assert conn.execute("SELECT count(*) AS n FROM clientes").fetchone()["n"] == 0


def test_registrar_sin_la_clave_es_503_sin_repetir_la_cedula(api, conn, monkeypatch):  # noqa: F811
    monkeypatch.delenv("CEDULA_HMAC_KEY", raising=False)
    r = registrar(api)
    assert r.status_code == 503 and "1234567" not in r.text


def test_pedir_la_bienvenida_de_un_cliente_existente(api, conn, con_clave):  # noqa: F811
    nuevo = registrar(api).json()["bienvenida"]
    r = api.get("/clientes/ANA/bienvenida", headers=HEADERS)
    assert r.status_code == 200 and r.json() == nuevo
    assert api.get("/clientes/nadie/bienvenida", headers=HEADERS).status_code == 404
    cliente(conn, codigo="sinprueba", cedula="003-0000000-3", prueba=None)
    r = api.get("/clientes/sinprueba/bienvenida", headers=HEADERS)  # sin prueba: la version de quien paga (DF3-57)
    assert r.status_code == 200 and "prueba gratuita" not in r.json()["texto"]


# ------------------------------------------------------------------ registrar sin prueba y POST /clientes/cambios (DF3-57)
def cambiar(api, headers=HEADERS, **cuerpo):
    return api.post("/clientes/cambios", headers=headers, json=cuerpo)


def test_registrar_sin_prueba_devuelve_prueba_hasta_nulo(api, conn, con_clave):  # noqa: F811
    j = registrar(api, con_prueba=False).json()
    assert j["prueba_hasta"] is None and "prueba gratuita" not in j["bienvenida"]["texto"]
    assert registrar(api, cedula="002-7654321-0", email="otro@example.com", nombre="Pedro").json()["prueba_hasta"] is not None


def test_cambiar_pide_la_api_key(api, con_clave):
    for headers in ({}, {"X-API-Key": "otra"}):
        assert cambiar(api, headers=headers, cliente="ana", lote=5).status_code == 401


def test_cambiar_lote_y_nombre(api, conn, con_clave):  # noqa: F811
    registrar(api)
    r = cambiar(api, cliente="ANA", lote=15, nombre="Ana María")
    assert r.status_code == 200
    assert r.json() == {"codigo": "ana", "nombre": "Ana María", "por_cedula": False, "bienvenida": None,
                        "cambios": {"lote": {"antes": 10, "despues": 15}, "nombre": {"antes": "Ana Pérez", "despues": "Ana María"}}}


def test_cambiar_el_correo_por_cedula_trae_la_bienvenida_sin_la_cedula(api, conn, con_clave):  # noqa: F811
    registrar(api)
    r = cambiar(api, cliente=CEDULA, correo="Nuevo@Example.com")
    j = r.json()
    assert r.status_code == 200 and j["por_cedula"] is True and "1234567" not in r.text
    assert j["cambios"] == {"correo": {"antes": "ana@example.com", "despues": "nuevo@example.com"}}
    assert j["bienvenida"]["email"] == "nuevo@example.com" and j["bienvenida"]["codigo"] == "ana"


def test_cambiar_sin_cambios_reales_devuelve_cambios_vacios(api, conn, con_clave):  # noqa: F811
    registrar(api)
    j = cambiar(api, cliente="ana", lote=10).json()
    assert j["cambios"] == {} and j["bienvenida"] is None


def test_cambiar_errores_sin_repetir_cedula_ni_correos(api, conn, con_clave):  # noqa: F811
    registrar(api)
    registrar(api, cedula="002-7654321-0", email="otro@example.com", nombre="Pedro")
    casos = [({"cliente": "ana", "correo": "otro@example.com"}, 409, "email"), ({"cliente": "ana", "lote": 0}, 422, "lote"),
             ({"cliente": "ana"}, 422, "cambios"), ({"cliente": CEDULA, "correo": "malo"}, 422, "email")]
    for cuerpo, estado, campo in casos:
        r = cambiar(api, **cuerpo)
        assert r.status_code == estado and r.json()["detail"]["campo"] == campo, cuerpo
        assert "1234567" not in r.text and "otro@example.com" not in r.text
    r = cambiar(api, cliente="002-0000000-0", lote=5)
    assert r.status_code == 404 and "0000000" not in r.text


def test_cambiar_por_cedula_sin_la_clave_es_503(api, conn, monkeypatch):  # noqa: F811
    monkeypatch.delenv("CEDULA_HMAC_KEY", raising=False)
    r = cambiar(api, cliente=CEDULA, lote=5)
    assert r.status_code == 503 and "1234567" not in r.text


# ------------------------------------------------------------------ POST /clientes/por-correo (DF3-59)
def por_correo(api, headers=HEADERS, **cuerpo):
    return api.post("/clientes/por-correo", headers=headers, json=cuerpo)


def test_por_correo_pide_la_api_key(api, con_clave):
    for headers in ({}, {"X-API-Key": "otra"}):
        assert por_correo(api, headers=headers, correo="ana@example.com").status_code == 401


def test_por_correo_da_el_nombre_real_el_codigo_y_el_precio_sin_la_cedula(api, conn, con_clave):  # noqa: F811
    cliente(conn, "ana", cedula=CEDULA, email="ana@example.com")
    r = por_correo(api, correo=" Ana@Example.COM ")
    assert r.status_code == 200 and "1234567" not in r.text
    assert r.json() == {"encontrado": True, "codigo": "ana", "nombre": "Cliente ana", "precio_mensual": "850.00"}


def test_por_correo_que_no_es_de_ningun_cliente_responde_200_no_encontrado(api, conn, con_clave):  # noqa: F811
    cliente(conn, "ana", cedula=CEDULA, email="ana@example.com")
    r = por_correo(api, correo="otro@example.com")
    assert r.status_code == 200 and r.json() == {"encontrado": False}


# ------------------------------------------------------------------ confirmacion de pago en POST /pagos (DF3-60)
def test_pagos_devuelve_la_confirmacion_para_mandarla_al_cliente(api, conn, con_clave):  # noqa: F811
    cliente(conn, prueba=None)
    conn.execute("UPDATE clientes SET email = 'ana@example.com' WHERE codigo = 'cristofer'")
    conn.execute("INSERT INTO mensajes (clave, texto) VALUES ('correo_soporte', 'ayuda@example.com')")
    j = pagar(api, cliente=CEDULA, monto="850").json()
    c = j["confirmacion"]
    assert set(c) == {"codigo", "nombre", "email", "asunto", "texto", "soporte"} and "1234567" not in str(j)
    assert (c["codigo"], c["email"], c["asunto"], c["soporte"]) == ("cristofer", "ana@example.com", "Recibimos tu pago", "ayuda@example.com")
    assert f"cubre hasta el " in c["texto"] and c["texto"].endswith("escríbenos a ayuda@example.com.")


def test_pagos_sin_confirmacion_si_no_cubre_un_mes_o_sigue_bloqueado(api, conn, con_clave):  # noqa: F811
    cliente(conn, prueba=None)
    assert pagar(api, cliente="cristofer", monto="500").json()["confirmacion"] is None
    cliente(conn, "bloq", cedula=CED2_API, prueba=None, estado="bloqueado")
    assert pagar(api, cliente="bloq", monto="850").json()["confirmacion"] is None
