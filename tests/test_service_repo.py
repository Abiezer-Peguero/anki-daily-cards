"""Pruebas del acceso a la base de datos (DF3-3, DF3-8 a DF3-11, DF3-13, DF3-20, DF3-27 a DF3-31, DF3-33, DF3-34).

Usan una base APARTE, `anki_test`, dentro del mismo Postgres del compose: se crea con el DDL de db/init, se borra
al terminar y nunca toca la base real. Si no hay Postgres (contenedor apagado o sin POSTGRES_PASSWORD) las pruebas
se OMITEN con un aviso en vez de fallar. Todas las pruebas corren dentro de una transaccion que se deshace.
"""
from datetime import date, datetime, timedelta
from pathlib import Path

import psycopg
import pytest
from psycopg.rows import dict_row

from anki_pipeline.sentences import parse_sentences_file
from anki_pipeline import config
from service import db, repo, settings
from service.cedula import hmac_cedula
from service.settings import ConfigError

TEST_DB = "anki_test"
SCHEMA = Path(__file__).resolve().parents[1] / "db" / "init" / "001_schema.sql"
KEY = b"k" * 32


def nombre_de_prueba_seguro(real: str) -> str:
    """La base de pruebas se borra al terminar: se niega a correr si la base real se llama igual."""
    if real == TEST_DB:
        raise RuntimeError(f"POSTGRES_DB se llama {TEST_DB}: las pruebas borrarian la base real.")
    return TEST_DB


def test_se_niega_a_correr_si_la_base_real_se_llama_como_la_de_pruebas():
    with pytest.raises(RuntimeError):
        nombre_de_prueba_seguro("anki_test")
    assert nombre_de_prueba_seguro("anki_negocio") == "anki_test"


@pytest.fixture(scope="session")
def test_db():
    settings.load_env()
    nombre = nombre_de_prueba_seguro(db.real_db_name())
    try:
        admin = psycopg.connect(**db.connection_kwargs("postgres"), autocommit=True)
    except (ConfigError, psycopg.OperationalError) as exc:
        pytest.skip(f"No hay Postgres para estas pruebas ({type(exc).__name__}): corre 'docker compose up -d --wait'.")
    with admin:
        admin.execute(f"DROP DATABASE IF EXISTS {nombre} WITH (FORCE)")
        admin.execute(f"CREATE DATABASE {nombre}")
        try:
            with psycopg.connect(**db.connection_kwargs(nombre), autocommit=True) as c:
                c.execute(SCHEMA.read_text(encoding="utf-8"))
            yield nombre
        finally:
            admin.execute(f"DROP DATABASE IF EXISTS {nombre} WITH (FORCE)")


@pytest.fixture
def conn(test_db):
    c = psycopg.connect(**db.connection_kwargs(test_db), row_factory=dict_row)
    try:
        yield c
    finally:
        c.rollback()
        c.close()


# ------------------------------------------------------------------ ayudas
def cliente(conn, codigo="cristofer", cedula="001-1234567-8", n=10, email=None, estado=None, prueba="si"):
    """`prueba="si"`: con la prueba gratis vigente (DF3-34), para que casi todas las pruebas tengan cobertura."""
    cid = repo.crear_cliente(
        conn, codigo=codigo, nombre=f"Cliente {codigo}", email=email or f"{codigo}@example.com",
        cedula=cedula, plan="unico", clave_hmac=KEY, oraciones_por_lote=n,
        prueba_hasta=date.today() + timedelta(days=30) if prueba == "si" else prueba,  # noqa: DTZ011
    )
    if estado:
        conn.execute("UPDATE clientes SET estado = %s WHERE id = %s", (estado, cid))
    return cid


def contenido(conn, cliente_id, total, alias="aula", titulo="tema"):
    cid = repo.crear_contenido(conn, cliente_id=cliente_id, titulo=titulo, origen="texto", deck_alias=alias)
    repo.cargar_oraciones(conn, cid, [(f"Sentence {i}.", f"Oracion {i}.") for i in range(1, total + 1)])
    return cid


def enviar_todo(conn, cliente_id, codigo):
    """Genera y marca como enviados todos los lotes hasta que no quede nada. Devuelve (desde, hasta, cierra)."""
    rangos = []
    while (lote := repo.siguiente_lote(conn, cliente_id)) is not None:
        repo.marcar_enviado(conn, codigo, lote.numero_lote)
        rangos.append((lote.desde_pos, lote.hasta_pos, lote.cierra_contenido))
        assert len(rangos) < 100  # corta un bucle infinito si algo falla
    return rangos


def estado_de(conn, tabla, id_):
    return conn.execute(f"SELECT estado FROM {tabla} WHERE id = %s", (id_,)).fetchone()["estado"]


# ------------------------------------------------------------------ conexion
def test_connect_confirma_sin_error_y_deshace_con_error(test_db):
    try:
        with db.connect(test_db) as c:
            c.execute("INSERT INTO mensajes (clave, texto) VALUES ('zz_confirma', 'x')")
        with pytest.raises(RuntimeError), db.connect(test_db) as c:
            c.execute("INSERT INTO mensajes (clave, texto) VALUES ('zz_deshace', 'x')")
            raise RuntimeError("falla a proposito")
        with db.connect(test_db) as c:
            claves = {r["clave"] for r in c.execute("SELECT clave FROM mensajes WHERE clave LIKE 'zz\\_%'")}
        assert claves == {"zz_confirma"}
    finally:
        with db.connect(test_db) as c:
            c.execute("DELETE FROM mensajes WHERE clave LIKE 'zz\\_%'")


# ------------------------------------------------------------------ clientes
def test_crear_cliente_guarda_en_minusculas_y_solo_el_hmac(conn):
    cid = repo.crear_cliente(
        conn, codigo=" Cristofer ", nombre="Cristofer P.", email="Cristofer@Example.COM",
        cedula="001-1234567-8", plan="Unico", clave_hmac=KEY,
    )
    fila = conn.execute("SELECT * FROM clientes WHERE id = %s", (cid,)).fetchone()
    assert fila["codigo"] == "cristofer" and fila["email"] == "cristofer@example.com"
    assert fila["cedula_hmac"] == hmac_cedula("00112345678", KEY)
    assert all("00112345678" not in str(valor) for valor in fila.values())  # la cedula no esta en ningun campo
    assert fila["oraciones_por_lote"] == 10 and fila["estado"] == "activo"


def test_misma_cedula_en_otro_formato_se_rechaza(conn):
    cliente(conn, "ana", cedula="001-1234567-8")
    with pytest.raises(repo.RegistroError) as exc:
        cliente(conn, "luis", cedula="00112345678")
    assert exc.value.campo == "cedula"
    assert conn.execute("SELECT count(*) AS n FROM clientes").fetchone()["n"] == 1  # y la conexion sigue sirviendo


def test_codigo_y_email_repetidos_se_rechazan(conn):
    cliente(conn, "ana", cedula="00100000001", email="ana@example.com")
    with pytest.raises(repo.RegistroError) as exc:
        cliente(conn, "ANA", cedula="00100000002", email="otra@example.com")
    assert exc.value.campo == "codigo"
    with pytest.raises(repo.RegistroError) as exc:
        cliente(conn, "luis", cedula="00100000003", email="ANA@example.com")
    assert exc.value.campo == "email"


@pytest.mark.parametrize("campo, kwargs", [
    ("codigo", {"codigo": "jose perez"}),
    ("email", {"email": "sin-arroba"}),
    ("oraciones_por_lote", {"n": 0}),
])
def test_datos_invalidos_dicen_cual_campo(conn, campo, kwargs):
    with pytest.raises(repo.RegistroError) as exc:
        cliente(conn, **{"codigo": "ana", **kwargs})
    assert exc.value.campo == campo


def test_cedula_invalida_y_plan_inexistente(conn):
    with pytest.raises(repo.RegistroError) as exc:
        cliente(conn, "ana", cedula="123")
    assert exc.value.campo == "cedula"
    with pytest.raises(repo.RegistroError) as exc:
        repo.crear_cliente(conn, codigo="ana", nombre="Ana", email="ana@example.com", cedula="00112345678",
                           plan="premium", clave_hmac=KEY)
    assert exc.value.campo == "plan"


def test_clientes_activos_solo_lista_los_activos(conn):
    a = cliente(conn, "ana", cedula="00100000001")
    cliente(conn, "luis", cedula="00100000002", estado="bloqueado")
    c = cliente(conn, "rosa", cedula="00100000003")
    assert repo.clientes_activos(conn) == [a, c]


# ------------------------------------------------------------------ contenidos y cola (DF3-33)
def test_un_cliente_puede_mandar_varios_contenidos_y_quedan_en_cola(conn):
    cid = cliente(conn)
    ids = [repo.crear_contenido(conn, cliente_id=cid, titulo=f"c{i}", origen="texto", deck_alias="aula")
           for i in range(3)]
    assert len(set(ids)) == 3
    assert conn.execute("SELECT count(*) AS n FROM contenidos WHERE estado = 'en_cola'").fetchone()["n"] == 3


def test_varios_clientes_y_contenido_de_clase_se_aceptan(conn):
    a = cliente(conn, "ana", cedula="00100000001")
    b = cliente(conn, "luis", cedula="00100000002")
    contenido(conn, a, 12)
    contenido(conn, b, 12)
    contenido(conn, None, 12, titulo="clase 1")
    contenido(conn, None, 12, titulo="clase 2")


def registrado_antes(conn, codigo="cristofer", cedula="001-1234567-8"):
    cid = cliente(conn, codigo, cedula=cedula)
    conn.execute("UPDATE clientes SET registrado_en = now() - interval '10 days' WHERE id = %s", (cid,))
    return cid


def test_al_completar_un_contenido_el_cliente_puede_mandar_otro(conn):
    cid = cliente(conn)
    propio = contenido(conn, cid, 12)
    enviar_todo(conn, cid, "cristofer")
    assert estado_de(conn, "contenidos", propio) == "completado"
    contenido(conn, cid, 12, titulo="segundo")


def test_contenido_invalido_dice_cual_restriccion(conn):
    cid = cliente(conn)
    with pytest.raises(ValueError):
        repo.crear_contenido(conn, cliente_id=cid, titulo="x", origen="enlace", deck_alias="aula")  # sin enlace
    with pytest.raises(ValueError):
        repo.crear_contenido(conn, cliente_id=cid, titulo="x", origen="video", deck_alias="aula")
    with pytest.raises(repo.ClienteNoExiste):
        repo.crear_contenido(conn, cliente_id=999999, titulo="x", origen="texto", deck_alias="aula")


