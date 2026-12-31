"""Contenido que un cliente manda por correo (Fase 4, DF3-73; E4: los videos se piden solos).

No descarga nada: el trabajador no arranca y no se consulta el DNS.
"""
import hashlib
from contextlib import contextmanager
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

from service import antivirus, contenido, links, pedidos, repo
from service.contenido import cuerpo_propio, enlaces, mazo_del_asunto, tapar_cedulas, texto_de_html
from service.jobs import FAILED, SUCCEEDED, JobStore
from service.main import create_app
from service.worker import JobError, Worker
from tests.test_service_negocio_api import HEADERS, api, api_key, make_client  # noqa: F401  (fixtures)
from tests.test_service_repo import cliente, conn, contenido as crear_contenido, test_db  # noqa: F401

CORREO = "cristofer@example.com"
VIDEO = "https://youtu.be/dQw4w9WgXcQ"


@pytest.fixture(autouse=True)
def sin_red(monkeypatch):
    monkeypatch.setattr(links, "_check_public", lambda host, resolver: None)
    monkeypatch.setattr(antivirus, "ensure_ready", lambda: None)


def filas(conn):  # noqa: F811
    return conn.execute("SELECT * FROM contenidos WHERE origen = 'enlace' ORDER BY id").fetchall()


def videos(letras):
    return " ".join(f"https://youtu.be/{letra * 11}" for letra in letras)


def mandar(api, asunto="Movies", texto=f"Hola, mi video {VIDEO}", de=CORREO, headers=HEADERS, **mas):  # noqa: F811
    return api.post("/contenido/correo", json={"de": de, "asunto": asunto, "texto": texto, **mas}, headers=headers)


def datos(api, **kw):  # noqa: F811
    r = mandar(api, **kw)
    assert r.status_code == 200, r.text
    return r.json()


# ------------------------------------------------------------------ piezas puras
@pytest.mark.parametrize("url", [
    "https://youtu.be/dQw4w9WgXcQ", "https://youtu.be/dQw4w9WgXcQ?si=abc", "http://www.youtube.com/watch?v=dQw4w9WgXcQ&list=PL1",
    "https://m.youtube.com/watch?feature=share&v=dQw4w9WgXcQ", "https://youtube.com/shorts/dQw4w9WgXcQ",
    "https://www.youtube.com/live/dQw4w9WgXcQ.",
])
def test_las_formas_de_youtube_quedan_en_la_forma_corta(url):
    assert enlaces(f"mira {url} gracias").youtube == [VIDEO]


@pytest.mark.parametrize("url", [
    "https://youtube.com.malo.example/watch?v=dQw4w9WgXcQ", "https://notyoutube.com/watch?v=dQw4w9WgXcQ",
    "https://www.youtube.com/@canal", "https://youtu.be/corto",
])
def test_lo_que_no_es_un_video_de_youtube_no_da_linea(url):
    assert enlaces(url).youtube == []


def test_no_repite_el_mismo_video_y_aparta_drive():
    e = enlaces(f"{VIDEO} https://www.youtube.com/watch?v=dQw4w9WgXcQ https://drive.google.com/file/d/1/view https://x.example/a")
    assert (e.youtube, e.drive, e.otros) == ([VIDEO], ["https://drive.google.com/file/d/1/view"], ["https://x.example/a"])


@pytest.mark.parametrize(("asunto", "mazo"), [
    ("Movies", "movies"), ("movie", "movies"), ("Re: PODCAST", "podcast"), ("Blog de cocina", "blogs"),
    ("Documentary", "documentaries"), ("Books: capítulo 3", "books"), ("Talks", "talks"), ("shows", "shows"),
    ("Algo para clase", "aula"), ("English Immersion", "aula"),
    ("Mi video", None), ("Movies o Podcast", None), ("", None),
])
def test_el_mazo_sale_del_asunto(asunto, mazo):
    assert mazo_del_asunto(asunto) == mazo


