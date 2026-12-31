"""Peticion fallida (DF3-89): reintentarla, o avisar al cliente y cerrarla.

No descarga ni transcribe nada: el trabajador no arranca y las etapas son de mentira.
"""

import pytest

from service import antivirus, pipeline
from service.jobs import FAILED, QUEUED, RUNNING, SUCCEEDED, JobStore
from service.worker import JobError
from tests.test_service_cargar import cargar, contenidos, txt
from tests.test_service_negocio_api import HEADERS, api, api_key, make_client  # noqa: F401  (fixtures)
from tests.test_service_pedidos import (  # noqa: F401
    URL,
    almacen,
    descartar,
    pedir,
    sin_red,
    transcrito,
    turno,
)
from tests.test_service_repo import cliente, conn, test_db  # noqa: F401


def audio(api, contenido=b"ID3-audio", nombre="bank loans.mp3"):  # noqa: F811
    r = api.post("/contenido/audio", data={"cliente": "cristofer", "mazo": "podcast"},
                 files={"file": (nombre, contenido, "audio/mpeg")}, headers=HEADERS)
    assert r.status_code == 200, r.text
    return contenidos(api.app.state.conn_de_prueba)[-1]


@pytest.fixture
def con_cliente(api, conn):  # noqa: F811
    cliente(conn)
    api.app.state.conn_de_prueba = conn
    return conn


def archivo(api, job_id):  # noqa: F811
    job = almacen(api).get(job_id)
    return almacen(api).job_dir(job_id) / job.input_file


def fallar(api, job_id):  # noqa: F811
    almacen(api).update(job_id, status=FAILED, error="No se detecto voz.")


def reintentar(api, numero):  # noqa: F811
    return api.post(f"/pedidos/{numero}/reintentar", headers=HEADERS)


def aviso(api, numero):  # noqa: F811
    return api.get(f"/pedidos/{numero}/aviso", headers=HEADERS)


def avisado(api, numero):  # noqa: F811
    return api.post(f"/pedidos/{numero}/avisado", headers=HEADERS)


def test_piden_la_api_key(api):  # noqa: F811
    assert api.post("/pedidos/1/reintentar").status_code == 401
    assert api.get("/pedidos/1/aviso").status_code == 401
    assert api.post("/pedidos/1/avisado").status_code == 401


def test_el_mensaje_de_fallo_ofrece_las_tres_salidas(api, con_cliente):  # noqa: F811
    f = audio(api)
    fallar(api, f["trabajo"])
    mensaje = turno(api)[0]["mensaje"]
    for orden in ("reintentar", "avisar", "descartar"):
        assert f"escribe: {orden} {f['id']}" in mensaje


def test_reintentar_un_audio_crea_otro_trabajo_con_la_misma_copia(api, con_cliente):  # noqa: F811
    f = audio(api)
    viejo = archivo(api, f["trabajo"])
    fallar(api, f["trabajo"])
    r = reintentar(api, f["id"])
    assert r.status_code == 202 and "Reintentando" in r.json()["mensaje"]
    nuevo = contenidos(con_cliente)[0]["trabajo"]
    job = almacen(api).get(nuevo)
    assert nuevo != f["trabajo"] and (job.kind, job.status, job.deck) == ("adjunto", QUEUED, "podcast")
    assert archivo(api, nuevo).read_bytes() == b"ID3-audio" and not viejo.exists()
    assert job.source_name == almacen(api).get(f["trabajo"]).source_name


def test_reintentar_un_enlace_lo_descarga_de_nuevo(api, con_cliente):  # noqa: F811
    a = pedir(api).json()
    fallar(api, a["job_id"])
    assert reintentar(api, a["pedido_id"]).status_code == 202
    nuevo = contenidos(con_cliente)[0]["trabajo"]
    job = almacen(api).get(nuevo)
    assert (job.kind, job.input_file) == ("descargar", pipeline.DOWNLOAD_AUDIO_NAME)
    assert (almacen(api).job_dir(nuevo) / pipeline.LINK_FILE).read_text(encoding="utf-8") == URL


def test_solo_se_reintenta_o_se_avisa_una_fallida(api, con_cliente):  # noqa: F811
    f = audio(api)
    for r in (reintentar(api, f["id"]), aviso(api, f["id"])):
        assert r.status_code == 409 and r.json()["detail"]["motivo"] == "pedido_no_fallido"
    assert "todavía se está transcribiendo" in aviso(api, f["id"]).json()["detail"]["mensaje"]
    for r in (reintentar(api, 999), aviso(api, 999), avisado(api, 999)):
        assert r.status_code == 404


def test_sin_la_copia_del_audio_no_se_reintenta_y_dice_que_avise(api, con_cliente):  # noqa: F811
    f = audio(api)
    archivo(api, f["trabajo"]).unlink()
    fallar(api, f["trabajo"])
    r = reintentar(api, f["id"])
    assert r.status_code == 409 and f"avisar {f['id']}" in r.json()["detail"]["mensaje"]
    assert contenidos(con_cliente)[0]["trabajo"] == f["trabajo"]


def test_el_antivirus_apagado_no_deja_reintentar(api, con_cliente, monkeypatch):  # noqa: F811
    f = audio(api)
    fallar(api, f["trabajo"])

    def sin_antivirus():
        raise antivirus.AntivirusError("no hay antivirus")

    monkeypatch.setattr(antivirus, "ensure_ready", sin_antivirus)
    assert reintentar(api, f["id"]).status_code == 503
    assert archivo(api, f["trabajo"]).exists()


