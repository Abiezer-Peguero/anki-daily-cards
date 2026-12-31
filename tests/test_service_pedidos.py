"""Peticiones por enlace (Fase 4, DF3-67, DF3-69): el enlace entra a la cola, se transcribe al llegar y el prompt espera su turno.

Usa la base aparte de las pruebas; todo se deshace al terminar cada prueba. No descarga nada: el trabajador no arranca.
"""
import pytest

from service import antivirus, links, repo
from service.jobs import FAILED, SUCCEEDED, JobStore
from service.pending import list_pending
from tests.test_service_cargar import cargar, contenidos, lote, txt
from tests.test_service_negocio_api import HEADERS, api, api_key, make_client  # noqa: F401  (fixtures)
from tests.test_service_repo import cliente, conn, contenido, test_db  # noqa: F401

URL = "https://www.youtube.com/watch?v=abc123"
OTRA = "https://www.youtube.com/watch?v=xyz789"


@pytest.fixture(autouse=True)
def sin_red(monkeypatch):
    monkeypatch.setattr(links, "_check_public", lambda host, resolver: None)
    monkeypatch.setattr(antivirus, "ensure_ready", lambda: None)


def pedir(api, url=URL, codigo="cristofer", deck="podcast", headers=HEADERS):  # noqa: F811
    return api.post("/pedidos", json={"url": url, "cliente": codigo, "deck": deck}, headers=headers)


def turno(api):  # noqa: F811
    return api.get("/pedidos/turno", headers=HEADERS).json()["pedidos"]


def entregado(api, numero):  # noqa: F811
    return api.post(f"/pedidos/{numero}/entregado", headers=HEADERS)


def descartar(api, numero):  # noqa: F811
    return api.post(f"/pedidos/{numero}/descartar", headers=HEADERS)


def almacen(api) -> JobStore:  # noqa: F811
    return api.app.state.store


def transcrito(api, job_id, nombre="cristofer__bank_loans.mp3"):  # noqa: F811
    almacen(api).update(job_id, status=SUCCEEDED, source_name=nombre, result_file="transcript.txt")


def test_pide_la_api_key(api):  # noqa: F811
    assert pedir(api, headers={}).status_code == 401
    assert api.get("/pedidos/turno").status_code == 401


def test_el_enlace_queda_en_la_cola_y_se_encola_la_descarga(api, conn):  # noqa: F811
    cid = cliente(conn)
    r = pedir(api)
    assert r.status_code == 202
    cuerpo = r.json()
    n = cuerpo["pedido_id"]
    assert (cuerpo["en_turno"], cuerpo["pie"]) == (True, f"cargar cristofer {n}")
    assert cuerpo["mensaje"] == f"📥 Petición {n} de Cliente cristofer (cristofer), mazo Podcast. Transcribiendo…"
    fila = contenidos(conn)[0]
    assert (fila["id"], fila["cliente_id"], fila["origen"], fila["estado"], fila["enlace"], fila["deck_alias"],
            fila["trabajo"]) == (n, cid, "enlace", "en_cola", URL, "podcast", cuerpo["job_id"])
    job = almacen(api).get(cuerpo["job_id"])
    assert (job.kind, job.client_ref, job.deck) == ("descargar", "cristofer", "podcast")
    assert lote(conn, cid) is None  # sin oraciones no se entrega nada


def test_no_sale_hasta_que_termina_de_transcribir(api, conn):  # noqa: F811
    cliente(conn)
    r = pedir(api).json()
    assert turno(api) == []
    transcrito(api, r["job_id"])
    (almacen(api).job_dir(r["job_id"]) / "transcript.txt").write_text("the bank approved my loan\n", encoding="utf-8")
    assert turno(api) == [{"palabras": 5,
                           "pedido_id": r["pedido_id"], "codigo": "cristofer", "nombre": "Cliente cristofer",
                           "deck": "podcast", "job_id": r["job_id"], "pie": f"cargar cristofer {r['pedido_id']}",
                           "estado": "listo", "archivo": "cristofer__bank_loans.txt",
                           "mensaje": f"Petición {r['pedido_id']} de Cliente cristofer (cristofer), mazo Podcast."}]


def test_el_txt_espera_mientras_ya_haya_para_el_proximo_envio(api, conn):  # noqa: F811
    cid = cliente(conn)
    cargar(api)  # 25 oraciones: dos envios de 10 y sobran 5
    r = pedir(api, deck="aula").json()
    assert r["en_turno"] is False and "Todavía no le toca" in r["mensaje"]
    transcrito(api, r["job_id"])
    assert turno(api) == []
    lote(conn, cid)
    assert turno(api) == []
    lote(conn, cid)
    assert [p["pedido_id"] for p in turno(api)] == [r["pedido_id"]]