def test_lo_citado_no_cuenta():
    cuerpo = f"Nuevo\n> {VIDEO}\nEl lun, 28 dic 2026 a las 9:00, Negocio <n@example.com> escribió:\n{VIDEO}"
    assert cuerpo_propio(cuerpo) == "Nuevo"


def test_un_correo_solo_html_da_su_enlace_y_no_el_citado():
    html = (f'<div><p>Hola</p><a href="{VIDEO}">este</a></div>'
            '<div class="gmail_quote"><a href="https://youtu.be/AAAAAAAAAAA">viejo</a></div>')
    assert enlaces(texto_de_html(html)).youtube == [VIDEO]


@pytest.mark.parametrize("cedula", ["001-1234567-8", "00112345678", "001 1234567 8"])
def test_las_cedulas_se_tapan(cedula):
    assert tapar_cedulas(f"mi cedula {cedula}.") == "mi cedula [cédula]."


# ------------------------------------------------------------------ POST /contenido/correo
@pytest.mark.parametrize("url", [
    "https://open.spotify.com/episode/abc", "https://www.youtube.com/playlist?list=PL123", "https://www.youtube.com/@canal",
])
def test_un_enlace_que_no_es_video_de_youtube_le_pide_el_audio(api, conn, url):  # noqa: F811
    crear_contenido(conn, cliente(conn), 25)
    r = datos(api, asunto="Podcast", texto=f"este {url}")
    assert r["comandos"] == []
    assert "le mando un correo pidiéndole el audio" in r["texto"] and url in r["texto"]
    assert r["acuse"]["email"] == CORREO
    assert r["acuse"]["asunto"] == "Necesitamos el audio de tu contenido"
    assert r["acuse"]["texto"].startswith("Hola Cliente cristofer. El enlace que enviaste no es de un video de YouTube")


def test_un_enlace_de_firma_junto_a_un_video_no_pide_audio(api, conn):  # noqa: F811
    cliente(conn)
    r = datos(api, texto=f"{VIDEO}\n\nhttps://www.instagram.com/yo")
    assert r["comandos"] == [f"descartar {filas(conn)[0]['id']}"]
    assert r["acuse"]["asunto"] == "Recibimos tu contenido"


def test_pide_la_api_key(api):  # noqa: F811
    assert mandar(api, headers={}).status_code == 401


def test_un_video_se_pide_solo_y_acusa_recibo(api, conn):  # noqa: F811
    cid = cliente(conn)
    r = datos(api, de="  Cristofer@Example.com ", texto="mira https://www.youtube.com/watch?v=dQw4w9WgXcQ&list=PL1")
    fila = filas(conn)[0]
    n = fila["id"]
    assert (fila["cliente_id"], fila["estado"], fila["enlace"], fila["deck_alias"]) == (cid, "en_cola", VIDEO, "movies")
    job = api.app.state.store.get(fila["trabajo"])
    assert (job.kind, job.client_ref, job.deck, job.n_sentences) == ("descargar", "cristofer", "movies", 100)
    assert r["comandos"] == [f"descartar {n}"]
    assert r["texto"].startswith("📨 Contenido de Cliente cristofer (cristofer): «Movies».\nMazo: Movies.")
    assert f"📥 Petición {n} creada: {VIDEO}" in r["texto"] and "Transcribiendo" in r["texto"]
    assert "Para pedirlo" not in r["texto"]
    assert r["acuse"]["email"] == CORREO
    assert r["acuse"]["asunto"] == "Recibimos tu contenido"
    assert r["acuse"]["texto"] == "Hola Cliente cristofer. Recibimos tu contenido: con él prepararemos tus próximas tarjetas."
    assert r["acuse"]["soporte"] is None


