"""`cargar <codigo>` / `cargar clase` (DF3-61, DF3-62): el .txt de oraciones entra a la cola de un cliente.

Usa la base aparte de las pruebas; todo se deshace al terminar cada prueba.
"""
from datetime import date

import pytest

from service import pending, repo
from service.jobs import SUCCEEDED, JobStore
from tests.test_service_negocio_api import (  # noqa: F401  (fixtures)
    HEADERS,
    api,
    api_key,
    make_client,
)
from tests.test_service_repo import KEY, cliente, conn, contenido, test_db  # noqa: F401


def txt(n, mazo="aula", pref="Sentence"):
    return f"@deck: {mazo}\n" + "".join(f"{pref} {i} | Oracion {i}\n" for i in range(1, n + 1))


def cargar(api, pie="cargar cristofer", oraciones=None, archivo="tema.txt", headers=HEADERS):  # noqa: F811
    cuerpo = {"pie": pie, "oraciones": txt(25) if oraciones is None else oraciones, "archivo": archivo}
    return api.post("/cargar", json=cuerpo, headers=headers)


def contenidos(conn):  # noqa: F811
    return conn.execute("SELECT * FROM contenidos ORDER BY id").fetchall()


def lote(conn, cid):  # noqa: F811
    """Genera el siguiente lote y lo marca enviado."""
    nuevo = repo.siguiente_lote(conn, cid)
    if nuevo is not None:
        repo.marcar_enviado(conn, nuevo.codigo, nuevo.numero_lote)
    return nuevo




def test_pide_la_api_key(api):  # noqa: F811
    assert cargar(api, headers={}).status_code == 401


def test_25_oraciones_con_envios_de_10_salen_como_10_y_10_y_sobran_5(api, conn, monkeypatch):  # noqa: F811
    monkeypatch.setattr(repo, "es_dia_de_envio", lambda dia: False)  # el aviso de `hoy` se prueba aparte
    cid = cliente(conn)
    r = cargar(api)
    assert r.status_code == 200
    cuerpo = r.json()
    assert (cuerpo["oraciones"], cuerpo["del_mazo"], cuerpo["por_lote"], cuerpo["mazo"]) == (25, 25, 10, "aula")
    assert cuerpo["mensaje"] == ("✅ Cargué 25 oraciones en la cola de Cliente cristofer (cristofer), mazo aula. "
                                 "Tiene 25 en ese mazo: 2 envíos de 10 y sobran 5.")
    fila = contenidos(conn)[0]
    assert (fila["cliente_id"], fila["titulo"], fila["origen"], fila["estado"]) == (cid, "tema", "texto", "listo")
    assert [lote(conn, cid).n_oraciones, lote(conn, cid).n_oraciones, lote(conn, cid)] == [10, 10, None]


def test_dice_cuantas_faltan_y_que_mazo_va_antes(api, conn, monkeypatch):  # noqa: F811
    monkeypatch.setattr(repo, "es_dia_de_envio", lambda dia: False)  # el aviso de `hoy` se prueba aparte
    cliente(conn)
    r = cargar(api, oraciones=txt(4))
    assert r.json()["mensaje"].endswith("mazo aula. Tiene 4 de 10 en ese mazo: faltan 6.")
    cargar(api, oraciones=txt(20, pref="Mas"))
    r = cargar(api, oraciones=txt(30, mazo="podcast", pref="Pod"))
    assert r.json()["mazo_antes"] == "aula"
    assert r.json()["mensaje"].endswith("Tiene 30 en ese mazo: 3 envíos de 10. Antes va el mazo aula.")


def test_el_segundo_archivo_del_mismo_mazo_se_junta_con_el_primero(api, conn):  # noqa: F811
    cid = cliente(conn)
    cargar(api)
    assert cargar(api, oraciones=txt(12, pref="Other")).json()["del_mazo"] == 37
    primero, segundo = [f["id"] for f in contenidos(conn)]
    assert [lote(conn, cid).partes for _ in range(3)] == [
        [(primero, 1, 10)], [(primero, 11, 20)], [(primero, 21, 25), (segundo, 1, 5)]]
    assert lote(conn, cid) is None


def test_dos_mazos_son_dos_contenidos(api, conn):  # noqa: F811
    cliente(conn)
    cargar(api)
    assert cargar(api, oraciones=txt(25, mazo="blogs")).status_code == 200
    assert [f["deck_alias"] for f in contenidos(conn)] == ["aula", "blogs"]


def test_cargar_a_mitad_de_un_envio_no_toca_lo_ya_enviado(api, conn):  # noqa: F811
    cid = cliente(conn)
    cargar(api)
    primero = lote(conn, cid)
    r = cargar(api, oraciones=txt(8, pref="Other"))
    assert r.json()["del_mazo"] == 23
    assert lote(conn, cid).partes == [(primero.partes[0][0], 11, 20)]
    assert conn.execute("SELECT count(*) AS n FROM entregas").fetchone()["n"] == 2