# ------------------------------------------------------------------ oraciones
def test_cargar_oraciones_numera_desde_1_y_deja_el_contenido_listo(conn):
    cid = cliente(conn)
    con = repo.crear_contenido(conn, cliente_id=cid, titulo="t", origen="texto", deck_alias="aula")
    assert estado_de(conn, "contenidos", con) == "en_cola"
    assert repo.cargar_oraciones(conn, con, [("Hello there.", "Hola."), (" How are you? ", " Como estas? ")]) == 2
    filas = conn.execute("SELECT posicion, ingles, espanol FROM oraciones WHERE contenido_id = %s ORDER BY posicion", (con,)).fetchall()
    assert [(f["posicion"], f["ingles"], f["espanol"]) for f in filas] == [
        (1, "Hello there.", "Hola."), (2, "How are you?", "Como estas?"),
    ]
    assert estado_de(conn, "contenidos", con) == "listo"


@pytest.mark.parametrize("pares", [
    [],
    [("", "Hola.")],
    [("Hello.", "  ")],
    [("Hello | there.", "Hola.")],
    [("Hello.", "Hola | alla.")],
])
def test_cargar_oraciones_invalidas_no_guarda_nada(conn, pares):
    cid = cliente(conn)
    con = repo.crear_contenido(conn, cliente_id=cid, titulo="t", origen="texto", deck_alias="aula")
    with pytest.raises(ValueError):
        repo.cargar_oraciones(conn, con, pares)
    assert conn.execute("SELECT count(*) AS n FROM oraciones").fetchone()["n"] == 0
    assert estado_de(conn, "contenidos", con) == "en_cola"


def test_no_se_cargan_oraciones_dos_veces(conn):
    cid = cliente(conn)
    con = contenido(conn, cid, 5)
    with pytest.raises(ValueError):
        repo.cargar_oraciones(conn, con, [("Another one.", "Otra.")])
    with pytest.raises(ValueError):
        repo.cargar_oraciones(conn, 999999, [("Hello.", "Hola.")])


# ------------------------------------------------------------------ lotes (DF3-10)
def test_75_oraciones_en_lotes_de_10(conn):
    cid = cliente(conn, n=10)
    con = contenido(conn, cid, 75)
    rangos = enviar_todo(conn, cid, "cristofer")
    assert rangos == [(1, 10, False), (11, 20, False), (21, 30, False), (31, 40, False), (41, 50, False),
                      (51, 60, False), (61, 75, True)]
    assert estado_de(conn, "contenidos", con) == "completado"
    numeros = [r["numero_lote"] for r in conn.execute("SELECT numero_lote FROM entregas ORDER BY numero_lote")]
    assert numeros == [1, 2, 3, 4, 5, 6, 7]
    assert repo.siguiente_lote(conn, cid) is None


def test_70_oraciones_en_lotes_de_15(conn):
    cid = cliente(conn, n=15)
    contenido(conn, cid, 70)
    assert enviar_todo(conn, cid, "cristofer") == [(1, 15, False), (16, 30, False), (31, 45, False), (46, 70, True)]


def test_cada_cliente_tiene_su_propio_tamano_de_lote(conn):
    a = cliente(conn, "ana", cedula="00100000001", n=10)
    b = cliente(conn, "luis", cedula="00100000002", n=15)
    contenido(conn, a, 40)
    contenido(conn, b, 40)
    assert repo.siguiente_lote(conn, a).n_oraciones == 10
    assert repo.siguiente_lote(conn, b).n_oraciones == 15


def test_menos_de_un_lote_se_envia_como_ultimo(conn):
    cid = cliente(conn, n=10)
    contenido(conn, cid, 7)
    assert enviar_todo(conn, cid, "cristofer") == [(1, 7, True)]


def test_los_datos_del_pie_del_mensaje(conn):
    cid = cliente(conn, n=10)
    contenido(conn, cid, 75)
    primero = repo.siguiente_lote(conn, cid)
    assert (primero.codigo, primero.cliente_id, primero.numero_lote) == ("cristofer", cid, 1)
    assert (primero.indice_en_contenido, primero.total_lotes_contenido, primero.faltan_despues) == (1, 7, 65)
    repo.marcar_enviado(conn, "cristofer", 1)
    for _ in range(5):
        lote = repo.siguiente_lote(conn, cid)
        repo.marcar_enviado(conn, "cristofer", lote.numero_lote)
    ultimo = repo.siguiente_lote(conn, cid)
    assert (ultimo.indice_en_contenido, ultimo.total_lotes_contenido, ultimo.faltan_despues) == (7, 7, 0)
    assert ultimo.cierra_contenido and ultimo.n_oraciones == 15


def test_lote_sin_enviar_no_se_regenera(conn):
    cid = cliente(conn)
    contenido(conn, cid, 40)
    uno = repo.siguiente_lote(conn, cid)
    otra_vez = repo.siguiente_lote(conn, cid)
    assert uno.ya_generado is False and otra_vez.ya_generado is True
    assert otra_vez.entrega_id == uno.entrega_id
    assert conn.execute("SELECT count(*) AS n FROM entregas").fetchone()["n"] == 1
    repo.marcar_enviado(conn, "cristofer", uno.numero_lote)
    assert repo.siguiente_lote(conn, cid).numero_lote == 2


def test_cliente_que_no_esta_activo_no_recibe_lotes(conn):
    cid = cliente(conn, estado="bloqueado")
    contenido(conn, cid, 40)
    assert repo.siguiente_lote(conn, cid) is None
    with pytest.raises(repo.ClienteNoExiste):
        repo.siguiente_lote(conn, 999999)


def test_sin_contenido_no_hay_lote(conn):
    assert repo.siguiente_lote(conn, cliente(conn)) is None


def test_el_contenido_sin_oraciones_todavia_no_cuenta(conn):
    cid = cliente(conn)
    repo.crear_contenido(conn, cliente_id=cid, titulo="t", origen="texto", deck_alias="aula")
    assert repo.siguiente_lote(conn, cid) is None


# ------------------------------------------------------------------ enviar <codigo> <lote> (DF3-8)
def test_marcar_enviado_deja_fecha_y_estado(conn):
    cid = cliente(conn)
    contenido(conn, cid, 40)
    lote = repo.siguiente_lote(conn, cid)
    enviado = repo.marcar_enviado(conn, "CRISTOFER", lote.numero_lote)  # el codigo no distingue mayusculas
    assert enviado.estado == "enviado" and enviado.entrega_id == lote.entrega_id
    fila = conn.execute("SELECT estado, enviado_en FROM entregas WHERE id = %s", (lote.entrega_id,)).fetchone()
    assert fila["estado"] == "enviado" and fila["enviado_en"] is not None


def test_no_se_envia_dos_veces_ni_un_lote_que_no_existe(conn):
    cid = cliente(conn)
    contenido(conn, cid, 40)
    lote = repo.siguiente_lote(conn, cid)
    repo.marcar_enviado(conn, "cristofer", lote.numero_lote)
    with pytest.raises(repo.LoteYaEnviado):
        repo.marcar_enviado(conn, "cristofer", lote.numero_lote)
    with pytest.raises(repo.LoteNoExiste):
        repo.marcar_enviado(conn, "cristofer", 99)
    with pytest.raises(repo.ClienteNoExiste):
        repo.marcar_enviado(conn, "nadie", 1)


def test_el_lote_de_un_cliente_no_se_envia_con_el_codigo_de_otro(conn):
    a = cliente(conn, "ana", cedula="00100000001")
    cliente(conn, "luis", cedula="00100000002")
    contenido(conn, a, 40)
    lote = repo.siguiente_lote(conn, a)
    with pytest.raises(repo.LoteNoExiste):
        repo.marcar_enviado(conn, "luis", lote.numero_lote)


# ------------------------------------------------------------------ el .txt (DF3-3, DF3-9)
def test_el_txt_se_lee_con_el_lector_de_siempre(conn, tmp_path):
    cid = cliente(conn, n=10)
    contenido(conn, cid, 25, alias="blogs")
    lote = repo.siguiente_lote(conn, cid)
    texto = repo.armar_txt(conn, lote.entrega_id)
    assert texto.startswith("@deck: blogs\n") and texto.endswith("\n")
    archivo = tmp_path / "lote.txt"
    archivo.write_text(texto, encoding="utf-8")
    pares, avisos = parse_sentences_file(archivo)
    assert avisos == []
    assert [(p.english, p.spanish) for p in pares] == [(f"Sentence {i}.", f"Oracion {i}.") for i in range(1, 11)]


def test_el_ultimo_lote_trae_todo_el_sobrante(conn):
    cid = cliente(conn, n=10)
    contenido(conn, cid, 15)
    lote = repo.siguiente_lote(conn, cid)
    assert lote.n_oraciones == 15
    assert repo.armar_txt(conn, lote.entrega_id).count(" | ") == 15
    with pytest.raises(repo.LoteNoExiste):
        repo.armar_txt(conn, 999999)


# ------------------------------------------------------------------ contenido de clase y orden de llegada (DF3-13, DF3-20, DF3-31)
def test_cliente_nuevo_no_recibe_el_contenido_de_clase_anterior_a_su_registro(conn):
    antiguo = cliente(conn, "antiguo", cedula="00100000001")
    conn.execute("UPDATE clientes SET registrado_en = now() - interval '10 days' WHERE id = %s", (antiguo,))
    viejo = contenido(conn, None, 20, titulo="clase vieja")
    conn.execute("UPDATE contenidos SET recibido_en = now() - interval '5 days' WHERE id = %s", (viejo,))
    nuevo = cliente(conn, "nuevo", cedula="00100000002")
    assert repo.siguiente_lote(conn, nuevo) is None
    assert repo.siguiente_lote(conn, antiguo).contenido_id == viejo
    reciente = contenido(conn, None, 20, titulo="clase nueva")
    assert repo.siguiente_lote(conn, nuevo).contenido_id == reciente


def test_el_contenido_de_clase_nunca_se_completa_para_todos(conn):
    cid = cliente(conn)
    conn.execute("UPDATE clientes SET registrado_en = now() - interval '10 days' WHERE id = %s", (cid,))
    clase = contenido(conn, None, 20, titulo="clase")
    assert enviar_todo(conn, cid, "cristofer") == [(1, 10, False), (11, 20, True)]
    assert estado_de(conn, "contenidos", clase) == "listo"
    otro = cliente(conn, "otro", cedula="00100000002")
    conn.execute("UPDATE clientes SET registrado_en = now() - interval '10 days' WHERE id = %s", (otro,))
    assert repo.siguiente_lote(conn, otro).contenido_id == clase  # los demas todavia lo reciben completo