def test_con_contenido_por_delante_el_acuse_dice_que_quedo_en_cola_y_lleva_el_pie(api, conn):  # noqa: F811
    crear_contenido(conn, cliente(conn), 25)
    conn.execute("INSERT INTO mensajes (clave, texto) VALUES ('correo_soporte', 'soporte@example.com')")
    acuse = datos(api)["acuse"]
    assert "quedó en tu cola" in acuse["texto"]
    assert acuse["texto"].endswith("escríbenos a soporte@example.com.")
    assert acuse["soporte"] == "soporte@example.com"


def test_el_contenido_de_clase_no_cuenta_como_cola(api, conn):  # noqa: F811
    cliente(conn)
    crear_contenido(conn, None, 25)
    assert "próximas tarjetas" in datos(api)["acuse"]["texto"]


def test_sin_mazo_reconocible_la_linea_lleva_un_hueco(api, conn):  # noqa: F811
    cliente(conn)
    r = datos(api, asunto="mi video")
    assert r["comandos"] == [f"{VIDEO} cristofer MAZO 100"]
    assert "cambia MAZO por uno de: blogs, podcast, movies" in r["texto"]
    assert "aula" not in r["texto"]


def test_se_piden_solos_cinco_al_dia_y_los_demas_salen_como_linea(api, conn):  # noqa: F811
    cliente(conn)
    r = datos(api, texto=videos("ABCDEFG"))
    ids = [f["id"] for f in filas(conn)]
    assert len(ids) == 5
    assert r["comandos"] == [f"https://youtu.be/{letra * 11} cristofer movies 100" for letra in "FG"] + [
        f"descartar {i}" for i in ids]
    assert "Ya lleva 5 enlaces o audios hoy." in r["texto"]


def test_en_los_cinco_del_dia_cuentan_los_del_operador_y_los_de_ayer_no(api, conn):  # noqa: F811
    cliente(conn)
    pedir = lambda letra: api.post("/pedidos", headers=HEADERS,  # noqa: E731
                                   json={"url": videos(letra), "cliente": "cristofer", "deck": "movies"})
    for letra in "ABCD":
        assert pedir(letra).status_code == 202
    r = datos(api, texto=videos("EF"))
    assert len(filas(conn)) == 5
    assert r["comandos"][0] == f"{videos('F')} cristofer movies 100"
    assert pedir("F").status_code == 202  # la linea manual nunca se frena
    conn.execute("UPDATE contenidos SET recibido_en = now() - interval '1 day'")
    datos(api, texto=videos("G"))
    assert len(filas(conn)) == 7


def test_el_mismo_correo_dos_veces_no_duplica(api, conn):  # noqa: F811
    cliente(conn)
    datos(api)
    n = filas(conn)[0]["id"]
    r = datos(api, texto="https://youtube.com/shorts/dQw4w9WgXcQ")
    assert len(filas(conn)) == 1 and r["comandos"] == []
    assert f"petición {n}" in r["texto"] and r["acuse"] is not None


def test_una_descarga_fallida_se_reintenta_con_otro_correo_sin_gastar_cupo(api, conn):  # noqa: F811
    cliente(conn)
    datos(api, texto=videos("ABCDE"))
    primera = filas(conn)[0]
    api.app.state.store.update(primera["trabajo"], status=FAILED, error="x")
    r = datos(api, texto=videos("A"))
    assert r["comandos"] == [f"descartar {primera['id']}"]
    assert len(filas(conn)) == 5 and filas(conn)[0]["trabajo"] != primera["trabajo"]


def test_mas_de_diez_enlaces_revisa_diez_y_da_cinco_lineas(api, conn):  # noqa: F811
    cliente(conn)
    r = datos(api, texto=videos("ABCDEFGHIJKL"))
    assert len([c for c in r["comandos"] if not c.startswith("descartar")]) == 5
    assert "Trae 12 enlaces: revisé 10" in r["texto"]