def test_cambiar_el_lote_vale_desde_el_siguiente(api, conn):  # noqa: F811
    cid = cliente(conn)
    cargar(api, oraciones=txt(30))
    assert lote(conn, cid).n_oraciones == 10
    repo.cambiar_cliente(conn, "cristofer", lote=5)
    assert lote(conn, cid).n_oraciones == 5


@pytest.mark.parametrize("pie", ["cargar cristofer", "CARGAR Cristofer", "  cargar   cristofer  "])
def test_el_pie_no_distingue_mayusculas_ni_espacios(api, conn, pie):  # noqa: F811
    cliente(conn)
    assert cargar(api, pie=pie).status_code == 200


def test_el_mismo_archivo_dos_veces_se_rechaza(api, conn):  # noqa: F811
    cliente(conn)
    cargar(api)
    r = cargar(api, archivo="otro-nombre.txt")
    assert r.status_code == 409
    assert r.json()["detail"]["mensaje"] == "Ese contenido ya está en la cola de Cliente cristofer (cristofer)."
    assert len(contenidos(conn)) == 1


def test_el_mismo_texto_para_otro_cliente_si_entra(api, conn):  # noqa: F811
    cliente(conn)
    cliente(conn, "ana", cedula="002-1234567-8")
    cargar(api)
    assert cargar(api, pie="cargar ana").status_code == 200
    assert cargar(api, pie="cargar clase").status_code == 200
    assert cargar(api, pie="cargar clase").status_code == 409


@pytest.mark.parametrize("oraciones, dice", [
    (txt(3, mazo="nada"), "Validos: aula, blogs, books"),
    ("@deck: aula\nHello | Hola\nSin separador\n", "falta el separador"),
    ("", "No se indico el mazo"),
    ("@deck: aula\n", "no contiene ninguna oracion"),
    ("@deck: aula\nHello | Hola | otra\n", "'|'"),
])
def test_un_archivo_malo_no_guarda_nada(api, conn, oraciones, dice):  # noqa: F811
    cliente(conn)
    r = cargar(api, oraciones=oraciones)
    assert r.status_code == 422 and dice in r.json()["detail"]["mensaje"]
    assert contenidos(conn) == []


@pytest.mark.parametrize("pie", ["cargar", "cargar cristofer ya", "cargar 001-1234567-8 x", "carga cristofer"])
def test_un_pie_mal_escrito_no_guarda_nada_ni_se_repite(api, conn, pie):  # noqa: F811
    cliente(conn)
    r = cargar(api, pie=pie)
    assert r.status_code == 422
    assert r.json()["detail"]["mensaje"] == "El pie de foto debe ser «cargar <código>», «cargar <código> <número>» o «cargar clase»."
    assert contenidos(conn) == []


def test_un_cliente_que_no_existe_es_404(api, conn):  # noqa: F811
    r = cargar(api, pie="cargar nadie")
    assert r.status_code == 404 and contenidos(conn) == []


def test_las_lineas_repetidas_se_omiten_y_se_avisa(api, conn):  # noqa: F811
    cliente(conn)
    r = cargar(api, oraciones="@deck: aula\nHello | Hola\nhello | Hola\nBye | Chao\n")
    assert (r.json()["oraciones"], r.json()["repetidas"]) == (2, 1)
    assert r.json()["mensaje"].endswith("Omití 1 línea repetida.")
    assert cargar(api, oraciones="@deck: aula\nHello | Hola\nBye | Chao\n").status_code == 409


def test_cargar_no_tiene_el_tope_de_300_lineas(api, conn):  # noqa: F811
    cliente(conn)
    r = cargar(api, oraciones=txt(301))
    assert r.status_code == 200 and r.json()["del_mazo"] == 301


@pytest.mark.parametrize("estado", ["inactivo", "cancelado", "bloqueado"])
def test_un_cliente_que_hoy_no_recibe_se_carga_con_aviso(api, conn, estado):  # noqa: F811
    cliente(conn, estado=estado)
    r = cargar(api)
    assert r.status_code == 200 and r.json()["aviso"] == f"cliente_{estado}"
    assert r.json()["mensaje"].endswith(f"⚠️ Ese cliente está {estado}: hoy no recibiría envíos.")


def test_con_el_periodo_vencido_se_carga_con_aviso(api, conn):  # noqa: F811
    cliente(conn, prueba=date(2020, 1, 1))
    r = cargar(api)
    assert r.status_code == 200 and r.json()["aviso"] == "periodo_vencido"
    assert len(contenidos(conn)) == 1


