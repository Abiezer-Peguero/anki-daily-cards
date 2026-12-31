"""Baja y reactivacion de un cliente (DF3-82). Usa la base aparte de las pruebas; todo se deshace al terminar."""
import pytest

from service import antivirus, links, repo
from tests.test_service_cargar import cargar, txt
from tests.test_service_negocio_api import HEADERS, api, api_key, make_client  # noqa: F401  (fixtures)
from tests.test_service_pedidos import pedir, turno
from tests.test_service_repo import cliente, conn, test_db  # noqa: F401


@pytest.fixture(autouse=True)
def sin_red(monkeypatch):
    monkeypatch.setattr(links, "_check_public", lambda host, resolver: None)
    monkeypatch.setattr(antivirus, "ensure_ready", lambda: None)


def cambiar(api, orden, codigo="cristofer", headers=HEADERS):  # noqa: F811
    return api.post(f"/clientes/{codigo}/{orden}", headers=headers)


def estado(conn, cid):  # noqa: F811
    return conn.execute("SELECT estado FROM clientes WHERE id = %s", (cid,)).fetchone()["estado"]


def test_pide_la_api_key(api):  # noqa: F811
    assert cambiar(api, "baja", headers={}).status_code == 401
    assert cambiar(api, "reactivar", headers={}).status_code == 401


def test_baja_cancela_descarta_enlaces_y_conserva_oraciones(api, conn):  # noqa: F811
    cid = cliente(conn)
    assert cargar(api, "cargar cristofer", txt(5)).status_code == 200
    assert pedir(api).status_code == 202
    r = cambiar(api, "baja", "CRISTOFER")
    assert r.status_code == 200
    assert r.json()["cambio"] is True
    mensaje = r.json()["mensaje"]
    assert "Peticiones sin procesar descartadas: 1." in mensaje
    assert "Oraciones guardadas sin enviar: 5." in mensaje
    assert "escribe: reactivar cristofer" in mensaje
    assert estado(conn, cid) == "cancelado"
    assert turno(api) == []
    assert repo.clientes_activos(conn) == []
    pedido = api.post("/clientes/cristofer/lote", headers=HEADERS).json()
    assert (pedido["lote"], pedido["motivo"]) == (None, "cliente_inactivo")
    assert pedir(api).status_code != 202  # ya no se le aceptan enlaces


def test_baja_no_toca_a_los_demas_ni_se_repite(api, conn):  # noqa: F811
    cid, otro = cliente(conn), cliente(conn, "ana", cedula="001-7654321-0")
    assert pedir(api, codigo="ana").status_code == 202
    assert cambiar(api, "baja").json()["cambio"] is True
    repetida = cambiar(api, "baja").json()
    assert repetida["cambio"] is False and "ya estaba de baja" in repetida["mensaje"]
    assert (estado(conn, cid), estado(conn, otro)) == ("cancelado", "activo")
    assert conn.execute("SELECT count(*) AS n FROM contenidos WHERE cliente_id = %s AND estado = 'en_cola'",
                        (otro,)).fetchone()["n"] == 1


def test_reactivar_sin_periodo_vigente_avisa(api, conn):  # noqa: F811
    cid = cliente(conn)
    conn.execute("UPDATE clientes SET prueba_hasta = NULL WHERE id = %s", (cid,))
    cambiar(api, "baja")
    r = cambiar(api, "reactivar").json()
    assert r["cambio"] is True and "No tiene período vigente" in r["mensaje"]
    assert estado(conn, cid) == "activo"
    assert "ya está activo" in cambiar(api, "reactivar").json()["mensaje"]


def test_reactivar_con_periodo_vigente_dice_hasta_cuando(api, conn):  # noqa: F811
    cid = cliente(conn)
    conn.execute("UPDATE clientes SET prueba_hasta = '2099-03-10' WHERE id = %s", (cid,))
    cambiar(api, "baja")
    assert "cubre hasta el 2099-03-10." in cambiar(api, "reactivar").json()["mensaje"]


def test_cliente_que_no_existe_es_404_con_mensaje(api, conn):  # noqa: F811
    r = cambiar(api, "baja", "nadie")
    assert r.status_code == 404
    assert "nadie" in r.json()["detail"]["mensaje"]


@pytest.mark.parametrize("orden", ["baja", "reactivar"])
def test_un_bloqueado_no_cambia(api, conn, orden):  # noqa: F811
    cid = cliente(conn)
    conn.execute("UPDATE clientes SET estado = 'bloqueado' WHERE id = %s", (cid,))
    r = cambiar(api, orden)
    assert r.status_code == 409 and r.json()["detail"]["motivo"] == "cliente_bloqueado"
    assert estado(conn, cid) == "bloqueado"