@pytest.mark.parametrize("falla", ["dominio", "antivirus", "inesperado"])
def test_si_no_se_puede_crear_da_la_linea_con_el_motivo(api, conn, monkeypatch, falla):  # noqa: F811
    cliente(conn)

    def romper(*_args, **_kwargs):
        if falla == "dominio":
            raise links.LinkError("No se pudo resolver el dominio.")
        if falla == "antivirus":
            raise antivirus.AntivirusError("Antivirus sin configurar.")
        raise RuntimeError("secreto")

    destino = (links, "_check_public") if falla == "dominio" else (antivirus, "ensure_ready")
    monkeypatch.setattr(*destino, romper)
    r = datos(api)
    assert r["comandos"] == [f"{VIDEO} cristofer movies 100"]
    assert f"No pedí {VIDEO}" in r["texto"] and "secreto" not in r["texto"]
    assert filas(conn) == [] and api.app.state.store.all_jobs() == []
    assert r["acuse"] is not None


def test_un_audio_adjunto_con_mazo_se_manda_a_pedir_solo(api, conn):  # noqa: F811
    cliente(conn)
    r = datos(api, sube_audios=True, texto="", adjuntos=["foto.png", "Grabación.M4A"], asunto="Podcast")
    assert r["subir"] == [{"indice": 1, "cliente": "cristofer", "mazo": "podcast", "linea": "cristofer__audio.m4a podcast 100"}]
    assert r["comandos"] == [] and "lo pido solo" in r["texto"] and "data\\inbox" not in r["texto"]
    assert r["acuse"] is not None


@pytest.mark.parametrize(("asunto", "vence"), [("Mi video", False), ("Podcast", True)])
def test_un_audio_sin_mazo_o_con_el_periodo_vencido_queda_a_mano(api, conn, asunto, vence):  # noqa: F811
    cliente(conn, **({"prueba": date.today() - timedelta(days=2)} if vence else {}))
    r = datos(api, sube_audios=True, texto="", adjuntos=["Grabación.M4A"], asunto=asunto)
    assert r["subir"] == [] and "data\\inbox como cristofer__audio.m4a" in r["texto"]
    assert r["comandos"] == [f"cristofer__audio.m4a {'MAZO' if asunto == 'Mi video' else 'podcast'} 100"]


def test_el_audio_de_clase_o_de_un_desconocido_no_se_pide(api, conn):  # noqa: F811
    cliente(conn)
    assert datos(api, sube_audios=True, texto="", adjuntos=["a.mp3"], asunto="Algo para clase")["subir"] == []
    assert datos(api, sube_audios=True, texto="", adjuntos=["a.mp3"], asunto="Podcast", de="x@example.com")["subir"] == []


def test_con_muchos_audios_pide_cinco_y_lo_dice(api, conn):  # noqa: F811
    cliente(conn)
    r = datos(api, sube_audios=True, texto="", adjuntos=[f"{i}.mp3" for i in range(7)], asunto="Podcast")
    assert [s["indice"] for s in r["subir"]] == [0, 1, 2, 3, 4] and "Trae 7 audios" in r["texto"]


def test_con_el_workflow_anterior_el_audio_sigue_a_mano(api, conn):  # noqa: F811
    cliente(conn)
    r = datos(api, texto="", adjuntos=["Grabación.M4A"], asunto="Podcast")
    assert r["subir"] == [] and r["comandos"] == ["cristofer__audio.m4a podcast 100"] and "data\\inbox" in r["texto"]


# ------------------------------------------------------------------ POST /contenido/audio (DF3-86)
def subir(api, nombre="Mi Préstamo.M4A", contenido_=b"audio de prueba", codigo="cristofer", mazo="podcast",  # noqa: F811
          headers=HEADERS):
    return api.post("/contenido/audio", headers=headers, data={"cliente": codigo, "mazo": mazo},
                    files={"file": (nombre, contenido_, "audio/mp4")})


def turno(api):  # noqa: F811
    return api.get("/pedidos/turno", headers=HEADERS).json()["pedidos"]