def test_clase_lo_reciben_los_ya_registrados_y_no_los_nuevos(api, conn):  # noqa: F811
    antes = cliente(conn)
    conn.execute("UPDATE clientes SET registrado_en = now() - interval '1 day' WHERE id = %s", (antes,))
    r = cargar(api, pie="cargar clase")
    assert r.json()["mensaje"] == ("✅ Cargué 25 oraciones como contenido de clase, mazo aula. "
                                   "Lo reciben los clientes ya registrados, desde mañana.")
    despues = cliente(conn, "ana", cedula="002-1234567-8")
    conn.execute("UPDATE clientes SET registrado_en = now() + interval '1 day' WHERE id = %s", (despues,))
    assert repo.siguiente_lote(conn, antes, clase=True).n_oraciones == 25
    assert repo.siguiente_lote(conn, despues, clase=True) is None


def test_clase_es_un_codigo_reservado(conn):  # noqa: F811
    with pytest.raises(repo.RegistroError, match="reservado"):
        repo.crear_cliente(conn, codigo="Clase", nombre="X", email="x@example.com", cedula="001-1234567-8",
                           plan="unico", clave_hmac=KEY)


# ------------------------------------------------------------------ la transcripcion deja de estar pendiente
def transcripcion(store, nombre, cliente_ref):
    job = store.create("transcribir", client_ref=cliente_ref, source_name=nombre)
    store.update(job.job_id, status=SUCCEEDED, finished_at="2026-12-23T10:00:00+00:00")
    return job.job_id


def pendientes(api):  # noqa: F811
    return [j.job_id for j in pending.list_pending(api.app.state.store.all_jobs())]


@pytest.mark.parametrize("pie, ref, archivo, se_usa", [
    ("cargar cristofer", "cristofer", "loan.txt", True),          # mismo nombre
    ("cargar cristofer", "cristofer", "oraciones.txt", True),     # la unica pendiente de ese cliente
    ("cargar cristofer", None, "loan.txt", True),                 # mismo nombre, sin cliente
    ("cargar cristofer", None, "oraciones.txt", False),
    ("cargar cristofer", "ana", "loan.txt", False),               # es de otro cliente
    ("cargar clase", None, "loan.txt", True),
    ("cargar clase", None, "oraciones.txt", False),
])
def test_cargar_marca_como_usada_su_transcripcion(api, conn, pie, ref, archivo, se_usa):  # noqa: F811
    cliente(conn)
    job = transcripcion(api.app.state.store, "loan.mp3", ref)
    r = cargar(api, pie=pie, archivo=archivo)
    assert r.status_code == 200 and r.json()["transcripcion_usada"] is se_usa
    assert pendientes(api) == ([] if se_usa else [job])


def test_una_carga_rechazada_deja_la_transcripcion_pendiente(api, conn):  # noqa: F811
    cliente(conn)
    job = transcripcion(api.app.state.store, "loan.mp3", "cristofer")
    cargar(api, oraciones="@deck: aula\nsin separador\n", archivo="loan.txt")
    assert pendientes(api) == [job]


def test_la_marca_sobrevive_a_un_reinicio(tmp_path):
    store = JobStore(tmp_path / "jobs")
    job = transcripcion(store, "loan.mp3", "ana")
    store.update(job, cargado=True)
    assert pending.list_pending(JobStore(tmp_path / "jobs").all_jobs()) == []


# ------------------------------------------------------------------ «escribe hoy»: ya se completa el envío de la semana (DF3-78)
AVISO_HOY = "\n📬 Ya completa el envío de esta semana y aún no le ha salido: escribe hoy para mandarlo."


@pytest.mark.parametrize("habil", [True, False])
def test_al_completar_el_envio_de_la_semana_dice_que_escribas_hoy(api, conn, monkeypatch, habil):  # noqa: F811
    monkeypatch.setattr(repo, "es_dia_de_envio", lambda dia: habil)  # False = domingo: no hay reparto
    cliente(conn, n=10)
    r = cargar(api, oraciones=txt(12)).json()
    assert r["sale_hoy"] is habil and r["mensaje"].endswith(AVISO_HOY) is habil


def test_no_dice_hoy_si_faltan_oraciones_o_ya_salio_el_de_la_semana(api, conn, monkeypatch):  # noqa: F811
    monkeypatch.setattr(repo, "es_dia_de_envio", lambda dia: True)
    cid = cliente(conn, n=10)
    r = cargar(api, oraciones=txt(9)).json()
    assert r["sale_hoy"] is False and "📬" not in r["mensaje"]
    assert cargar(api, oraciones=txt(1, pref="Otra")).json()["sale_hoy"] is True  # 9 + 1 ya son 10
    lote = repo.siguiente_lote(conn, cid, reparto=True)
    repo.marcar_enviado(conn, lote.codigo, lote.numero_lote)
    r = cargar(api, oraciones=txt(30, pref="Mas")).json()
    assert r["sale_hoy"] is False and "📬" not in r["mensaje"]


def test_la_clase_no_dice_hoy(api, conn, monkeypatch):  # noqa: F811
    monkeypatch.setattr(repo, "es_dia_de_envio", lambda dia: True)
    r = cargar(api, pie="cargar clase", oraciones=txt(80)).json()
    assert r["sale_hoy"] is False and "📬" not in r["mensaje"]