# ------------------------------------------------------------------ mensajes fijos (DF3-11, DF3-18)
def test_mensajes_fijos_reemplazan_el_nombre(conn):
    assert "Ana" in repo.mensaje(conn, "correo_cuerpo", "Ana") and "{nombre}" not in repo.mensaje(conn, "correo_cuerpo", "Ana")
    # DF3-42: el aviso de ultimo lote va como segundo parrafo del correo (que ya saluda): sin saludo propio y solo pide un enlace
    ultimo = repo.mensaje(conn, "ultimo_lote", "Ana")
    assert "{nombre}" not in ultimo and not ultimo.startswith("Hola") and "audio" not in ultimo.lower() and "enlace" in ultimo
    # P37 / DF3-33: el contenido nuevo nunca se rechaza, queda en la cola; el mensaje va solo, por eso lleva su propio saludo
    cola = repo.mensaje(conn, "contenido_en_cola", "Luis")
    assert cola.startswith("Hola Luis.") and "{nombre}" not in cola and "cola" in cola and "antes de solicitar" not in cola
    with pytest.raises(LookupError):
        repo.mensaje(conn, "no_existe", "Ana")


# ------------------------------------------------------------------ la cola del cliente (DF3-13, DF3-31, DF3-33)
def con_llegada(conn, contenido_id, hace):
    conn.execute("UPDATE contenidos SET recibido_en = now() - %s::interval WHERE id = %s", (hace, contenido_id))


def lotes_de(conn, cliente_id, codigo):
    """Genera y envia todo lo que toque. Devuelve (contenido_id, desde, hasta, numero_lote) de cada lote."""
    salida = []
    while (lote := repo.siguiente_lote(conn, cliente_id)) is not None:
        repo.marcar_enviado(conn, codigo, lote.numero_lote)
        salida.append((lote.contenido_id, lote.desde_pos, lote.hasta_pos, lote.numero_lote))
        assert len(salida) < 100
    return salida


def test_la_cola_del_cliente_se_entrega_en_orden_de_llegada(conn):
    cid = cliente(conn, n=10)
    a = contenido(conn, cid, 12, titulo="a")
    con_llegada(conn, a, "3 days")
    b = contenido(conn, cid, 25, titulo="b")
    con_llegada(conn, b, "2 days")
    c = contenido(conn, cid, 7, titulo="c")
    con_llegada(conn, c, "1 day")
    assert lotes_de(conn, cid, "cristofer") == [(a, 1, 12, 1), (b, 1, 10, 2), (b, 11, 25, 3), (c, 1, 7, 4)]
    assert [estado_de(conn, "contenidos", x) for x in (a, b, c)] == ["completado"] * 3


def test_el_siguiente_contenido_no_empieza_hasta_terminar_el_anterior(conn):
    cid = cliente(conn, n=10)
    a = contenido(conn, cid, 25, titulo="a")
    con_llegada(conn, a, "2 days")
    b = contenido(conn, cid, 25, titulo="b")
    con_llegada(conn, b, "1 day")
    primero = repo.siguiente_lote(conn, cid)
    repo.marcar_enviado(conn, "cristofer", primero.numero_lote)
    segundo = repo.siguiente_lote(conn, cid)
    assert (primero.contenido_id, segundo.contenido_id) == (a, a)  # sigue con a aunque b ya esta listo
    assert estado_de(conn, "contenidos", b) == "listo"


def test_clase_y_propio_comparten_la_cola_por_orden_de_llegada(conn):
    cid = registrado_antes(conn)
    clase = contenido(conn, None, 12, titulo="clase")
    con_llegada(conn, clase, "3 days")
    propio = contenido(conn, cid, 12, titulo="propio")
    con_llegada(conn, propio, "2 days")
    clase2 = contenido(conn, None, 12, titulo="clase 2")
    con_llegada(conn, clase2, "1 day")
    assert [x[0] for x in lotes_de(conn, cid, "cristofer")] == [clase, propio, clase2]


def test_un_contenido_listo_no_espera_a_uno_anterior_que_aun_no_tiene_oraciones(conn):
    # decision de Claude, revisable: un contenido sin procesar no frena al cliente
    cid = cliente(conn)
    a = repo.crear_contenido(conn, cliente_id=cid, titulo="a", origen="texto", deck_alias="aula")
    con_llegada(conn, a, "2 days")
    b = contenido(conn, cid, 12, titulo="b")
    con_llegada(conn, b, "1 day")
    assert repo.siguiente_lote(conn, cid).contenido_id == b


# ------------------------------------------------------------------ limite de pago (DF3-34)
DIA = date(2026, 12, 1)  # un dia fijo: estas pruebas pasan `hoy` y no dependen del reloj


def pago(conn, cliente_id, cuando, monto=850):
    conn.execute("INSERT INTO pagos (cliente_id, pagado_en, monto) VALUES (%s, %s, %s)", (cliente_id, cuando, monto))


def cliente_con_prueba_hasta(conn, hasta, n=10, codigo="cristofer"):
    cid = cliente(conn, codigo, n=n, prueba=hasta)
    return cid


def test_sin_prueba_ni_pagos_no_hay_cobertura_ni_lote(conn):
    cid = cliente(conn, prueba=None)
    contenido(conn, cid, 12)
    assert repo.vence_el(conn, cid) is None
    assert repo.siguiente_lote(conn, cid, hoy=DIA) is None
    assert conn.execute("SELECT count(*) AS n FROM entregas").fetchone()["n"] == 0


def test_vence_el_de_un_cliente_que_no_existe(conn):
    with pytest.raises(repo.ClienteNoExiste):
        repo.vence_el(conn, 999999)


def test_un_pago_del_precio_del_plan_da_cobertura(conn):
    cid = cliente(conn, prueba=None)
    contenido(conn, cid, 12)
    pago(conn, cid, "2026-12-01 10:00-04")
    assert repo.vence_el(conn, cid) == date(2027, 1, 1)
    assert repo.siguiente_lote(conn, cid, hoy=date(2026, 12, 31)) is not None


def test_un_pago_menor_al_precio_no_cuenta(conn):
    cid = cliente(conn, prueba=None)
    pago(conn, cid, "2026-12-01 10:00-04", monto=849.99)
    assert repo.vence_el(conn, cid) is None


def test_un_pago_de_varios_meses_suma_todos_sus_meses(conn):
    cid = cliente(conn, prueba=None)
    pago(conn, cid, "2026-12-01 10:00-04", monto=1700)  # dos veces el precio: dic y ene
    assert repo.vence_el(conn, cid) == date(2027, 2, 1)
    pago(conn, cid, "2026-12-20 10:00-04", monto=2550)  # tres meses mas, desde el fin del periodo vigente
    assert repo.vence_el(conn, cid) == date(2027, 5, 1)


def test_el_sobrante_de_un_pago_que_no_llega_a_otro_mes_no_suma(conn):
    cid = cliente(conn, prueba=None)
    pago(conn, cid, "2026-12-01 10:00-04", monto=1699.99)  # un mes y casi otro: por ahora cuenta un mes
    assert repo.vence_el(conn, cid) == date(2027, 1, 1)


def test_los_pagos_de_otro_cliente_o_sin_cliente_no_cuentan(conn):
    cid = cliente(conn, "ana", cedula="001-1234567-8", prueba=None)
    otro = cliente(conn, "luis", cedula="002-1234567-9", prueba=None)
    pago(conn, otro, "2026-12-01 10:00-04")
    pago(conn, None, "2026-12-01 10:00-04")  # pago del banco que aun no se enlazo a nadie (P2)
    assert repo.vence_el(conn, cid) is None
    assert repo.vence_el(conn, otro) == date(2027, 1, 1)


def test_el_dia_del_pago_se_cuenta_en_la_hora_del_negocio(conn):
    cid = cliente(conn, prueba=None)
    pago(conn, cid, "2026-12-16 02:00+00")  # en UTC ya es 16 dic, en Santo Domingo todavia es 15 dic a las 22:00
    assert repo.vence_el(conn, cid) == date(2027, 1, 15)


def test_la_prueba_y_un_pago_anticipado_se_encadenan(conn):
    cid = cliente(conn, prueba=date(2026, 12, 31))
    assert repo.vence_el(conn, cid) == date(2027, 1, 1)
    pago(conn, cid, "2026-12-20 12:00-04")
    assert repo.vence_el(conn, cid) == date(2027, 2, 1)


def test_vencido_no_genera_lote_aunque_falten_y_al_pagar_sigue_donde_se_quedo(conn):
    cid = cliente_con_prueba_hasta(conn, date(2026, 12, 10))
    c = contenido(conn, cid, 30)
    primero = repo.siguiente_lote(conn, cid, hoy=date(2026, 12, 10))  # el ultimo dia de la prueba todavia cubre
    assert (primero.numero_lote, primero.desde_pos, primero.hasta_pos) == (1, 1, 10)
    repo.marcar_enviado(conn, "cristofer", 1, hoy=date(2026, 12, 10))
    assert repo.siguiente_lote(conn, cid, hoy=date(2026, 12, 11)) is None  # vencio: faltan 2 lotes y no sale ninguno
    assert estado_de(conn, "contenidos", c) == "listo"  # la cola se conserva
    pago(conn, cid, "2026-12-15 09:00-04")
    segundo = repo.siguiente_lote(conn, cid, hoy=date(2026, 12, 15))
    assert (segundo.numero_lote, segundo.desde_pos, segundo.hasta_pos) == (2, 11, 20)


def test_un_lote_generado_sin_enviar_tampoco_sale_con_el_periodo_vencido(conn):
    cid = cliente_con_prueba_hasta(conn, date(2026, 12, 10))
    contenido(conn, cid, 30)
    lote = repo.siguiente_lote(conn, cid, hoy=date(2026, 12, 10))
    assert repo.siguiente_lote(conn, cid, hoy=date(2026, 12, 11)) is None  # ni siquiera devuelve el generado
    with pytest.raises(repo.PeriodoVencido) as exc:
        repo.marcar_enviado(conn, "cristofer", lote.numero_lote, hoy=date(2026, 12, 11))
    assert exc.value.vence_el == date(2026, 12, 11)
    assert estado_de(conn, "entregas", lote.entrega_id) == "generado"  # no cambio nada
    pago(conn, cid, "2026-12-12 09:00-04")
    mismo = repo.siguiente_lote(conn, cid, hoy=date(2026, 12, 12))
    assert (mismo.entrega_id, mismo.ya_generado) == (lote.entrega_id, True)
    repo.marcar_enviado(conn, "cristofer", lote.numero_lote, hoy=date(2026, 12, 12))
    assert estado_de(conn, "entregas", lote.entrega_id) == "enviado"