def peticiones(conn):  # noqa: F811
    return conn.execute("SELECT * FROM contenidos WHERE origen = 'audio' ORDER BY id").fetchall()


def test_el_audio_crea_su_peticion_y_encola_la_transcripcion(api, conn):  # noqa: F811
    cid = cliente(conn)
    r = subir(api)
    assert r.status_code == 200, r.text
    fila = peticiones(conn)[0]
    n = fila["id"]
    assert r.json()["comandos"] == [f"descartar {n}"] and f"📥 Petición {n} creada" in r.json()["texto"]
    assert (fila["cliente_id"], fila["estado"], fila["deck_alias"], fila["titulo"]) == (cid, "en_cola", "podcast",
                                                                                       "Mi Préstamo.M4A")
    assert fila["enlace"] == "audio:" + hashlib.sha256(b"audio de prueba").hexdigest()
    job = api.app.state.store.get(fila["trabajo"])
    assert (job.kind, job.client_ref, job.deck, job.n_sentences) == ("adjunto", "cristofer", "podcast", 100)
    assert job.source_name == "cristofer__Mi_Prestamo.m4a"
    assert (api.app.state.store.job_dir(job.job_id) / job.input_file).read_bytes() == b"audio de prueba"


def test_la_peticion_del_audio_sale_por_turno_y_se_puede_descartar(api, conn):  # noqa: F811
    cliente(conn)
    n = int(subir(api).json()["comandos"][0].split()[1])
    assert turno(api) == []
    api.app.state.store.update(peticiones(conn)[0]["trabajo"], status=SUCCEEDED, result_file="transcript.txt")
    pedido = turno(api)[0]
    assert (pedido["pedido_id"], pedido["estado"], pedido["archivo"], pedido["pie"]) == (
        n, "listo", "cristofer__Mi_Prestamo.txt", f"cargar cristofer {n}")
    assert api.post(f"/pedidos/{n}/descartar", headers=HEADERS).status_code == 200
    assert turno(api) == []


def test_el_mismo_audio_no_entra_dos_veces_salvo_que_fallara_y_el_fallo_no_pide_enlace(api, conn):  # noqa: F811
    cliente(conn)
    primero = subir(api).json()["comandos"]
    repetido = subir(api, nombre="otro nombre.mp3").json()
    assert repetido["comandos"] == [] and "Ese audio ya lo pidió" in repetido["texto"]
    api.app.state.store.update(peticiones(conn)[0]["trabajo"], status=FAILED, error="sin voz")
    mensaje = turno(api)[0]["mensaje"]
    assert "Pide al cliente que reenvíe el audio o escribe: descartar" in mensaje
    assert "enlace" not in mensaje and "audio:" not in mensaje
    assert subir(api).json()["comandos"] == primero  # la misma peticion
    assert len(peticiones(conn)) == 1


def test_audios_y_enlaces_comparten_el_limite_del_dia(api, conn):  # noqa: F811
    cliente(conn)
    datos(api, texto=videos("ABCD"))
    assert subir(api).json()["comandos"][0].startswith("descartar ")
    r = subir(api, contenido_=b"otro audio").json()
    assert "Ya lleva 5 enlaces o audios hoy." in r["texto"] and "cristofer__audio.m4a" in r["texto"]
    assert r["comandos"] == ["cristofer__audio.m4a podcast 100"]
    assert len(peticiones(conn)) == 1 and len(list(api.app.state.store.root.iterdir())) == 5


def test_el_audio_se_puede_descartar_con_la_baja(api, conn):  # noqa: F811
    cliente(conn)
    subir(api)
    repo.dar_de_baja(conn, codigo="cristofer")
    assert peticiones(conn)[0]["estado"] == "descartado"