def test_el_contenido_de_clase_no_frena_la_peticion(api, conn):  # noqa: F811
    cliente(conn)
    cargar(api, pie="cargar clase")
    r = pedir(api).json()
    assert r["en_turno"] is True


def test_dos_enlaces_salen_de_uno_en_uno_y_en_orden(api, conn):  # noqa: F811
    cid = cliente(conn)
    a = pedir(api).json()
    b = pedir(api, url=OTRA).json()
    transcrito(api, b["job_id"])
    assert turno(api) == []  # el segundo termino antes, pero va detras del primero
    transcrito(api, a["job_id"])
    assert [p["pedido_id"] for p in turno(api)] == [a["pedido_id"]]
    assert entregado(api, a["pedido_id"]).status_code == 200
    assert turno(api) == []  # el operador tiene el primero; el segundo espera
    assert contenidos(conn)[0]["estado"] == "procesando"
    assert contenidos(conn)[0]["titulo"] == "cristofer__bank_loans"
    assert cargar(api, pie=f"cargar cristofer {a['pedido_id']}", oraciones=txt(10, mazo="podcast")).status_code == 200
    assert turno(api) == []
    lote(conn, cid)
    assert [p["pedido_id"] for p in turno(api)] == [b["pedido_id"]]


def test_cargar_con_numero_llena_la_peticion_y_conserva_su_turno(api, conn):  # noqa: F811
    cid = cliente(conn)
    a = pedir(api).json()
    transcrito(api, a["job_id"])
    cargar(api, oraciones=txt(12, pref="Libro"), archivo="capitulo.txt")  # contenido nuevo, llego despues del enlace
    r = cargar(api, pie=f"cargar cristofer {a['pedido_id']}", oraciones=txt(10, mazo="podcast"))
    assert r.status_code == 200
    assert f"Cerré la petición {a['pedido_id']}." in r.json()["mensaje"]
    assert r.json()["mazo_antes"] is None and r.json()["pedido_id"] == a["pedido_id"]
    assert "trabajo" not in r.json()
    assert lote(conn, cid).partes == [(a["pedido_id"], 1, 10)]
    assert [p.job_id for p in list_pending(almacen(api).all_jobs())] == []  # su transcripcion quedo usada


@pytest.mark.parametrize("pie", ["cargar cristofer 999999", "cargar otro {n}", "cargar clase {n}"])
def test_cargar_con_un_numero_que_no_corresponde_no_carga_nada(api, conn, pie):  # noqa: F811
    cliente(conn)
    cliente(conn, codigo="otro", cedula="002-7654321-0")
    n = pedir(api).json()["pedido_id"]
    r = cargar(api, pie=pie.format(n=n))
    assert r.status_code in (404, 422)
    assert [f["estado"] for f in contenidos(conn)] == ["en_cola"]


def test_no_se_carga_dos_veces_la_misma_peticion(api, conn):  # noqa: F811
    cliente(conn)
    n = pedir(api).json()["pedido_id"]
    assert cargar(api, pie=f"cargar cristofer {n}").status_code == 200
    r = cargar(api, pie=f"cargar cristofer {n}", oraciones=txt(10, pref="Other"))
    assert (r.status_code, r.json()["detail"]["motivo"]) == (404, "pedido_no_existe")


def test_el_mismo_enlace_no_entra_dos_veces(api, conn):  # noqa: F811
    cliente(conn)
    n = pedir(api).json()["pedido_id"]
    r = pedir(api)
    assert (r.status_code, r.json()["detail"]["motivo"]) == (409, "pedido_repetido")
    assert f"petición {n}" in r.json()["detail"]["mensaje"]
    assert len(contenidos(conn)) == 1
    assert len([j for j in almacen(api).all_jobs() if j.kind == "descargar"]) == 1


def test_si_la_descarga_fallo_el_mismo_enlace_se_reintenta(api, conn):  # noqa: F811
    cliente(conn)
    a = pedir(api).json()
    almacen(api).update(a["job_id"], status=FAILED, error="No se pudo descargar.")
    fallido = turno(api)[0]
    assert fallido["estado"] == "fallido" and f"descartar {a['pedido_id']}" in fallido["mensaje"]
    b = pedir(api, deck="blogs").json()
    assert b["pedido_id"] == a["pedido_id"] and b["job_id"] != a["job_id"]
    assert [(f["deck_alias"], f["trabajo"]) for f in contenidos(conn)] == [("blogs", b["job_id"])]