def test_con_el_periodo_vencido_los_otros_errores_de_enviar_no_se_tapan(conn):
    cid = cliente_con_prueba_hasta(conn, date(2026, 12, 10))
    contenido(conn, cid, 5)
    lote = repo.siguiente_lote(conn, cid, hoy=date(2026, 12, 10))
    repo.marcar_enviado(conn, "cristofer", lote.numero_lote, hoy=date(2026, 12, 10))
    with pytest.raises(repo.LoteYaEnviado):
        repo.marcar_enviado(conn, "cristofer", lote.numero_lote, hoy=date(2026, 12, 20))
    with pytest.raises(repo.LoteNoExiste):
        repo.marcar_enviado(conn, "cristofer", 99, hoy=date(2026, 12, 20))


def test_sin_pasar_hoy_se_usa_el_dia_de_hoy_en_la_hora_del_negocio(conn):
    ayer = datetime.now().astimezone().date() - timedelta(days=2)
    cid = cliente(conn, prueba=ayer)
    contenido(conn, cid, 12)
    assert repo.siguiente_lote(conn, cid) is None
    pago(conn, cid, datetime.now().astimezone())
    assert repo.siguiente_lote(conn, cid) is not None


# ------------------------------------------------------------------ id por codigo y motivo sin lote (DF3-35)
def test_id_por_codigo_ignora_mayusculas_y_espacios(conn):
    cid = cliente(conn)
    assert repo.id_por_codigo(conn, " Cristofer ") == cid
    with pytest.raises(repo.ClienteNoExiste):
        repo.id_por_codigo(conn, "nadie")


def test_motivo_sin_lote_distingue_inactivo_vencido_y_sin_contenido(conn):
    inactivo = cliente(conn, "ana", cedula="001-1234567-8", estado="inactivo")
    vencido = cliente(conn, "luis", cedula="002-1234567-9", prueba=None)
    sin_contenido = cliente(conn, "rosa", cedula="003-1234567-0")
    assert repo.motivo_sin_lote(conn, inactivo) == repo.MOTIVO_INACTIVO
    assert repo.motivo_sin_lote(conn, vencido) == repo.MOTIVO_VENCIDO
    assert repo.motivo_sin_lote(conn, sin_contenido) == repo.MOTIVO_SIN_CONTENIDO
    with pytest.raises(repo.ClienteNoExiste):
        repo.motivo_sin_lote(conn, 999999)


def test_motivo_sin_lote_pone_inactivo_antes_que_vencido(conn):
    cid = cliente(conn, prueba=None, estado="bloqueado")
    assert repo.motivo_sin_lote(conn, cid) == repo.MOTIVO_INACTIVO


# ------------------------------------------------------------------ job_id del .apkg (DF3-36)
def test_guardar_job_queda_en_el_lote_y_se_puede_reemplazar(conn):
    cid = cliente(conn)
    contenido(conn, cid, 12)
    lote = repo.siguiente_lote(conn, cid)
    assert lote.job_id is None
    repo.guardar_job(conn, lote.entrega_id, "job_0123456789ab")
    assert repo.siguiente_lote(conn, cid).job_id == "job_0123456789ab"
    repo.guardar_job(conn, lote.entrega_id, "job_ba9876543210")
    assert repo.siguiente_lote(conn, cid).job_id == "job_ba9876543210"


def test_guardar_job_de_una_entrega_que_no_existe_lanza_lote_no_existe(conn):
    with pytest.raises(repo.LoteNoExiste):
        repo.guardar_job(conn, 999, "job_0123456789ab")


@pytest.mark.parametrize("malo", ["", "job_xyz", "JOB_0123456789AB", "job_0123456789abc", "../job_0123456789ab"])
def test_la_base_rechaza_un_job_id_mal_formado(conn, malo):
    cid = cliente(conn)
    contenido(conn, cid, 12)
    lote = repo.siguiente_lote(conn, cid)
    with pytest.raises(psycopg.errors.CheckViolation):
        repo.guardar_job(conn, lote.entrega_id, malo)


# ------------------------------------------------------------------ un lote por dia (DF3-37)
def generado_el(conn, entrega_id, dia):
    """Pone la fecha de generacion del lote al mediodia de `dia` en la hora del negocio (para no depender del reloj)."""
    conn.execute(
        "UPDATE entregas SET generado_en = (%s::date + time '12:00') AT TIME ZONE 'America/Santo_Domingo' WHERE id = %s",
        (dia, entrega_id),
    )


def test_con_un_lote_por_dia_el_que_ya_recibio_el_de_hoy_no_recibe_otro(conn):
    cid = cliente(conn, n=10)
    contenido(conn, cid, 25)
    lote = repo.siguiente_lote(conn, cid, hoy=DIA, un_lote_por_dia=True)
    assert (lote.numero_lote, lote.ya_generado) == (1, False)
    generado_el(conn, lote.entrega_id, DIA)
    repo.marcar_enviado(conn, "cristofer", 1, hoy=DIA)
    assert repo.siguiente_lote(conn, cid, hoy=DIA, un_lote_por_dia=True) is None
    assert repo.motivo_sin_lote(conn, cid, hoy=DIA, un_lote_por_dia=True) == repo.MOTIVO_YA_TIENE_HOY
    assert repo.motivo_sin_lote(conn, cid, hoy=DIA) == repo.MOTIVO_SIN_CONTENIDO  # sin la regla, es otro cuento
    siguiente_dia = repo.siguiente_lote(conn, cid, hoy=DIA + timedelta(days=1), un_lote_por_dia=True)
    assert (siguiente_dia.numero_lote, siguiente_dia.desde_pos, siguiente_dia.hasta_pos) == (2, 11, 25)


def test_sin_la_regla_del_dia_se_puede_pedir_otro_lote_el_mismo_dia(conn):
    cid = cliente(conn, n=10)
    contenido(conn, cid, 25)
    lote = repo.siguiente_lote(conn, cid, hoy=DIA)
    generado_el(conn, lote.entrega_id, DIA)
    repo.marcar_enviado(conn, "cristofer", 1, hoy=DIA)
    assert repo.siguiente_lote(conn, cid, hoy=DIA).numero_lote == 2


def test_el_lote_sin_enviar_de_un_dia_anterior_se_devuelve_aunque_haya_regla_del_dia(conn):
    cid = cliente(conn, n=10)
    contenido(conn, cid, 25)
    lote = repo.siguiente_lote(conn, cid, hoy=DIA)
    generado_el(conn, lote.entrega_id, DIA - timedelta(days=1))
    otra = repo.siguiente_lote(conn, cid, hoy=DIA, un_lote_por_dia=True)
    assert (otra.numero_lote, otra.ya_generado) == (1, True)


def test_un_lote_enviado_otro_dia_no_impide_el_de_hoy(conn):
    cid = cliente(conn, n=10)
    contenido(conn, cid, 25)
    lote = repo.siguiente_lote(conn, cid, hoy=DIA)
    generado_el(conn, lote.entrega_id, DIA - timedelta(days=1))
    repo.marcar_enviado(conn, "cristofer", 1, hoy=DIA)
    assert repo.siguiente_lote(conn, cid, hoy=DIA, un_lote_por_dia=True).numero_lote == 2


def test_un_lote_descartado_hoy_no_cuenta_como_el_de_hoy(conn):
    cid = cliente(conn, n=10)
    contenido(conn, cid, 25)
    lote = repo.siguiente_lote(conn, cid, hoy=DIA)
    generado_el(conn, lote.entrega_id, DIA)
    conn.execute("UPDATE entregas SET estado = 'descartado' WHERE id = %s", (lote.entrega_id,))
    nuevo = repo.siguiente_lote(conn, cid, hoy=DIA, un_lote_por_dia=True)
    assert (nuevo.numero_lote, nuevo.desde_pos, nuevo.hasta_pos) == (1, 1, 10)


def test_el_dia_se_cuenta_en_la_hora_del_negocio_no_en_utc(conn):
    cid = cliente(conn, n=10)
    contenido(conn, cid, 25)
    lote = repo.siguiente_lote(conn, cid, hoy=DIA)
    # 22:30 del 1 dic en Santo Domingo (UTC-4) ya es el 2 dic en UTC: para el negocio sigue siendo el 1
    conn.execute(
        "UPDATE entregas SET generado_en = (%s::timestamp) AT TIME ZONE 'America/Santo_Domingo' WHERE id = %s",
        ("2026-12-01 22:30", lote.entrega_id),
    )
    repo.marcar_enviado(conn, "cristofer", 1, hoy=DIA)
    assert repo.siguiente_lote(conn, cid, hoy=DIA, un_lote_por_dia=True) is None
    assert repo.siguiente_lote(conn, cid, hoy=DIA + timedelta(days=1), un_lote_por_dia=True).numero_lote == 2


def test_el_motivo_ya_tiene_el_de_hoy_va_despues_de_inactivo_y_vencido(conn):
    cid = cliente_con_prueba_hasta(conn, DIA)
    contenido(conn, cid, 25)
    lote = repo.siguiente_lote(conn, cid, hoy=DIA, un_lote_por_dia=True)
    manana = DIA + timedelta(days=1)
    generado_el(conn, lote.entrega_id, manana)
    repo.marcar_enviado(conn, "cristofer", 1, hoy=DIA)
    assert repo.motivo_sin_lote(conn, cid, hoy=manana, un_lote_por_dia=True) == repo.MOTIVO_VENCIDO
    conn.execute("UPDATE clientes SET estado = 'inactivo' WHERE id = %s", (cid,))
    assert repo.motivo_sin_lote(conn, cid, hoy=manana, un_lote_por_dia=True) == repo.MOTIVO_INACTIVO


def test_activos_con_codigo_lista_id_y_codigo_de_los_activos_en_orden(conn):
    a = cliente(conn, "ana", cedula="001-1234567-8")
    cliente(conn, "bruno", cedula="002-1234567-9", estado="inactivo")
    c = cliente(conn, "carla", cedula="003-1234567-0")
    assert repo.activos_con_codigo(conn) == [(a, "ana"), (c, "carla")]


def test_hoy_es_el_dia_de_la_hora_del_negocio(conn):
    esperado = conn.execute("SELECT (now() AT TIME ZONE 'America/Santo_Domingo')::date AS d").fetchone()["d"]
    assert repo.hoy(conn) == esperado


# ------------------------------------------------------------------ repartos (DF3-40)
def test_marcar_reparto_es_true_solo_la_primera_vez_del_dia(conn):
    dia = date(2026, 12, 16)
    assert repo.marcar_reparto(conn, dia) is True
    assert repo.marcar_reparto(conn, dia) is False
    assert repo.marcar_reparto(conn, dia) is False
    assert conn.execute("SELECT count(*) AS n FROM repartos WHERE fecha = %s", (dia,)).fetchone()["n"] == 1