@pytest.mark.parametrize(("cambio", "estado"), [
    ({"headers": {}}, 401), ({"nombre": "a.exe"}, 422), ({"contenido_": b""}, 422),
    ({"mazo": "nada"}, 422), ({"codigo": "../x"}, 422),
])
def test_el_audio_que_no_sirve_no_guarda_nada(api, conn, cambio, estado):  # noqa: F811
    cliente(conn)
    assert subir(api, **cambio).status_code == estado
    assert peticiones(conn) == []


def test_el_audio_demasiado_grande_es_413(api, conn, monkeypatch):  # noqa: F811
    cliente(conn)
    monkeypatch.setenv("MAX_UPLOAD_MB", "1")
    assert subir(api, contenido_=b"x" * (1024 * 1024 + 200_000)).status_code == 413
    assert subir(api, contenido_=b"x" * (1024 * 1024 + 10)).status_code == 413
    assert peticiones(conn) == []


def test_un_cliente_que_no_existe_o_esta_de_baja_no_crea_peticion(api, conn):  # noqa: F811
    cliente(conn, "ana", cedula="002-1234567-9", estado="inactivo")
    for codigo in ("nadie", "ana"):
        r = subir(api, codigo=codigo).json()
        assert r["texto"].startswith("✋ No pedí")
    assert peticiones(conn) == []


def test_un_txt_adjunto_solo_avisa_y_da_el_pie_de_cargar(api, conn):  # noqa: F811
    cliente(conn)
    r = datos(api, texto="el capitulo", adjuntos=["capitulo3.txt"], asunto="Books")
    assert r["comandos"] == ["cargar cristofer"]
    assert "a mano" in r["texto"]
    assert r["acuse"] is not None


def test_un_enlace_de_drive_no_da_linea_pero_si_acuse(api, conn):  # noqa: F811
    cliente(conn)
    r = datos(api, texto="https://drive.google.com/file/d/1/view")
    assert r["comandos"] == []
    assert "Drive" in r["texto"] and r["acuse"] is not None


def test_la_peticion_de_clase_solo_avisa_con_el_texto(api, conn):  # noqa: F811
    cliente(conn)
    r = datos(api, asunto="clase", texto=f"Quiero lo de hoy. Cédula 001-1234567-8 {VIDEO}")
    assert (r["comandos"], r["acuse"]) == ([], None)
    assert "Quiero lo de hoy. Cédula [cédula]" in r["texto"] and "1234567" not in r["texto"]


def test_sin_enlace_ni_adjunto_solo_avisa(api, conn):  # noqa: F811
    cliente(conn)
    r = datos(api, asunto="Pregunta", texto="¿Cuándo llegan? https://otro.example/x")
    assert (r["comandos"], r["acuse"]) == ([], None)
    assert "el asunto no dice el mazo: https://otro.example/x" in r["texto"] and "¿Cuándo llegan?" in r["texto"]


def test_un_remitente_desconocido_no_se_procesa_ni_se_copia_su_texto(api, conn):  # noqa: F811
    cliente(conn)
    r = datos(api, de="nadie@example.com", texto=f"gana dinero {VIDEO}")
    assert (r["comandos"], r["acuse"]) == ([], None)
    assert "ningún cliente registrado" in r["texto"] and "gana dinero" not in r["texto"]


@pytest.mark.parametrize("estado", ["inactivo", "cancelado", "bloqueado"])
def test_un_cliente_no_activo_no_se_atiende(api, conn, estado):  # noqa: F811
    cliente(conn, estado=estado)
    r = datos(api)
    assert (r["comandos"], r["acuse"]) == ([], None)
    assert estado in r["texto"]


def test_con_periodo_vencido_avisa(api, conn):  # noqa: F811
    cliente(conn, prueba=None)
    r = datos(api)
    assert "período vencido" in r["texto"] and r["comandos"] == [f"{VIDEO} cristofer movies 100"]
    assert filas(conn) == []


