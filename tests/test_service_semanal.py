"""Envio semanal de un solo mazo (DF3-75, DF3-76): que sale, cuando, en que orden, los .txt y el aviso del viernes."""
from datetime import date, timedelta

from anki_pipeline import config
from service import repo
from service.jobs import FAILED
from tests.test_service_cargar import cargar, txt
from tests.test_service_negocio_api import HEADERS, api, api_key, make_client  # noqa: F401  (fixtures)
from tests.test_service_pedidos import OTRA, URL, pedir, sin_red, transcrito, turno  # noqa: F401
from tests.test_service_repo import cliente, conn, contenido, test_db  # noqa: F401

LUNES = date(2026, 12, 7)
VIERNES = LUNES + timedelta(days=4)
PROXIMO = LUNES + timedelta(days=7)


def semanal(conn, cid, dia):  # noqa: F811
    """El envio del reparto de ese dia, ya marcado como enviado, o None."""
    lote = repo.siguiente_lote(conn, cid, hoy=dia, reparto=True)
    if lote is not None:
        repo.marcar_enviado(conn, lote.codigo, lote.numero_lote, hoy=dia)
    return lote


def con_llegada(conn, contenido_id, dias_atras):  # noqa: F811
    conn.execute("UPDATE contenidos SET recibido_en = now() - make_interval(days => %s) WHERE id = %s", (dias_atras, contenido_id))


def mio(conn, cid, total, mazo, dias_atras):  # noqa: F811
    n = contenido(conn, cid, total, alias=mazo, titulo=f"{mazo} {dias_atras}")
    con_llegada(conn, n, dias_atras)
    return n


def nuevo(conn, **kw):  # noqa: F811
    return cliente(conn, n=60, prueba=date(2027, 12, 31), **kw)


def test_uno_por_semana_de_sesenta_exactas(conn):  # noqa: F811
    cid = nuevo(conn)
    a = mio(conn, cid, 150, "movies", 5)
    assert semanal(conn, cid, LUNES).partes == [(a, 1, 60)]
    assert semanal(conn, cid, LUNES + timedelta(days=1)) is None
    assert repo.motivo_sin_lote(conn, cid, hoy=LUNES + timedelta(days=1), reparto=True) == repo.MOTIVO_YA_TIENE_SEMANA
    assert semanal(conn, cid, PROXIMO).partes == [(a, 61, 120)]
    assert semanal(conn, cid, PROXIMO + timedelta(days=7)) is None  # sobran 30: esperan
    assert repo.motivo_sin_lote(conn, cid, hoy=PROXIMO + timedelta(days=7), reparto=True) == repo.MOTIVO_FALTAN


def test_si_se_completa_despues_del_lunes_sale_ese_dia_y_luego_vuelve_al_lunes(conn):  # noqa: F811
    cid = nuevo(conn)
    mio(conn, cid, 40, "movies", 5)
    assert semanal(conn, cid, LUNES) is None
    mio(conn, cid, 90, "movies", 1)
    jueves = LUNES + timedelta(days=3)
    assert semanal(conn, cid, jueves).n_oraciones == 60
    assert semanal(conn, cid, VIERNES) is None
    assert semanal(conn, cid, PROXIMO).n_oraciones == 60


def test_primero_todo_un_mazo_y_el_otro_entra_cuando_ya_no_da_para_sesenta(conn):  # noqa: F811
    cid = nuevo(conn)
    peliculas = mio(conn, cid, 130, "movies", 5)
    mio(conn, cid, 70, "podcast", 4)
    semanas = [semanal(conn, cid, LUNES + timedelta(weeks=i)) for i in range(4)]
    assert [(s.deck_alias, s.n_oraciones) for s in semanas[:3]] == [("movies", 60), ("movies", 60), ("podcast", 60)]
    assert semanas[3] is None
    assert semanas[1].partes == [(peliculas, 61, 120)]


def test_el_mazo_en_curso_sigue_aunque_el_otro_tenga_algo_mas_antiguo(conn):  # noqa: F811
    cid = nuevo(conn)
    mio(conn, cid, 10, "movies", 9)  # no alcanza: entra podcast
    mio(conn, cid, 130, "podcast", 5)
    assert semanal(conn, cid, LUNES).deck_alias == "podcast"
    mio(conn, cid, 60, "movies", 1)  # movies ya llega a 70, pero podcast puede seguir
    assert semanal(conn, cid, PROXIMO).deck_alias == "podcast"
    assert semanal(conn, cid, PROXIMO + timedelta(days=7)).deck_alias == "movies"


def test_entre_dos_mazos_no_se_completan(conn):  # noqa: F811
    cid = nuevo(conn)
    mio(conn, cid, 40, "movies", 5)
    mio(conn, cid, 30, "podcast", 4)
    assert semanal(conn, cid, LUNES) is None