def test_cada_dia_se_reclama_por_separado(conn):
    dia = date(2026, 12, 16)
    assert repo.marcar_reparto(conn, dia) is True
    assert repo.marcar_reparto(conn, dia + timedelta(days=1)) is True
    assert repo.marcar_reparto(conn, dia) is False
    assert conn.execute("SELECT count(*) AS n FROM repartos").fetchone()["n"] == 2


def test_dos_llamadas_a_la_vez_solo_una_recibe_true(test_db):
    """Dos conexiones reales: la segunda espera a que la primera confirme y entonces recibe False."""
    import threading

    kw = db.connection_kwargs(test_db)
    dia = date(2031, 3, 3)
    a = psycopg.connect(**kw, row_factory=dict_row)
    b = psycopg.connect(**kw, row_factory=dict_row)
    resultado: dict[str, bool] = {}

    def segunda():
        resultado["b"] = repo.marcar_reparto(b, dia)
        b.commit()

    try:
        assert repo.marcar_reparto(a, dia) is True  # todavia sin confirmar
        hilo = threading.Thread(target=segunda)
        hilo.start()
        hilo.join(timeout=0.5)
        assert hilo.is_alive()  # la segunda espera: no puede decidir hasta que la primera confirme
        a.commit()
        hilo.join(timeout=5)
        assert not hilo.is_alive()
        assert resultado == {"b": False}
    finally:
        a.rollback()
        b.rollback()
        a.close()
        b.close()
        with psycopg.connect(**kw, autocommit=True) as limpia:
            limpia.execute("DELETE FROM repartos WHERE fecha = %s", (dia,))


# ------------------------------------------------------------------ aviso de vencimiento (DF3-49, DF3-50, P38)
FIN_PRUEBA = date(2026, 12, 25)  # ultimo dia de la prueba: `vence_el` es el 26 y el aviso sale del 23 al 25


def test_el_aviso_sale_en_la_ventana_de_3_dias_y_solo_en_ella(conn):
    cliente(conn, prueba=FIN_PRUEBA)
    dias = {date(2026, 12, 22): 0, date(2026, 12, 23): 1, date(2026, 12, 24): 1, date(2026, 12, 25): 1, date(2026, 12, 26): 0}
    assert {d: len(repo.avisos_de_vencimiento(conn, d)) for d in dias} == dias


def test_el_aviso_de_la_prueba_trae_asunto_texto_fecha_y_datos_de_pago(conn):
    cliente(conn, "luis", prueba=FIN_PRUEBA, email="luis@example.com")
    (aviso,) = repo.avisos_de_vencimiento(conn, date(2026, 12, 23))
    assert (aviso.codigo, aviso.email, aviso.tipo) == ("luis", "luis@example.com", "prueba")
    assert (aviso.vence_el, aviso.cubierto_hasta) == (date(2026, 12, 26), FIN_PRUEBA)
    assert aviso.asunto == "Vencimiento de capa gratuita Anki"
    assert aviso.texto.startswith("Hola Cliente luis. Tu prueba gratuita de tarjetas Anki cubre hasta el 25 de diciembre de 2026.")
    assert aviso.texto.endswith("Escríbenos para recibir los datos de pago.\n\n" + COMPROBANTE)
    assert "{" not in aviso.texto and "}" not in aviso.texto


def test_el_aviso_de_un_periodo_pagado_es_otro_asunto_y_otro_texto(conn):
    cid = cliente(conn, "ana", prueba=None)
    pago(conn, cid, "2026-12-01 10:00-04")  # vence el 1 ene: cubierto hasta el 31 dic
    assert repo.avisos_de_vencimiento(conn, date(2026, 12, 28)) == []
    (aviso,) = repo.avisos_de_vencimiento(conn, date(2026, 12, 29))
    assert aviso.tipo == "pago" and aviso.vence_el == date(2027, 1, 1) and aviso.cubierto_hasta == date(2026, 12, 31)
    assert aviso.asunto == "Vencimiento de tu plan Anki"
    assert aviso.texto.startswith("Hola Cliente ana. Tu plan de tarjetas Anki cubre hasta el 31 de diciembre de 2026.")
    assert "prueba gratuita" not in aviso.texto


def test_un_pago_que_no_llega_al_precio_no_cambia_el_tipo_del_aviso(conn):
    cid = cliente(conn, prueba=FIN_PRUEBA)
    pago(conn, cid, "2026-12-10 10:00-04", monto=400)  # no cuenta (DF3-34)
    (aviso,) = repo.avisos_de_vencimiento(conn, date(2026, 12, 24))
    assert aviso.tipo == "prueba" and aviso.vence_el == date(2026, 12, 26)


def test_si_ya_pago_antes_el_periodo_nuevo_empieza_donde_acaba_el_vigente_y_no_toca_avisar(conn):
    cid = cliente(conn, prueba=FIN_PRUEBA)
    pago(conn, cid, "2026-12-20 10:00-04")  # vence max(26 dic, 20 dic) + 1 mes = 26 ene
    assert repo.vence_el(conn, cid) == date(2027, 1, 26)
    assert repo.avisos_de_vencimiento(conn, date(2026, 12, 24)) == []
    (aviso,) = repo.avisos_de_vencimiento(conn, date(2027, 1, 24))
    assert aviso.tipo == "pago" and aviso.vence_el == date(2027, 1, 26)


def test_solo_se_avisa_a_clientes_activos_con_cobertura(conn):
    cliente(conn, "a", prueba=FIN_PRUEBA, cedula="001-0000000-1", estado="inactivo")
    cliente(conn, "b", prueba=None, cedula="001-0000000-2")  # sin prueba ni pagos: no hay periodo que avisar
    cliente(conn, "c", prueba=FIN_PRUEBA, cedula="001-0000000-3", estado="cancelado")
    assert repo.avisos_de_vencimiento(conn, date(2026, 12, 24)) == []


def test_varios_clientes_salen_por_orden_de_registro(conn):
    cliente(conn, "primero", prueba=FIN_PRUEBA, cedula="001-0000000-1")
    cliente(conn, "segundo", prueba=date(2026, 12, 24), cedula="001-0000000-2")
    cliente(conn, "tercero", prueba=date(2026, 12, 31), cedula="001-0000000-3")  # su ventana empieza el 29
    assert [a.codigo for a in repo.avisos_de_vencimiento(conn, date(2026, 12, 24))] == ["primero", "segundo"]


def test_pedir_los_avisos_no_registra_nada(conn):
    cliente(conn, prueba=FIN_PRUEBA)
    for _ in range(2):
        assert len(repo.avisos_de_vencimiento(conn, date(2026, 12, 24))) == 1
    assert conn.execute("SELECT count(*) AS n FROM avisos").fetchone()["n"] == 0


def test_marcar_el_aviso_lo_saca_de_la_lista_y_no_se_puede_marcar_dos_veces(conn):
    cliente(conn, "luis", prueba=FIN_PRUEBA)
    dia = date(2026, 12, 24)
    assert repo.marcar_aviso(conn, "LUIS", date(2026, 12, 26), dia) == "prueba"
    assert repo.avisos_de_vencimiento(conn, dia) == []
    assert repo.avisos_de_vencimiento(conn, date(2026, 12, 25)) == []  # tampoco al dia siguiente, dentro del mismo periodo
    with pytest.raises(repo.AvisoYaEnviado):
        repo.marcar_aviso(conn, "luis", date(2026, 12, 26), dia)
    fila = conn.execute("SELECT tipo, vence_el FROM avisos").fetchall()
    assert [(f["tipo"], f["vence_el"]) for f in fila] == [("prueba", date(2026, 12, 26))]


def test_marcar_el_aviso_con_otro_periodo_o_fuera_de_la_ventana_no_cambia_nada(conn):
    cliente(conn, "luis", prueba=FIN_PRUEBA)
    with pytest.raises(repo.AvisoNoVigente):
        repo.marcar_aviso(conn, "luis", date(2027, 1, 26), date(2026, 12, 24))  # no es el vence_el del cliente
    with pytest.raises(repo.AvisoNoVigente):
        repo.marcar_aviso(conn, "luis", date(2026, 12, 26), date(2026, 12, 20))  # todavia falta mucho
    with pytest.raises(repo.AvisoNoVigente):
        repo.marcar_aviso(conn, "luis", date(2026, 12, 26), date(2026, 12, 26))  # ya vencio
    assert conn.execute("SELECT count(*) AS n FROM avisos").fetchone()["n"] == 0


def test_marcar_el_aviso_de_un_cliente_inactivo_o_inexistente(conn):
    cliente(conn, "luis", prueba=FIN_PRUEBA, estado="inactivo")
    with pytest.raises(repo.AvisoNoVigente):
        repo.marcar_aviso(conn, "luis", date(2026, 12, 26), date(2026, 12, 24))
    with pytest.raises(repo.ClienteNoExiste):
        repo.marcar_aviso(conn, "no_existe", date(2026, 12, 26), date(2026, 12, 24))


def test_al_pagar_el_periodo_nuevo_se_vuelve_a_avisar_aunque_el_anterior_ya_tuviera_aviso(conn):
    cid = cliente(conn, "luis", prueba=FIN_PRUEBA)
    repo.marcar_aviso(conn, "luis", date(2026, 12, 26), date(2026, 12, 24))
    pago(conn, cid, "2026-12-24 10:00-04")  # periodo nuevo: vence el 26 ene
    assert repo.avisos_de_vencimiento(conn, date(2026, 12, 25)) == []
    (aviso,) = repo.avisos_de_vencimiento(conn, date(2027, 1, 23))
    assert aviso.tipo == "pago" and aviso.vence_el == date(2027, 1, 26)
    assert repo.marcar_aviso(conn, "luis", date(2027, 1, 26), date(2027, 1, 23)) == "pago"
    assert conn.execute("SELECT count(*) AS n FROM avisos").fetchone()["n"] == 2


def test_la_tabla_avisos_solo_acepta_los_dos_tipos_y_un_aviso_por_periodo(conn):
    cid = cliente(conn)
    with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
        conn.execute("INSERT INTO avisos (cliente_id, tipo, vence_el) VALUES (%s, 'otro', '2026-12-26')", (cid,))
    conn.execute("INSERT INTO avisos (cliente_id, tipo, vence_el) VALUES (%s, 'pago', '2026-12-26')", (cid,))
    with pytest.raises(psycopg.errors.UniqueViolation), conn.transaction():
        conn.execute("INSERT INTO avisos (cliente_id, tipo, vence_el) VALUES (%s, 'pago', '2026-12-26')", (cid,))