def test_una_respuesta_automatica_nunca_se_contesta(api, conn):  # noqa: F811
    cliente(conn)
    assert datos(api, automatico=True)["acuse"] is None
    assert datos(api, automatico=True, de="mailer-daemon@googlemail.com")["texto"].startswith("📭 Aviso automático o rebote")


@pytest.mark.parametrize("correo", [
    {"asunto": "mi video"}, {"asunto": "Movies o Podcast"}, {"asunto": "clase"}, {"automatico": True},
    {"de": "nadie@example.com"},
])
def test_sin_mazo_claro_o_sin_cliente_no_guarda_nada(api, conn, correo):  # noqa: F811
    cliente(conn)
    datos(api, **correo)
    assert filas(conn) == [] and api.app.state.store.all_jobs() == []


def test_la_linea_la_acepta_el_formato_del_bot():
    linea = contenido.analizar(contenido.CorreoRecibido(de=CORREO, asunto="Movies", texto=VIDEO),
                               repo.ClienteDeContenido("cristofer", "C", CORREO, "activo", False, False))[1][0]
    assert linea.split(" ") == [VIDEO, "cristofer", "movies", "100"]


# ------------------------------------------------------------------ el fallo se avisa al momento (DF3-87)
@contextmanager
def _misma(conn):  # noqa: F811
    with conn.transaction():
        yield conn


def fallar(api, conn, trabajo, avisos):  # noqa: F811
    """Corre el trabajo con un runner que falla y el aviso real, como hace el hilo del servicio."""
    def runner(job, store):
        raise JobError("No se detecto voz en el audio.")

    worker = Worker(api.app.state.store, {"adjunto": runner, "descargar": runner},
                    al_fallar=lambda job: pedidos.avisar_fallo(lambda: _misma(conn), avisos.append, job))
    worker._process(trabajo)


def test_si_el_audio_falla_se_avisa_al_momento_con_su_descartar(api, conn):  # noqa: F811
    cliente(conn)
    n = int(subir(api).json()["comandos"][0].split()[1])
    avisos = []
    fallar(api, conn, peticiones(conn)[0]["trabajo"], avisos)
    assert avisos == [turno(api)[0]["mensaje"]]  # el mismo texto que saldria con el resumen
    assert avisos[0].startswith(f"❌ Petición {n} de Cliente cristofer") and "reenvíe el audio" in avisos[0]


def test_si_la_descarga_falla_el_aviso_trae_la_linea_para_reenviar(api, conn):  # noqa: F811
    cliente(conn)
    datos(api)
    avisos = []
    fallar(api, conn, filas(conn)[0]["trabajo"], avisos)
    assert len(avisos) == 1 and avisos[0].endswith(f"{VIDEO} cristofer movies 100")


def test_una_peticion_descartada_o_un_trabajo_suelto_no_avisan(api, conn):  # noqa: F811
    cliente(conn)
    n = int(subir(api).json()["comandos"][0].split()[1])
    trabajo = peticiones(conn)[0]["trabajo"]
    api.post(f"/pedidos/{n}/descartar", headers=HEADERS)
    avisos = []
    fallar(api, conn, trabajo, avisos)
    suelto = api.app.state.store.create("descargar", input_file="entrada.mp3")
    fallar(api, conn, suelto.job_id, avisos)
    assert avisos == []


def test_un_aviso_que_revienta_no_detiene_la_cola(api):  # noqa: F811
    store = api.app.state.store
    job = store.create("adjunto", input_file="entrada.mp3")

    def revienta(job):
        raise RuntimeError("sin red")

    def runner(job, store):
        raise ValueError("boom")

    Worker(store, {"adjunto": runner}, al_fallar=revienta)._process(job.job_id)
    assert store.get(job.job_id).status == FAILED


def test_la_app_conecta_el_aviso_al_trabajador(tmp_path):
    avisos = []
    app = create_app(store=JobStore(tmp_path), runners={}, start_worker=False, avisar=avisos.append)
    with TestClient(app):
        assert app.state.worker.al_fallar is not None