def test_la_clase_sale_al_dia_siguiente_de_cargarla_y_no_cuenta(conn):  # noqa: F811
    cid = nuevo(conn)
    conn.execute("UPDATE clientes SET registrado_en = now() - interval '30 days' WHERE id = %s", (cid,))
    clase = contenido(conn, None, 25, titulo="clase")
    hoy = repo.hoy(conn)
    assert repo.siguiente_lote(conn, cid, hoy=hoy, reparto=True, clase=True) is None
    manana = repo.siguiente_lote(conn, cid, hoy=hoy + timedelta(days=1), reparto=True, clase=True)
    assert (manana.partes, manana.clase) == ([(clase, 1, 25)], True)
    propio = mio(conn, cid, 60, "movies", 1)
    assert repo.siguiente_lote(conn, cid, hoy=hoy + timedelta(days=1), reparto=True).partes == [(propio, 1, 60)]


def test_no_salta_de_mazo_mientras_al_anterior_le_quedan_enlaces_por_procesar(conn):  # noqa: F811
    cid = nuevo(conn)
    mio(conn, cid, 10, "movies", 5)
    enlace = repo.crear_contenido(conn, cliente_id=cid, titulo="x", origen="enlace", enlace=URL, deck_alias="movies")
    con_llegada(conn, enlace, 4)
    mio(conn, cid, 60, "podcast", 3)
    assert semanal(conn, cid, LUNES) is None
    repo.descartar_pedido(conn, enlace)
    assert semanal(conn, cid, LUNES).deck_alias == "podcast"


def test_un_enlace_fallido_no_frena_el_envio_semanal(api, conn):  # noqa: F811
    cid = nuevo(conn)
    mio(conn, cid, 10, "movies", 5)
    a = pedir(api, URL, deck="movies").json()
    con_llegada(conn, a["pedido_id"], 4)
    mio(conn, cid, 60, "podcast", 3)
    url = "/clientes/cristofer/lote"
    assert api.post(url, headers=HEADERS).json()["lote"] is None  # aun transcribiendo: se espera
    api.app.state.store.update(a["job_id"], status=FAILED, error="sin voz")
    assert api.post(url, headers=HEADERS).json()["lote"]["deck_alias"] == "podcast"


# ------------------------------------------------------------------ los .txt
def test_los_txt_salen_de_uno_en_uno_hasta_juntar_un_envio(api, conn):  # noqa: F811
    cliente(conn, n=60)
    a = pedir(api, URL, deck="movies").json()
    b = pedir(api, OTRA, deck="movies").json()
    assert (a["en_turno"], b["en_turno"]) == (True, False)
    transcrito(api, a["job_id"])
    transcrito(api, b["job_id"], "cristofer__otro.mp3")
    assert [p["pedido_id"] for p in turno(api)] == [a["pedido_id"]]
    r = cargar(api, pie=f"cargar cristofer {a['pedido_id']}", oraciones=txt(35, mazo="movies"))
    assert "Tiene 35 de 60 en ese mazo: faltan 25." in r.json()["mensaje"]
    assert [p["pedido_id"] for p in turno(api)] == [b["pedido_id"]]


def test_el_txt_de_otro_mazo_espera_su_turno_y_un_sobrante_no_lo_retiene(api, conn):  # noqa: F811
    cliente(conn, n=60)
    cargar(api, oraciones=txt(70, mazo="movies"))
    b = pedir(api, URL, deck="podcast").json()
    transcrito(api, b["job_id"])
    assert turno(api) == []  # movies todavia da para 60
    cid = conn.execute("SELECT id FROM clientes").fetchone()["id"]
    semanal(conn, cid, repo.hoy(conn))
    assert [p["pedido_id"] for p in turno(api)] == [b["pedido_id"]]  # quedan 10 de movies: entra podcast


def test_una_descarga_fallida_se_informa_aunque_no_le_toque(api, conn):  # noqa: F811
    cliente(conn, n=60)
    cargar(api, oraciones=txt(60, mazo="movies"))
    b = pedir(api, URL, deck="podcast").json()
    assert turno(api) == []
    api.app.state.store.update(b["job_id"], status=FAILED, error="no se pudo descargar")
    assert [(p["pedido_id"], p["estado"]) for p in turno(api)] == [(b["pedido_id"], "fallido")]


# ------------------------------------------------------------------ aviso del viernes
def avisos(conn, dia):  # noqa: F811
    return repo.avisos_de_contenido(conn, config.DECKS, hoy=dia)


def test_el_viernes_lista_todos_los_mazos_por_debajo(conn):  # noqa: F811
    cid = nuevo(conn)
    mio(conn, cid, 10, "movies", 5)
    mio(conn, cid, 45, "news", 3)
    assert avisos(conn, LUNES) == [] and avisos(conn, VIERNES + timedelta(days=2)) == []  # solo viernes y sabado
    (a,) = avisos(conn, VIERNES)
    assert a.detalle == ["Movies: tienes 10 de 60 (faltan 50)", "News: tienes 45 de 60 (faltan 15)"]
    assert (a.semana, a.email) == (PROXIMO, "cristofer@example.com")
    assert a.asunto == "Falta contenido para tus próximas tarjetas"
    assert "• Movies: tienes 10 de 60 (faltan 50)\n• News" in a.texto and a.texto.startswith("Hola Cliente cristofer.")
    repo.marcar_aviso_contenido(conn, "cristofer", a.semana)
    assert avisos(conn, VIERNES + timedelta(days=1)) == []
    assert len(avisos(conn, VIERNES + timedelta(days=7))) == 1  # la semana siguiente vuelve