def test_los_datos_de_pago_se_editan_en_la_base_y_llegan_a_todos_los_avisos(conn):
    cliente(conn, "luis", prueba=FIN_PRUEBA)
    conn.execute("UPDATE mensajes SET texto = 'Banco X, cuenta 000 a nombre de Fulano. Gracias, {nombre}.' WHERE clave = 'datos_de_pago'")
    (aviso,) = repo.avisos_de_vencimiento(conn, date(2026, 12, 24))
    assert "Banco X, cuenta 000 a nombre de Fulano. Gracias, Cliente luis." in aviso.texto
    assert aviso.texto.endswith(COMPROBANTE)


def test_un_mensaje_con_fecha_sin_dar_la_fecha_es_un_error_y_no_manda_la_llave(conn):
    with pytest.raises(ValueError, match="fecha"):
        repo.mensaje(conn, "aviso_prueba_cuerpo", "Ana")
    assert "26 de diciembre de 2026" in repo.mensaje(conn, "aviso_prueba_cuerpo", "Ana", "26 de diciembre de 2026")


def test_un_nombre_con_llaves_no_se_vuelve_a_interpretar(conn):
    texto = repo.mensaje(conn, "aviso_pago_cuerpo", "{datos_de_pago}{fecha}", "1 de enero de 2027")
    assert texto.startswith("Hola {datos_de_pago}{fecha}. Tu plan")
    assert texto.count("Escríbenos para recibir los datos de pago.") == 1


# ------------------------------------------------------------------ correo de soporte (DF3-52)
def test_sin_correo_de_soporte_el_aviso_sale_como_siempre(conn):
    cliente(conn, "luis", prueba=FIN_PRUEBA)
    assert repo.correo_soporte(conn) is None
    (aviso,) = repo.avisos_de_vencimiento(conn, date(2026, 12, 24))
    assert aviso.soporte is None and "escríbenos" not in aviso.texto


def test_el_correo_de_soporte_va_como_ultimo_parrafo_y_sin_espacios_de_mas(conn):
    cliente(conn, "luis", prueba=FIN_PRUEBA)
    conn.execute("INSERT INTO mensajes (clave, texto) VALUES ('correo_soporte', E'  ayuda@example.com \\n')")
    assert repo.correo_soporte(conn) == "ayuda@example.com"
    (aviso,) = repo.avisos_de_vencimiento(conn, date(2026, 12, 24))
    assert aviso.soporte == "ayuda@example.com"
    assert aviso.texto.endswith("\n\nSi tienes algún problema o duda, escríbenos a ayuda@example.com.")


def test_el_pie_de_soporte_no_reinterpreta_llaves_ni_cambia_el_texto_sin_soporte(conn):
    assert repo.con_pie_de_soporte(conn, "Hola.", None) == "Hola."
    assert repo.con_pie_de_soporte(conn, "Hola.", "a@b.co").endswith("escríbenos a a@b.co.")
    assert repo.con_pie_de_soporte(conn, "Hola.", "{nombre}@b.co").endswith("escríbenos a {nombre}@b.co.")


# ------------------------------------------------------------------ comprobante de pago en los avisos (DF3-53)
COMPROBANTE = ("Cuando hagas el pago, envía el comprobante al correo de soporte que aparece al final de este correo, e indica en el mensaje tu nombre completo y tu cédula. "
               "Adjunta el comprobante como archivo con el clip 📎 (no lo subas como imagen) para que pueda ser procesado correctamente.")


def test_el_aviso_pide_el_comprobante_despues_de_los_datos_de_pago(conn):
    cliente(conn, "luis", prueba=FIN_PRUEBA)
    (aviso,) = repo.avisos_de_vencimiento(conn, date(2026, 12, 24))
    assert aviso.texto.endswith("\n\n" + COMPROBANTE)
    assert aviso.texto.index("Escríbenos para recibir los datos de pago.") < aviso.texto.index(COMPROBANTE)


def test_el_aviso_del_plan_pagado_tambien_pide_el_comprobante(conn):
    assert repo.mensaje(conn, "aviso_pago_cuerpo", "Ana", "26 de diciembre de 2026").endswith("\n\n" + COMPROBANTE)
    assert repo.mensaje(conn, "aviso_prueba_cuerpo", "Ana", "26 de diciembre de 2026").endswith("\n\n" + COMPROBANTE)


# ------------------------------------------------------------------ pagos por comando (P39, paso 1)
from decimal import Decimal  # noqa: E402

from service.periodo import sumar_meses  # noqa: E402

CEDULA = "001-1234567-8"


@pytest.fixture
def con_clave(monkeypatch):
    monkeypatch.setenv("CEDULA_HMAC_KEY", KEY.decode("utf-8"))  # la de `cliente(...)`: el HMAC de la cedula coincide


def pagos_de(conn, cid):
    return conn.execute("SELECT id, monto, (pagado_en AT TIME ZONE 'America/Santo_Domingo')::date AS dia FROM pagos "
                        "WHERE cliente_id = %s ORDER BY id", (cid,)).fetchall()


def test_el_cliente_se_encuentra_por_codigo_o_por_cedula(conn, con_clave):
    cid = cliente(conn)
    for texto, por_cedula in (("cristofer", False), ("  CRISTOFER ", False), ("001-1234567-8", True), ("00112345678", True),
                              ("001-12345678", True), ("00112345678 ", True)):
        fila, por = repo.cliente_por_identificador(conn, texto)
        assert (fila["id"], por) == (cid, por_cedula), texto


def test_un_cliente_que_no_existe_no_repite_lo_escrito(conn, con_clave):
    cliente(conn)
    for texto in ("nadie", "002-7654321-0"):
        with pytest.raises(repo.ClienteNoExiste) as exc:
            repo.cliente_por_identificador(conn, texto)
        assert texto not in str(exc.value) and "7654321" not in str(exc.value)


def test_buscar_por_cedula_sin_clave_es_un_error_de_configuracion_y_por_codigo_no_la_necesita(conn, monkeypatch):
    cliente(conn)
    monkeypatch.delenv("CEDULA_HMAC_KEY", raising=False)
    with pytest.raises(ConfigError) as exc:
        repo.cliente_por_identificador(conn, CEDULA)
    assert "1234567" not in str(exc.value)
    assert repo.cliente_por_identificador(conn, "cristofer")[1] is False


def test_un_codigo_no_puede_parecer_una_cedula(conn):
    for codigo in ("00112345678", "001-1234567-8"):
        with pytest.raises(repo.RegistroError) as exc:
            cliente(conn, codigo=codigo, cedula="002-7654321-0")
        assert exc.value.campo == "codigo"


def test_un_pago_de_hoy_cubre_un_mes_desde_hoy(conn, con_clave):
    cid = cliente(conn, prueba=None)
    hoy = repo.hoy(conn)
    p = repo.registrar_pago(conn, "cristofer", Decimal("850"))
    assert (p.codigo, p.nombre, p.monto, p.dia, p.por_cedula) == ("cristofer", "Cliente cristofer", Decimal("850"), hoy, False)
    assert (p.meses, p.vence_el, p.estado_antes, p.estado_despues) == (1, sumar_meses(hoy, 1), "activo", "activo")
    assert [(r["monto"], r["dia"]) for r in pagos_de(conn, cid)] == [(Decimal("850.00"), hoy)]
    assert repo.vence_el(conn, cid) == p.vence_el  # el calculo del periodo ya lo cuenta


def test_dos_meses_y_pago_menor_al_precio(conn, con_clave):
    cid = cliente(conn, prueba=None)
    hoy = repo.hoy(conn)
    assert repo.registrar_pago(conn, "cristofer", Decimal("1700")).meses == 2
    cid2 = cliente(conn, "ana", cedula="002-7654321-0", prueba=None)
    p = repo.registrar_pago(conn, "ana", Decimal("500"))
    assert (p.meses, p.vence_el, p.precio_mensual) == (0, None, Decimal("850.00"))  # se guarda, no suma cobertura (DF3-34)
    assert len(pagos_de(conn, cid2)) == 1 and repo.vence_el(conn, cid) == sumar_meses(hoy, 2)


def test_un_pago_con_fecha_se_cuenta_desde_ese_dia(conn, con_clave):
    cid = cliente(conn, prueba=None)
    hoy = repo.hoy(conn)
    antes = hoy - timedelta(days=10)
    p = repo.registrar_pago(conn, "cristofer", Decimal("850"), antes)
    assert (p.dia, p.vence_el) == (antes, sumar_meses(antes, 1))
    assert [r["dia"] for r in pagos_de(conn, cid)] == [antes]


def test_por_cedula_se_marca_y_el_resultado_no_lleva_la_cedula(conn, con_clave):
    cliente(conn, prueba=None)
    p = repo.registrar_pago(conn, CEDULA, Decimal("850"))
    assert p.por_cedula is True and p.codigo == "cristofer"
    assert "1234567" not in repr(p)


@pytest.mark.parametrize("monto", ["0", "-5", "abc", "", "1000000.01", "850.123", "NaN", "Infinity", None])
def test_un_monto_no_valido_se_rechaza_sin_guardar_nada(conn, con_clave, monto):
    cid = cliente(conn, prueba=None)
    with pytest.raises(repo.PagoInvalido):
        repo.registrar_pago(conn, "cristofer", monto)
    assert pagos_de(conn, cid) == []


def test_el_monto_acepta_decimales_y_el_tope(conn, con_clave):
    cliente(conn, prueba=None)
    assert repo.registrar_pago(conn, "cristofer", Decimal("850.50")).monto == Decimal("850.50")
    cliente(conn, "ana", cedula="002-7654321-0", prueba=None)
    assert repo.registrar_pago(conn, "ana", Decimal("1000000")).meses == 1176


def test_una_fecha_futura_o_muy_vieja_se_rechaza(conn, con_clave):
    cid = cliente(conn, prueba=None)
    hoy = repo.hoy(conn)
    for fecha in (hoy + timedelta(days=1), hoy - timedelta(days=367)):
        with pytest.raises(repo.PagoInvalido):
            repo.registrar_pago(conn, "cristofer", Decimal("850"), fecha)
    assert pagos_de(conn, cid) == []
    assert repo.registrar_pago(conn, "cristofer", Decimal("850"), hoy - timedelta(days=366)).dia == hoy - timedelta(days=366)


def test_el_mismo_pago_el_mismo_dia_no_se_registra_dos_veces(conn, con_clave):
    cid = cliente(conn, prueba=None)
    primero = repo.registrar_pago(conn, "cristofer", Decimal("850"))
    for ident in ("cristofer", CEDULA):
        with pytest.raises(repo.PagoDuplicado) as exc:
            repo.registrar_pago(conn, ident, Decimal("850.00"))
        assert (exc.value.pago_id, exc.value.codigo, exc.value.monto) == (primero.pago_id, "cristofer", Decimal("850.00"))
    assert len(pagos_de(conn, cid)) == 1
    # otro monto, o el mismo monto otro dia, SI es otro pago
    repo.registrar_pago(conn, "cristofer", Decimal("900"))
    repo.registrar_pago(conn, "cristofer", Decimal("850"), repo.hoy(conn) - timedelta(days=1))
    assert len(pagos_de(conn, cid)) == 3