def test_el_correo_al_cliente_nombra_lo_que_mando(api, con_cliente):  # noqa: F811
    f = audio(api)
    fallar(api, f["trabajo"])
    r = aviso(api, f["id"]).json()
    assert (r["email"], r["asunto"]) == ("cristofer@example.com", "No pudimos procesar tu contenido")
    assert r["texto"].startswith("Hola Cliente cristofer. Por alguna razón no pudimos procesar el audio o video que nos enviaste: «bank loans.mp3». Puede ser por derechos de autor u otra cosa.")
    assert "envíanos otro" in r["texto"] and "{" not in r["texto"]
    assert contenidos(con_cliente)[0]["estado"] == "en_cola" and archivo(api, f["trabajo"]).exists()  # pedirlo no cambia nada


def entregar(api, job_id, texto="hola que tal"):  # noqa: F811
    carpeta = almacen(api).job_dir(job_id)
    (carpeta / "transcripcion.txt").write_text(texto + "\n", encoding="utf-8")
    almacen(api).update(job_id, status=SUCCEEDED, result_file="transcripcion.txt")
    pedido = turno(api)[0]
    assert api.post(f"/pedidos/{pedido['pedido_id']}/entregado", headers=HEADERS).status_code == 200
    return pedido


def test_si_el_txt_no_sirve_se_puede_avisar_aunque_ya_se_entrego(api, con_cliente):  # noqa: F811
    f = audio(api)
    assert entregar(api, f["trabajo"])["palabras"] == 3
    r = aviso(api, f["id"])
    assert r.status_code == 200 and "«bank loans.mp3»" in r.json()["texto"]  # el nombre del archivo, no el interno
    assert reintentar(api, f["id"]).status_code == 409
    assert avisado(api, f["id"]).status_code == 200
    assert contenidos(con_cliente)[0]["estado"] == "descartado"


def test_con_las_oraciones_cargadas_ya_no_se_puede_avisar(api, con_cliente):  # noqa: F811
    f = audio(api)
    entregar(api, f["trabajo"])
    assert cargar(api, pie=f"cargar cristofer {f['id']}", oraciones=txt(3, mazo="podcast")).status_code == 200
    assert aviso(api, f["id"]).status_code == 404


def test_el_correo_de_un_enlace_lleva_el_enlace(api, con_cliente):  # noqa: F811
    a = pedir(api).json()
    fallar(api, a["job_id"])
    assert f"«{URL}»" in aviso(api, a["pedido_id"]).json()["texto"]


def test_avisado_cierra_la_peticion_y_borra_el_audio(api, con_cliente):  # noqa: F811
    f = audio(api)
    copia = archivo(api, f["trabajo"])
    fallar(api, f["trabajo"])
    r = avisado(api, f["id"])
    assert r.status_code == 200 and r.json()["mensaje"] == f"Cerré la petición {f['id']}."
    assert contenidos(con_cliente)[0]["estado"] == "descartado" and not copia.exists()
    assert turno(api) == [] and avisado(api, f["id"]).status_code == 404


@pytest.mark.parametrize("cerrar", ["descartar", "baja", "cargar", "reenvio"])
def test_el_audio_guardado_se_borra_al_resolver_la_peticion(api, con_cliente, cerrar):  # noqa: F811
    f = audio(api)
    copia = archivo(api, f["trabajo"])
    fallar(api, f["trabajo"])
    if cerrar == "descartar":
        assert descartar(api, f["id"]).status_code == 200
    elif cerrar == "baja":
        assert api.post("/clientes/cristofer/baja", headers=HEADERS).status_code == 200
    elif cerrar == "cargar":
        assert cargar(api, pie=f"cargar cristofer {f['id']}", oraciones=txt(3, mazo="podcast")).status_code == 200
    else:
        de_nuevo = audio(api)
        assert de_nuevo["id"] == f["id"] and archivo(api, de_nuevo["trabajo"]).exists()
    assert not copia.exists()


# ------------------------------------------------------------------ etapas
def trabajo(tmp_path):
    store = JobStore(tmp_path / "jobs")
    job = store.create("adjunto", client_ref="a014", language="en", input_file="entrada.mp3")
    ruta = store.job_dir(job.job_id) / "entrada.mp3"
    ruta.write_bytes(b"x")
    return store, job, ruta


def test_si_la_transcripcion_de_un_adjunto_falla_el_audio_se_guarda(tmp_path):
    store, job, ruta = trabajo(tmp_path)
    with pytest.raises(JobError):
        pipeline.adjunto_runner(job, store, stage_runner=lambda *a: 1, scanner=lambda r: "off")
    assert ruta.exists()


def test_un_adjunto_interrumpido_por_apagar_el_servicio_conserva_su_audio(tmp_path):
    store, job, ruta = trabajo(tmp_path)
    store.update(job.job_id, status=RUNNING)
    assert JobStore(tmp_path / "jobs").get(job.job_id).status == FAILED and ruta.exists()


def test_borrar_audio_no_toca_un_trabajo_que_no_fallo(tmp_path):
    store, job, ruta = trabajo(tmp_path)
    store.borrar_audio(job.job_id)
    store.update(job.job_id, status=SUCCEEDED)
    store.borrar_audio(job.job_id)
    store.borrar_audio(None)
    assert ruta.exists()