def test_sin_nada_tambien_avisa_y_con_enlaces_pendientes_solo_al_operador(conn):  # noqa: F811
    cid = nuevo(conn)
    assert avisos(conn, VIERNES)[0].detalle == ["No te queda contenido por enviar."]
    mio(conn, cid, 10, "movies", 5)
    repo.crear_contenido(conn, cliente_id=cid, titulo="x", origen="enlace", enlace=URL, deck_alias="podcast")
    (a,) = avisos(conn, VIERNES)
    assert (a.email, a.texto) == (None, None) and a.detalle == ["Movies: tienes 10 de 60 (faltan 50)"]


def test_con_un_enlace_fallido_el_aviso_tambien_le_llega_al_cliente(api, conn, monkeypatch):  # noqa: F811
    nuevo(conn)
    a = pedir(api, URL, deck="podcast").json()
    monkeypatch.setattr(repo, "_hoy", lambda c: VIERNES)
    r = api.get("/avisos/contenido", headers=HEADERS).json()["avisos"]
    assert r == []  # con la peticion viva y sin nada mas, no hay detalle que mandar
    api.app.state.store.update(a["job_id"], status=FAILED, error="sin voz")
    (aviso,) = api.get("/avisos/contenido", headers=HEADERS).json()["avisos"]
    assert aviso["correo"]["email"] == "cristofer@example.com"
    assert aviso["operador"] == "Cliente cristofer (cristofer): No te queda contenido por enviar."


def test_con_un_envio_completo_no_hay_aviso(conn):  # noqa: F811
    cid = nuevo(conn)
    mio(conn, cid, 120, "movies", 5)
    assert avisos(conn, VIERNES) == []


def test_los_endpoints_del_aviso(api, conn, monkeypatch):  # noqa: F811
    nuevo(conn)
    monkeypatch.setattr(repo, "_hoy", lambda c: VIERNES)
    r = api.get("/avisos/contenido", headers=HEADERS).json()["avisos"]
    assert r[0]["operador"] == "Cliente cristofer (cristofer): No te queda contenido por enviar."
    assert r[0]["correo"]["email"] == "cristofer@example.com" and r[0]["semana"] == PROXIMO.isoformat()
    url = "/clientes/cristofer/avisos/contenido/enviado"
    assert api.post(url, json={"semana": r[0]["semana"]}, headers=HEADERS).status_code == 200
    assert api.post(url, json={"semana": r[0]["semana"]}, headers=HEADERS).status_code == 409
    assert api.get("/avisos/contenido", headers=HEADERS).json()["avisos"] == []
    assert api.get("/avisos/contenido").status_code == 401


def test_no_hay_aviso_si_otro_mazo_ya_cubre_la_semana_que_viene(conn):  # noqa: F811
    """DF3-78 (1A): con 200 de Podcast y 10 de Movies no se avisa nada."""
    cid = nuevo(conn)
    mio(conn, cid, 10, "movies", 5)
    mio(conn, cid, 200, "podcast", 4)
    assert avisos(conn, VIERNES) == []


def test_si_un_enlace_pendiente_frena_al_mazo_que_alcanza_se_avisa_al_operador(conn):  # noqa: F811
    """El primer mazo espera sus .txt, así que el de 200 todavía no puede salir: no está cubierto."""
    cid = nuevo(conn)
    mio(conn, cid, 10, "movies", 5)
    repo.crear_contenido(conn, cliente_id=cid, titulo="x", origen="enlace", enlace=URL, deck_alias="movies")
    mio(conn, cid, 200, "podcast", 3)
    mio(conn, cid, 5, "news", 2)
    (a,) = avisos(conn, VIERNES)
    assert (a.email, a.detalle) == (None, ["News: tienes 5 de 60 (faltan 55)"])


def test_el_envio_de_clase_y_el_semanal_llevan_cada_uno_su_texto(conn):  # noqa: F811
    """DF3-78: la clase no promete tarjetas de la semana; el semanal dice mazo y cantidad."""
    cid = nuevo(conn)
    mio(conn, cid, 60, "movies", 2)
    contenido(conn, None, 7, alias="aula", titulo="clase de hoy")
    hoy = repo.hoy(conn) + timedelta(days=1)
    envios = {}
    for clase in (True, False):
        lote = repo.siguiente_lote(conn, cid, hoy=hoy, clase=clase)
        envios[clase] = repo.preparar_envio(conn, lote.codigo, lote.numero_lote, hoy=hoy, nombres=config.DECKS)
    assert envios[True].asunto == "Tus tarjetas Anki de clase"
    assert envios[True].texto.startswith("Hola Cliente cristofer. Adjunto las tarjetas del contenido de clase: 7 oraciones. ")
    assert envios[False].asunto == "Tus tarjetas Anki de la semana"
    assert envios[False].texto.startswith("Hola Cliente cristofer. Adjunto tus tarjetas de la semana: 60 oraciones del mazo Movies. ")
    assert "{" not in envios[True].texto + envios[False].texto