@pytest.mark.parametrize("antes, despues", [("cancelado", "activo"), ("inactivo", "activo"), ("activo", "activo"), ("bloqueado", "bloqueado")])
def test_un_pago_reactiva_inactivos_y_cancelados_pero_nunca_a_un_bloqueado(conn, con_clave, antes, despues):
    cid = cliente(conn, prueba=None, estado=antes)
    p = repo.registrar_pago(conn, "cristofer", Decimal("850"))
    assert (p.estado_antes, p.estado_despues) == (antes, despues)
    assert conn.execute("SELECT estado FROM clientes WHERE id = %s", (cid,)).fetchone()["estado"] == despues
    assert len(pagos_de(conn, cid)) == 1  # el pago de un bloqueado se guarda igual


def test_un_pago_a_un_cliente_que_no_existe_no_guarda_nada(conn, con_clave):
    with pytest.raises(repo.ClienteNoExiste):
        repo.registrar_pago(conn, "nadie", Decimal("850"))
    assert conn.execute("SELECT count(*) AS n FROM pagos").fetchone()["n"] == 0


# ------------------------------------------------------------------ registrar clientes nuevos y su bienvenida (P39, paso 2; DF3-56)
from service.periodo import fecha_larga  # noqa: E402

CED2 = "002-7654321-0"


def nuevo(conn, **kw):
    datos = {"cedula": CEDULA, "email": "ana@example.com", "nombre": "Ana Pérez"}
    datos.update(kw)
    return repo.registrar_cliente(conn, **datos)


def test_el_codigo_sale_del_primer_nombre_sin_tildes_ni_signos(conn):
    for nombre, esperado in (("Ana Pérez", "ana"), ("José Ángel", "jose"), ("Müller", "muller"), ("O'Brien", "obrien"), ("李雷", "cliente"),
                             ("  maría   luisa ", "maria")):
        assert repo.codigo_desde_nombre(conn, nombre) == esperado, nombre


def test_si_el_codigo_ya_existe_se_le_pone_un_numero(conn, con_clave):
    cliente(conn, codigo="ana", cedula="003-0000000-3")
    assert repo.codigo_desde_nombre(conn, "Ana López") == "ana2"
    cliente(conn, codigo="ana2", cedula="004-0000000-4")
    assert repo.codigo_desde_nombre(conn, "Ana") == "ana3"


def test_registrar_crea_al_cliente_con_14_dias_de_prueba_y_solo_guarda_el_hmac(conn, con_clave):
    hoy = repo.hoy(conn)
    c = nuevo(conn, email="  Ana@Example.COM ", lote=15)
    assert (c.codigo, c.nombre, c.email, c.oraciones_por_lote, c.prueba_hasta) == ("ana", "Ana Pérez", "ana@example.com", 15, hoy + timedelta(days=14))
    fila = conn.execute("SELECT * FROM clientes WHERE id = %s", (c.cliente_id,)).fetchone()
    assert (fila["estado"], fila["cedula_hmac"]) == ("activo", hmac_cedula(CEDULA, KEY))
    assert "1234567" not in repr(dict(fila)) and "1234567" not in repr(c)
    assert conn.execute("SELECT nombre FROM planes WHERE id = %s", (fila["plan_id"],)).fetchone()["nombre"] == "unico"
    assert repo.vence_el(conn, c.cliente_id) == hoy + timedelta(days=15)  # la prueba cubre hasta hoy + 14 (vence el siguiente)


def test_el_lote_por_defecto_es_10_y_el_codigo_se_puede_indicar(conn, con_clave):
    c = nuevo(conn, codigo="Ana_M")
    assert (c.codigo, c.oraciones_por_lote) == ("ana_m", 10)


def test_el_correo_de_bienvenida_lleva_nombre_fecha_y_no_deja_llaves(conn, con_clave):
    c = nuevo(conn)
    b = c.bienvenida
    assert (b.codigo, b.nombre, b.email, b.asunto, b.soporte) == ("ana", "Ana Pérez", "ana@example.com", "Bienvenido/a a tus tarjetas Anki", None)
    assert b.texto.startswith("Hola Ana Pérez. Te damos la bienvenida a tus tarjetas Anki.")
    assert f"Tu prueba gratuita cubre hasta el {fecha_larga(c.prueba_hasta)}." in b.texto
    assert "enlace del video de YouTube" in b.texto and "correo NUEVO" in b.texto and "asunto" in b.texto
    assert "comprobante al correo de soporte" in b.texto and "escríbenos" not in b.texto  # sin soporte cargado no hay pie
    assert "{" not in b.texto and "}" not in b.texto


def test_con_correo_de_soporte_la_bienvenida_termina_con_el_pie(conn, con_clave):
    conn.execute("INSERT INTO mensajes (clave, texto) VALUES ('correo_soporte', 'ayuda@example.com')")
    b = nuevo(conn).bienvenida
    assert b.soporte == "ayuda@example.com"
    assert b.texto.endswith("\n\nSi tienes algún problema o duda, escríbenos a ayuda@example.com.")


def test_la_bienvenida_de_un_cliente_existente_se_puede_pedir_otra_vez(conn, con_clave):
    c = nuevo(conn)
    assert repo.bienvenida_de(conn, " ANA ") == c.bienvenida
    with pytest.raises(repo.ClienteNoExiste):
        repo.bienvenida_de(conn, "nadie")
    cliente(conn, codigo="sinprueba", cedula="003-0000000-3", prueba=None)
    b = repo.bienvenida_de(conn, "sinprueba")  # quien no tiene prueba recibe la version de quien paga (DF3-57)
    assert b.asunto == "Bienvenido/a a tus tarjetas Anki" and "prueba gratuita" not in b.texto and "{" not in b.texto


@pytest.mark.parametrize("kw, campo, duplicado", [
    ({"cedula": "001-1234567"}, "cedula", False), ({"email": "sin-arroba"}, "email", False), ({"lote": 0}, "lote", False),
    ({"lote": 301}, "lote", False), ({"nombre": "   "}, "nombre", False), ({"nombre": "x" * 101}, "nombre", False),
    ({"codigo": "an a"}, "codigo", False), ({"codigo": "00112345678"}, "codigo", False),
])
def test_un_dato_no_valido_dice_cual_campo_y_no_guarda_nada(conn, con_clave, kw, campo, duplicado):
    with pytest.raises(repo.RegistroError) as exc:
        nuevo(conn, **kw)
    assert (exc.value.campo, exc.value.duplicado) == (campo, duplicado)
    assert "1234567" not in str(exc.value) and "example.com" not in str(exc.value)
    assert conn.execute("SELECT count(*) AS n FROM clientes").fetchone()["n"] == 0


def test_cedula_correo_o_codigo_repetidos_se_rechazan_sin_repetir_el_valor(conn, con_clave):
    nuevo(conn)
    for kw, campo in (({"email": "otro@example.com"}, "cedula"), ({"cedula": CED2}, "email"), ({"cedula": CED2, "email": "otro@example.com", "codigo": "ana"}, "codigo")):
        with pytest.raises(repo.RegistroError) as exc:
            nuevo(conn, **kw)
        assert (exc.value.campo, exc.value.duplicado) == (campo, True)
        assert "1234567" not in str(exc.value) and "ana@example.com" not in str(exc.value)
    assert conn.execute("SELECT count(*) AS n FROM clientes").fetchone()["n"] == 1


def test_registrar_sin_la_clave_es_un_error_de_configuracion(conn, monkeypatch):
    monkeypatch.delenv("CEDULA_HMAC_KEY", raising=False)
    with pytest.raises(ConfigError):
        nuevo(conn)
    assert conn.execute("SELECT count(*) AS n FROM clientes").fetchone()["n"] == 0


def test_el_cliente_registrado_se_encuentra_por_cedula_y_su_primer_pago_suma_un_mes_despues_de_la_prueba(conn, con_clave):
    c = nuevo(conn)
    p = repo.registrar_pago(conn, CEDULA, Decimal("850"))
    assert (p.codigo, p.por_cedula) == ("ana", True)
    assert p.vence_el == sumar_meses(c.prueba_hasta + timedelta(days=1), 1)  # el mes se cuenta despues de la prueba (DF3-34)


# ------------------------------------------------------------------ quien paga desde el primer dia y el comando cambiar (DF3-57)
def test_registrar_sin_prueba_no_da_dias_gratis_y_su_bienvenida_no_habla_de_prueba(conn, con_clave):
    c = nuevo(conn, con_prueba=False)
    assert c.prueba_hasta is None
    assert conn.execute("SELECT prueba_hasta FROM clientes WHERE id = %s", (c.cliente_id,)).fetchone()["prueba_hasta"] is None
    assert repo.vence_el(conn, c.cliente_id) is None  # sin pago no hay cobertura
    t = c.bienvenida.texto
    assert t.startswith("Hola Ana Pérez. Te damos la bienvenida a tus tarjetas Anki.") and "prueba gratuita" not in t
    assert "enlace del video de YouTube" in t and "correo NUEVO" in t and "comprobante al correo de soporte" in t
    assert "{" not in t and "}" not in t


def test_el_primer_pago_de_quien_no_tiene_prueba_cuenta_desde_ese_dia(conn, con_clave):
    c = nuevo(conn, con_prueba=False)
    hoy = repo.hoy(conn)
    assert repo.registrar_pago(conn, CEDULA, Decimal("850")).vence_el == sumar_meses(hoy, 1)
    antes = hoy - timedelta(days=5)
    cid2 = repo.registrar_cliente(conn, cedula=CED2, email="otro@example.com", nombre="Pedro Gómez", con_prueba=False).cliente_id
    assert repo.registrar_pago(conn, CED2, Decimal("850"), antes).vence_el == sumar_meses(antes, 1)  # paga con su fecha real: sin dias extra
    assert cid2 != c.cliente_id


def test_cambiar_el_lote_y_el_nombre_dice_lo_anterior_y_lo_nuevo(conn, con_clave):
    cid = nuevo(conn).cliente_id
    r = repo.cambiar_cliente(conn, "ana", lote=15, nombre="  Ana   María  Pérez ")
    assert (r.codigo, r.nombre, r.por_cedula, r.bienvenida) == ("ana", "Ana María Pérez", False, None)
    assert r.cambios == {"lote": {"antes": 10, "despues": 15}, "nombre": {"antes": "Ana Pérez", "despues": "Ana María Pérez"}}
    fila = conn.execute("SELECT nombre, oraciones_por_lote, email FROM clientes WHERE id = %s", (cid,)).fetchone()
    assert (fila["nombre"], fila["oraciones_por_lote"], fila["email"]) == ("Ana María Pérez", 15, "ana@example.com")