def test_el_mismo_video_en_otra_forma_tampoco_entra_dos_veces(api, conn):  # noqa: F811
    cliente(conn)
    assert pedir(api, url="https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=30").status_code == 202
    assert contenidos(conn)[0]["enlace"] == "https://youtu.be/dQw4w9WgXcQ"
    assert pedir(api, url="https://youtu.be/dQw4w9WgXcQ?si=x").status_code == 409


def test_el_fallo_dice_como_reintentarlo(api, conn):  # noqa: F811
    cliente(conn)
    a = pedir(api).json()
    almacen(api).update(a["job_id"], status=FAILED, error="No se pudo descargar.")
    assert f"escribe: reintentar {a['pedido_id']}" in turno(api)[0]["mensaje"]


def test_una_peticion_fallida_no_retiene_el_txt_de_las_siguientes(api, conn):  # noqa: F811
    cliente(conn)
    a = pedir(api).json()
    almacen(api).update(a["job_id"], status=FAILED, error="No se detecto voz.")
    b = pedir(api, url=OTRA).json()
    assert b["en_turno"] is True
    transcrito(api, b["job_id"])
    assert [(p["pedido_id"], p["estado"]) for p in turno(api)] == [(b["pedido_id"], "listo"), (a["pedido_id"], "fallido")]
    assert entregado(api, b["pedido_id"]).status_code == 200
    assert contenidos(conn)[1]["titulo"] == "cristofer__bank_loans"
    assert [(p["pedido_id"], p["estado"]) for p in turno(api)] == [(a["pedido_id"], "fallido")]  # sigue abierta


def test_la_fallida_reenviada_espera_a_la_que_ya_tiene_el_operador(api, conn):  # noqa: F811
    cliente(conn)
    a = pedir(api).json()
    almacen(api).update(a["job_id"], status=FAILED, error="No se pudo descargar.")
    b = pedir(api, url=OTRA).json()
    transcrito(api, b["job_id"])
    assert entregado(api, b["pedido_id"]).status_code == 200
    de_nuevo = pedir(api).json()
    assert (de_nuevo["pedido_id"], de_nuevo["en_turno"]) == (a["pedido_id"], False)
    transcrito(api, de_nuevo["job_id"])
    assert turno(api) == []


def test_descartar_quita_la_peticion_y_deja_pasar_la_siguiente(api, conn):  # noqa: F811
    cliente(conn)
    a = pedir(api).json()
    b = pedir(api, url=OTRA).json()
    transcrito(api, a["job_id"])
    transcrito(api, b["job_id"], nombre="cristofer__otro.mp3")
    r = descartar(api, a["pedido_id"])
    assert r.status_code == 200 and str(a["pedido_id"]) in r.json()["mensaje"]
    assert [p["pedido_id"] for p in turno(api)] == [b["pedido_id"]]
    assert a["job_id"] not in [p.job_id for p in list_pending(almacen(api).all_jobs())]
    assert descartar(api, a["pedido_id"]).status_code == 404
    assert pedir(api).status_code == 202  # descartado: se puede volver a pedir


def test_no_se_descarta_contenido_que_ya_tiene_oraciones(api, conn):  # noqa: F811
    cliente(conn)
    cargar(api)
    assert descartar(api, contenidos(conn)[0]["id"]).status_code == 404


@pytest.mark.parametrize("cambio,codigo", [
    ({"codigo": "nadie"}, 404), ({"url": "http://youtube.com/x"}, 422), ({"deck": "inventado"}, 422),
])
def test_un_pedido_no_valido_no_guarda_nada(api, conn, cambio, codigo):  # noqa: F811
    cliente(conn)
    assert pedir(api, **cambio).status_code == codigo
    assert contenidos(conn) == []
    assert almacen(api).all_jobs() == []


def test_un_cliente_no_activo_no_puede_pedir(api, conn):  # noqa: F811
    cliente(conn)
    conn.execute("UPDATE clientes SET estado = 'inactivo'")
    r = pedir(api)
    assert (r.status_code, r.json()["detail"]["motivo"]) == (409, "cliente_no_activo")
    assert contenidos(conn) == []




def test_cargar_sin_numero_avisa_si_hay_una_peticion_abierta(api, conn):  # noqa: F811
    cliente(conn)
    a = pedir(api).json()
    transcrito(api, a["job_id"])
    sin_abrir = cargar(api, oraciones=txt(10, pref="Libro"))
    assert "sigue abierta" not in sin_abrir.json()["mensaje"]  # aun no te la he entregado
    entregado(api, a["pedido_id"])
    r = cargar(api, oraciones=txt(10, pref="Otro"))
    assert f"descartar {a['pedido_id']}" in r.json()["mensaje"] and r.json()["abierta"] == a["pedido_id"]