def test_cambiar_el_correo_trae_la_bienvenida_para_el_correo_nuevo(conn, con_clave):
    nuevo(conn)
    r = repo.cambiar_cliente(conn, CEDULA, correo="  Nuevo@Example.COM ")
    assert r.por_cedula is True and r.cambios == {"correo": {"antes": "ana@example.com", "despues": "nuevo@example.com"}}
    assert r.bienvenida is not None and r.bienvenida.email == "nuevo@example.com" and r.bienvenida.codigo == "ana"
    assert "1234567" not in repr(r)


def test_cambiar_algo_que_ya_es_igual_no_cambia_nada_ni_manda_bienvenida(conn, con_clave):
    nuevo(conn)
    r = repo.cambiar_cliente(conn, "ana", correo="ANA@example.com", lote=10, nombre="Ana  Pérez")
    assert r.cambios == {} and r.bienvenida is None


def test_cambiar_un_cliente_sin_prueba_manda_la_bienvenida_de_quien_paga(conn, con_clave):
    nuevo(conn, con_prueba=False)
    b = repo.cambiar_cliente(conn, "ana", correo="otro@example.com").bienvenida
    assert b is not None and "prueba gratuita" not in b.texto


@pytest.mark.parametrize("kw, campo, duplicado", [
    ({}, "cambios", False), ({"lote": 0}, "lote", False), ({"lote": 301}, "lote", False), ({"nombre": "  "}, "nombre", False),
    ({"nombre": "x" * 101}, "nombre", False), ({"correo": "sin-arroba"}, "email", False), ({"correo": "otro@example.com"}, "email", True),
])
def test_un_cambio_no_valido_dice_cual_campo_y_no_cambia_nada(conn, con_clave, kw, campo, duplicado):
    cliente(conn, codigo="otro", cedula=CED2, email="otro@example.com")
    cid = nuevo(conn).cliente_id
    with pytest.raises(repo.RegistroError) as exc:
        repo.cambiar_cliente(conn, "ana", **kw)
    assert (exc.value.campo, exc.value.duplicado) == (campo, duplicado)
    assert "example.com" not in str(exc.value) and "1234567" not in str(exc.value)
    fila = conn.execute("SELECT nombre, oraciones_por_lote, email FROM clientes WHERE id = %s", (cid,)).fetchone()
    assert (fila["nombre"], fila["oraciones_por_lote"], fila["email"]) == ("Ana Pérez", 10, "ana@example.com")


def test_cambiar_a_un_cliente_que_no_existe_o_sin_la_clave(conn, con_clave, monkeypatch):
    nuevo(conn)
    with pytest.raises(repo.ClienteNoExiste) as exc:
        repo.cambiar_cliente(conn, "nadie", lote=5)
    assert "nadie" not in str(exc.value)
    monkeypatch.delenv("CEDULA_HMAC_KEY", raising=False)
    with pytest.raises(ConfigError):
        repo.cambiar_cliente(conn, CEDULA, lote=5)
    assert repo.cambiar_cliente(conn, "ana", lote=5).cambios["lote"]["despues"] == 5  # por codigo no necesita la clave


def test_los_textos_al_cliente_nombran_todos_los_mazos(conn):
    """DF3-65 a DF3-67: un mazo nuevo en config.DECKS debe aparecer tambien en los mensajes que ve el cliente."""
    for clave in ("bienvenida_cuerpo", "bienvenida_pago_cuerpo", "ultimo_lote"):
        texto = repo.mensaje(conn, clave, "Ana", "26 de diciembre de 2026")
        for alias, nombre in config.DECKS.items():
            if clave == "ultimo_lote" and alias == "aula":  # el contenido de clase no lo pide el cliente
                continue
            assert nombre in texto, (clave, alias)
        assert "{" not in texto, clave


def test_la_migracion_014_deja_los_mismos_textos_que_la_siembra(conn):
    claves = ("bienvenida_cuerpo", "bienvenida_pago_cuerpo", "ultimo_lote")
    leer = lambda: {f["clave"]: f["texto"] for f in conn.execute(
        "SELECT clave, texto FROM mensajes WHERE clave = ANY(%s)", (list(claves),)).fetchall()}
    sembrados = leer()
    viejo = "Para empezar a recibir contenido para estudiar, envíanos el enlace del video de YouTube que quieras estudiar, respondiendo a este mismo correo."
    for clave in claves[:2]:  # vuelve al texto anterior y aplica la migracion
        antes = sembrados[clave].split("Para empezar a recibir contenido,")[0]
        despues = sembrados[clave].split("el capítulo que estás leyendo)")[1]
        conn.execute("UPDATE mensajes SET texto = %s WHERE clave = %s", (antes + viejo + despues, clave))
    conn.execute("UPDATE mensajes SET texto = %s WHERE clave = 'ultimo_lote'", (
        "Este archivo es el último de todo el contenido generado hasta ahora. Si quieres más oraciones, envíanos otro enlace.",))
    sql = (Path(__file__).resolve().parents[1] / "db" / "migrations" / "014_mazos.sql").read_text(encoding="utf-8")
    for _ in range(2):  # repetirla no cambia nada
        conn.execute(sql)
        assert leer() == sembrados


def test_los_cuatro_textos_que_piden_el_comprobante_piden_adjuntarlo_como_archivo(conn, con_clave):
    """DF3-58: el aviso de correo de soporte solo detecta adjuntos reales, no imagenes insertadas en el mensaje."""
    frase = "Adjunta el comprobante como archivo con el clip 📎 (no lo subas como imagen) para que pueda ser procesado correctamente."
    for clave in ("aviso_prueba_cuerpo", "aviso_pago_cuerpo"):
        assert repo.mensaje(conn, clave, "Ana", "26 de diciembre de 2026").endswith(frase), clave
    for clave in ("bienvenida_cuerpo", "bienvenida_pago_cuerpo"):
        assert repo.mensaje(conn, clave, "Ana", "26 de diciembre de 2026").endswith(frase), clave
    c = nuevo(conn)
    assert c.bienvenida.texto.count(frase) == 1 and "{" not in c.bienvenida.texto


# ------------------------------------------------------------------ buscar un cliente por su correo (DF3-59)
def test_se_encuentra_al_cliente_por_su_correo_sin_importar_mayusculas_ni_espacios(conn, con_clave):
    cliente(conn, "ana", cedula=CEDULA, email="ana@example.com")
    cliente(conn, "luis", cedula=CED2, email="luis@example.com")
    assert repo.cliente_por_correo(conn, "  ANA@Example.com ") == ("ana", "Cliente ana", Decimal("850.00"))
    assert repo.cliente_por_correo(conn, "luis@example.com")[0] == "luis"
    assert repo.cliente_por_correo(conn, "otro@example.com") is None
    assert repo.cliente_por_correo(conn, "") is None
    assert repo.cliente_por_correo(conn, "example.com") is None  # no es una busqueda por parte del correo


def test_el_resultado_de_buscar_por_correo_no_trae_la_cedula(conn, con_clave):
    cliente(conn, "ana", cedula=CEDULA, email="ana@example.com")
    assert "1234567" not in repr(repo.cliente_por_correo(conn, "ana@example.com"))


# ------------------------------------------------------------------ correo de confirmacion de pago (DF3-60)
def test_un_pago_que_cubre_un_mes_trae_el_correo_de_confirmacion(conn, con_clave):
    cliente(conn, prueba=None)
    conn.execute("UPDATE clientes SET email = 'ana@example.com' WHERE codigo = 'cristofer'")
    p = repo.registrar_pago(conn, "cristofer", Decimal("850"))
    c = p.confirmacion
    assert (c.codigo, c.nombre, c.email, c.asunto, c.soporte) == ("cristofer", "Cliente cristofer", "ana@example.com", "Recibimos tu pago", None)
    assert c.texto == (f"Hola Cliente cristofer. Recibimos tu pago. Tu plan de tarjetas Anki cubre hasta el {fecha_larga(p.vence_el - timedelta(days=1))}. "
                       "Seguirás recibiendo tus tarjetas de lunes a sábado. Gracias por tu confianza.")
    assert "{" not in c.texto and "1234567" not in repr(p)


def test_la_confirmacion_dice_hasta_cuando_cubre_con_varios_meses_y_lleva_el_pie_de_soporte(conn, con_clave):
    cliente(conn, prueba=None)
    conn.execute("INSERT INTO mensajes (clave, texto) VALUES ('correo_soporte', 'ayuda@example.com')")
    p = repo.registrar_pago(conn, "cristofer", Decimal("1700"))
    assert p.meses == 2 and f"cubre hasta el {fecha_larga(p.vence_el - timedelta(days=1))}." in p.confirmacion.texto
    assert p.confirmacion.soporte == "ayuda@example.com" and p.confirmacion.texto.endswith("escríbenos a ayuda@example.com.")


def test_un_pago_menor_al_precio_no_manda_confirmacion(conn, con_clave):
    cliente(conn, prueba=None)
    assert repo.registrar_pago(conn, "cristofer", Decimal("500")).confirmacion is None


def test_un_cliente_bloqueado_no_recibe_confirmacion_pero_uno_reactivado_si(conn, con_clave):
    cliente(conn, "bloq", cedula=CED2, prueba=None, estado="bloqueado")
    assert repo.registrar_pago(conn, "bloq", Decimal("850")).confirmacion is None
    cliente(conn, "canc", cedula="003-0000000-3", prueba=None, estado="cancelado")
    p = repo.registrar_pago(conn, "canc", Decimal("850"))
    assert p.estado_despues == "activo" and p.confirmacion is not None and p.confirmacion.codigo == "canc"


def test_el_pago_repetido_no_manda_otra_confirmacion(conn, con_clave):
    cliente(conn, prueba=None)
    repo.registrar_pago(conn, "cristofer", Decimal("850"))
    with pytest.raises(repo.PagoDuplicado):
        repo.registrar_pago(conn, "cristofer", Decimal("850"))


def test_un_pago_menor_al_precio_no_confirma_ni_con_la_prueba_vigente(conn, con_clave):
    cliente(conn)  # tiene prueba gratis vigente: hay cobertura aunque el pago no sume nada
    p = repo.registrar_pago(conn, "cristofer", Decimal("500"))
    assert p.vence_el is not None and p.meses == 0 and p.confirmacion is None
