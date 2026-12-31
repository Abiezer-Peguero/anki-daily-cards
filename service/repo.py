"""Acceso a la base de datos del negocio (Fase 3: DF3-3, DF3-8 a DF3-11, DF3-13, DF3-20, DF3-27 a DF3-31, DF3-33, DF3-34).

Cada funcion recibe una conexion abierta (service.db.connect, filas como diccionarios) y NO hace commit: quien
llama decide cuando confirmar. Los errores esperados son excepciones propias; ninguna lleva datos sensibles.
"""
from __future__ import annotations

from collections.abc import Callable, Sequence
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

import psycopg
from psycopg import errors

from service.cedula import CedulaInvalida, clave_hmac, hmac_cedula
from service.lotes import POR_ENVIO, VIERNES, es_dia_de_envio, lunes_de, repartir
from service.periodo import ZONA_NEGOCIO, calcular_vencimiento, esta_cubierto, fecha_larga

CODIGO_DE_CLASE = "clase"
_PARECE_CEDULA = re.compile(r"\d{3}-?\d{7}-?\d")  # 11 digitos, con o sin guiones (001-1234567-8)

_UNIQUE_CAMPO = {
    "clientes_codigo_key": "codigo",
    "clientes_email_key": "email",
    "clientes_cedula_hmac_key": "cedula",
}
_CHECK_CAMPO = {
    "clientes_codigo_check": "codigo",
    "clientes_email_check": "email",
    "clientes_nombre_check": "nombre",
    "clientes_oraciones_por_lote_check": "oraciones_por_lote",
}


class RegistroError(Exception):
    """No se pudo registrar al cliente. `campo` dice cual dato fallo (codigo, email, cedula, plan, ...)."""

    def __init__(self, campo: str, mensaje: str, duplicado: bool = False) -> None:
        super().__init__(mensaje)
        self.campo = campo
        self.duplicado = duplicado  # True si ese dato ya lo tiene otro cliente


class ClienteNoExiste(LookupError):
    """No hay un cliente con ese id o codigo."""


class LoteNoExiste(LookupError):
    """El cliente no tiene ese numero de lote (o fue descartado)."""


class LoteYaEnviado(Exception):
    """Ese lote ya se envio: no se vuelve a enviar (DF3-8)."""


class AvisoYaEnviado(Exception):
    """Ese aviso de vencimiento ya quedo registrado para ese periodo (DF3-49)."""


class AvisoNoVigente(Exception):
    """Ese aviso ya no corresponde: el cliente no esta activo, esta fuera de la ventana o su periodo cambio (DF3-49)."""


class ContenidoRepetido(Exception):
    """Ese contenido (mismo destino, mazo, cantidad y primera oracion) ya esta cargado."""

    def __init__(self, codigo: str | None, nombre: str | None) -> None:
        destino = f"la cola de {nombre} ({codigo})" if codigo else "el contenido de clase"
        super().__init__(f"Ese contenido ya está en {destino}.")


class PagoInvalido(ValueError):
    """El monto o la fecha de un pago no sirven (P39). El mensaje nunca repite lo que escribio el operador."""


class PagoDuplicado(Exception):
    """Ya hay un pago del mismo cliente, con el mismo monto y el mismo dia: no se registra otro (P39)."""

    def __init__(self, pago_id: int, codigo: str, nombre: str, monto: Decimal, dia: date) -> None:
        super().__init__("Ya hay un pago igual registrado ese dia.")
        self.pago_id, self.codigo, self.nombre, self.monto, self.dia = pago_id, codigo, nombre, monto, dia


class PeriodoVencido(Exception):
    """El periodo de pago del cliente ya vencio: no se genera ni se envia nada hasta que pague (DF3-34)."""

    def __init__(self, vence_el: date | None) -> None:
        super().__init__("El periodo de pago del cliente esta vencido.")
        self.vence_el = vence_el


@dataclass(frozen=True)
class Lote:
    """Un envio para UN cliente: oraciones de un solo mazo, de uno o varios contenidos, con lo que el bot necesita."""

    entrega_id: int
    cliente_id: int
    codigo: str
    nombre: str
    numero_lote: int  # el numero de `enviar <codigo> <lote>`; sigue contando entre envios del mismo cliente
    deck_alias: str
    partes: list[tuple[int, int, int]]  # (contenido_id, desde, hasta) de cada contenido que aporta
    n_oraciones: int
    cierra_contenido: bool  # despues de este envio no queda nada de ese mazo
    estado: str  # generado | enviado
    indice_en_contenido: int  # el 'i' de 'envio i de k' de ese mazo
    total_lotes_contenido: int  # el 'k': los de ese mazo que ya hay mas los completos que alcanzan
    faltan_despues: int  # oraciones de ese mazo que quedan por entregar despues de este envio
    clase: bool = False  # True = contenido de clase (sale aparte de los envios semanales)
    ya_generado: bool = False  # True si ya existia sin enviar y se devuelve el mismo (DF3-27)
    job_id: str | None = None  # trabajo `armar` del .apkg de este lote (DF3-36); None si aun no se encolo


# ------------------------------------------------------------------ clientes
def crear_cliente(
    conn: psycopg.Connection[Any], *, codigo: str, nombre: str, email: str, cedula: str, plan: str,
    clave_hmac: bytes, oraciones_por_lote: int = 60, prueba_hasta: date | None = None,
) -> int:
    """Registra un cliente y devuelve su id. El codigo y el email se guardan en minusculas.

    La cedula se convierte en su HMAC (DF3-29) y no se guarda. Si algo falla lanza RegistroError con el campo.
    """
    codigo = codigo.strip().lower()
    email = email.strip().lower()
    if codigo == CODIGO_DE_CLASE:  # `cargar clase` distingue la clase de un cliente por esa palabra (DF3-61)
        raise RegistroError("codigo", f"El codigo '{CODIGO_DE_CLASE}' esta reservado para el contenido de clase.")
    if _PARECE_CEDULA.fullmatch(codigo):  # `pago <cedula o codigo>` distingue una de otro por esa forma
        raise RegistroError("codigo", "El codigo no puede parecer una cedula (11 digitos).")
    try:
        cedula_hmac = hmac_cedula(cedula, clave_hmac)
    except CedulaInvalida as exc:
        raise RegistroError("cedula", str(exc)) from None
    plan_row = conn.execute(
        "SELECT id FROM planes WHERE nombre = %s AND activo", (plan.strip().lower(),)
    ).fetchone()
    if plan_row is None:
        raise RegistroError("plan", "Ese plan no existe o no esta activo.")
    try:
        with conn.transaction():  # punto de guardado: si falla, la conexion sigue sirviendo
            row = conn.execute(
                "INSERT INTO clientes (codigo, nombre, email, cedula_hmac, plan_id, oraciones_por_lote, prueba_hasta) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id",
                (codigo, nombre.strip(), email, cedula_hmac, plan_row["id"], oraciones_por_lote, prueba_hasta),
            ).fetchone()
    except errors.UniqueViolation as exc:
        campo = _UNIQUE_CAMPO.get(exc.diag.constraint_name or "", "desconocido")
        raise RegistroError(campo, f"Ya existe un cliente con ese dato ({campo}).", duplicado=True) from None
    except errors.CheckViolation as exc:
        campo = _CHECK_CAMPO.get(exc.diag.constraint_name or "", "desconocido")
        raise RegistroError(campo, f"Valor no valido ({campo}).") from None
    return row["id"]


def clientes_activos(conn: psycopg.Connection[Any]) -> list[int]:
    """Ids de los clientes a quienes se les genera lote hoy (DF3-28): los de estado 'activo'."""
    return [r["id"] for r in conn.execute("SELECT id FROM clientes WHERE estado = 'activo' ORDER BY id")]


def id_por_codigo(conn: psycopg.Connection[Any], codigo: str) -> int:
    """Id del cliente con ese codigo (en minusculas, como se guarda). Lanza ClienteNoExiste."""
    row = conn.execute("SELECT id FROM clientes WHERE codigo = %s", (codigo.strip().lower(),)).fetchone()
    if row is None:
        raise ClienteNoExiste("No existe ese cliente.")
    return row["id"]


def vence_el(conn: psycopg.Connection[Any], cliente_id: int) -> date | None:
    """Primer dia SIN cobertura de pago del cliente, o None si nunca la tuvo (DF3-34).

    Sale de `prueba_hasta` y de sus pagos: cada uno cubre tantos meses como veces cabe el precio del plan (un pago
    menor al precio no cuenta); no hay columna aparte.
    """
    if conn.execute("SELECT 1 FROM clientes WHERE id = %s", (cliente_id,)).fetchone() is None:
        raise ClienteNoExiste("No existe ese cliente.")
    return _vence_el(conn, cliente_id)


MOTIVO_INACTIVO = "cliente_inactivo"
MOTIVO_VENCIDO = "periodo_vencido"
MOTIVO_SIN_CONTENIDO = "sin_contenido"
MOTIVO_FALTAN = "faltan_oraciones"  # tiene contenido, pero ningun mazo llega a un envio completo (DF3-75)
MOTIVO_YA_TIENE_SEMANA = "ya_tiene_el_de_esta_semana"  # solo en el reparto (DF3-75)


def motivo_sin_lote(conn: psycopg.Connection[Any], cliente_id: int, hoy: date | None = None, reparto: bool = False) -> str:
    """Por que `siguiente_lote` no dio el envio semanal (DF3-35): cliente_inactivo, periodo_vencido,
    ya_tiene_el_de_esta_semana (solo con `reparto`), faltan_oraciones o sin_contenido, en ese orden.

    Se llama justo despues de `siguiente_lote` devolver None, con la misma conexion y los mismos argumentos.
    """
    cli = conn.execute("SELECT estado FROM clientes WHERE id = %s", (cliente_id,)).fetchone()
    if cli is None:
        raise ClienteNoExiste("No existe ese cliente.")
    if cli["estado"] != "activo":
        return MOTIVO_INACTIVO
    dia = hoy or _hoy(conn)
    if not esta_cubierto(_vence_el(conn, cliente_id), dia):
        return MOTIVO_VENCIDO
    if reparto and _tiene_envio_de_la_semana(conn, cliente_id, dia):
        return MOTIVO_YA_TIENE_SEMANA
    return MOTIVO_FALTAN if any(m.disponibles for m in _mazos(conn, cliente_id)) else MOTIVO_SIN_CONTENIDO


def hoy(conn: psycopg.Connection[Any]) -> date:
    """El dia de hoy en la hora del negocio (America/Santo_Domingo), tomado de la base (DF3-37)."""
    return _hoy(conn)


def marcar_reparto(conn: psycopg.Connection[Any], dia: date) -> bool:
    """Anota que el reparto de ese dia ya empezo (DF3-40). Devuelve True SOLO la primera vez que se anota ese dia:
    quien recibe True es quien debe hacer el reparto. Es atomico: si dos llamadas llegan a la vez, la segunda espera a
    que la primera confirme y recibe False, asi que nunca reciben True las dos."""
    fila = conn.execute(
        "INSERT INTO repartos (fecha) VALUES (%s) ON CONFLICT (fecha) DO NOTHING RETURNING fecha", (dia,)
    ).fetchone()
    return fila is not None


def activos_con_codigo(conn: psycopg.Connection[Any]) -> list[tuple[int, str]]:
    """(id, codigo) de los clientes 'activos', por orden de registro: para informar el reparto diario (DF3-37)."""
    filas = conn.execute("SELECT id, codigo FROM clientes WHERE estado = 'activo' ORDER BY id").fetchall()
    return [(f["id"], f["codigo"]) for f in filas]


# ------------------------------------------------------------------ contenidos y oraciones
# Una peticion (DF3-69, DF3-86) es contenido que espera sus oraciones: un enlace, o un audio adjunto (lleva su huella
# en `enlace`).
ES_PEDIDO = "(origen = 'enlace' OR (origen = 'audio' AND enlace IS NOT NULL))"
ES_PEDIDO_C = "(c.origen = 'enlace' OR (c.origen = 'audio' AND c.enlace IS NOT NULL))"


def crear_contenido(
    conn: psycopg.Connection[Any], *, cliente_id: int | None, titulo: str, origen: str, deck_alias: str,
    enlace: str | None = None,
) -> int:
    """Registra un contenido en la cola. `cliente_id=None` es contenido de clase (de todos).

    Siempre se acepta (DF3-33): el cliente puede mandar varios contenidos; quedan en su cola y se entregan por orden
    de llegada, uno activo a la vez (ver siguiente_lote).
    """
    if cliente_id is not None:
        _bloquear_cliente(conn, cliente_id)
    try:
        with conn.transaction():
            row = conn.execute(
                "INSERT INTO contenidos (cliente_id, titulo, origen, enlace, deck_alias) "
                "VALUES (%s, %s, %s, %s, %s) RETURNING id",
                (cliente_id, titulo, origen, enlace, deck_alias),
            ).fetchone()
    except errors.CheckViolation as exc:
        raise ValueError(f"Contenido no valido ({exc.diag.constraint_name}).") from None
    return row["id"]


def cargar_oraciones(conn: psycopg.Connection[Any], contenido_id: int, pares: Sequence[tuple[str, str]]) -> int:
    """Guarda las oraciones (ingles, espanol) en posiciones 1..N y deja el contenido 'listo'. Devuelve N.

    Todo o nada. Solo vale para un contenido que aun no tiene oraciones.
    """
    if not pares:
        raise ValueError("No hay oraciones para cargar.")
    for ingles, espanol in pares:
        if not ingles.strip() or not espanol.strip():
            raise ValueError("Una oracion o su traduccion esta vacia.")
        if "|" in ingles or "|" in espanol:
            raise ValueError("Una oracion o su traduccion lleva el simbolo '|'.")
    row = conn.execute("SELECT estado FROM contenidos WHERE id = %s FOR UPDATE", (contenido_id,)).fetchone()
    if row is None:
        raise ValueError("Ese contenido no existe.")
    ya_tiene = conn.execute("SELECT 1 FROM oraciones WHERE contenido_id = %s LIMIT 1", (contenido_id,)).fetchone()
    if row["estado"] not in ("en_cola", "procesando") or ya_tiene is not None:
        raise ValueError("Ese contenido ya tiene oraciones o ya no admite cargarlas.")
    with conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO oraciones (contenido_id, posicion, ingles, espanol) VALUES (%s, %s, %s, %s)",
            [(contenido_id, i, en.strip(), es.strip()) for i, (en, es) in enumerate(pares, start=1)],
        )
    conn.execute("UPDATE contenidos SET estado = 'listo' WHERE id = %s", (contenido_id,))
    return len(pares)


def _cola(conn: psycopg.Connection[Any], cliente_id: int, registrado_en: datetime) -> list[dict[str, Any]]:
    """Contenidos 'listo' de un cliente, en orden de entrega: (id, total de oraciones, entregadas). Los suyos y los de
    clase recibidos desde que se registro (DF3-20, DF3-31)."""
    return conn.execute(
        """
        SELECT c.id, c.recibido_en, c.deck_alias, c.cliente_id, (c.recibido_en AT TIME ZONE %(zona)s)::date AS dia,
               (SELECT max(o.posicion) FROM oraciones o WHERE o.contenido_id = c.id) AS total,
               coalesce((SELECT max(e.hasta_pos) FROM entregas e
                          WHERE e.cliente_id = %(cli)s AND e.contenido_id = c.id AND e.estado <> 'descartado'), 0)
                   AS entregadas
          FROM contenidos c
         WHERE c.estado = 'listo'
           AND (c.cliente_id = %(cli)s OR (c.cliente_id IS NULL AND c.recibido_en >= %(reg)s))
         ORDER BY c.recibido_en, c.id
        """,
        {"cli": cliente_id, "reg": registrado_en, "zona": ZONA_NEGOCIO},
    ).fetchall()


# ------------------------------------------------------------------ carga a la cola (DF3-61)
@dataclass(frozen=True)
class Carga:
    """Lo que se acaba de cargar. Para contenido de clase, `codigo` es None y las cifras de la cola no aplican."""

    contenido_id: int
    codigo: str | None
    nombre: str | None
    oraciones: int
    del_mazo: int  # oraciones de ese mazo por enviar, contando estas
    por_lote: int
    mazo_antes: str | None  # el mazo que se esta enviando y va delante de este, si es otro
    aviso: str | None  # por que hoy no recibiria lotes: cliente_<estado> o periodo_vencido
    pedido_id: int | None = None  # la peticion por enlace que cerro esta carga (DF3-69)
    trabajo: str | None = None  # el job_id de la descarga de esa peticion
    abierta: int | None = None  # peticion ya entregada al operador que sigue sin oraciones (se cargo sin numero)
    sale_hoy: bool = False  # ya se puede armar el envio de esta semana, que aun no ha salido (DF3-78): basta `hoy`


def cargar_contenido(
    conn: psycopg.Connection[Any], *, codigo: str | None, titulo: str, deck_alias: str,
    pares: Sequence[tuple[str, str]], pedido: int | None = None,
    fallido: Callable[[str | None], bool] | None = None,
) -> Carga:
    """Deja un contenido nuevo, con sus oraciones, al final de la cola de un cliente (`codigo`) o como contenido de
    clase (`codigo=None`). Todo o nada. No genera lotes ni audio: eso pasa el dia que toca.

    Con `pedido` (DF3-69) las oraciones llenan esa peticion por enlace, que conserva su orden de llegada; debe ser de
    ese cliente y seguir pendiente (PedidoNoExiste si no).

    Carga aunque el cliente hoy no pueda recibir (DF3-62) y lo dice en `aviso`. Lanza ClienteNoExiste,
    ContenidoRepetido o ValueError.
    """
    if not pares:
        raise ValueError("No hay oraciones para cargar.")
    cli = None
    if codigo is not None:
        cli = conn.execute(
            "SELECT id, codigo, nombre, estado, oraciones_por_lote, registrado_en FROM clientes "
            "WHERE codigo = %s FOR UPDATE", (codigo.strip().lower(),)
        ).fetchone()
        if cli is None:
            raise ClienteNoExiste("No existe ese cliente.")
    cliente_id = cli["id"] if cli else None

    peticion = None
    if pedido is not None:
        peticion = None if cli is None else _pedido_pendiente(conn, pedido, cli["id"])
        if peticion is None:
            raise PedidoNoExiste("Ese cliente no tiene una petición pendiente con ese número.")

    repetido = conn.execute(
        """
        SELECT 1 FROM contenidos c
         WHERE c.cliente_id IS NOT DISTINCT FROM %s::integer AND c.deck_alias = %s AND c.estado <> 'descartado'
           AND (SELECT count(*) FROM oraciones o WHERE o.contenido_id = c.id) = %s
           AND EXISTS (SELECT 1 FROM oraciones o
                        WHERE o.contenido_id = c.id AND o.posicion = 1 AND o.ingles = %s)
        """,
        (cliente_id, deck_alias, len(pares), pares[0][0].strip()),
    ).fetchone()
    if repetido is not None:
        raise ContenidoRepetido(cli["codigo"] if cli else None, cli["nombre"] if cli else None)

    del_mazo = por_lote = 0
    mazo_antes = aviso = None
    sale_hoy = False
    if cli is not None:
        por_lote = cli["oraciones_por_lote"]
        if cli["estado"] != "activo":
            aviso = f"cliente_{cli['estado']}"
        elif not esta_cubierto(_vence_el(conn, cli["id"]), _hoy(conn)):
            aviso = "periodo_vencido"

    if peticion is None:
        contenido_id = crear_contenido(
            conn, cliente_id=cliente_id, titulo=titulo, origen="texto", deck_alias=deck_alias
        )
    else:
        contenido_id = peticion["id"]
        conn.execute("UPDATE contenidos SET deck_alias = %s WHERE id = %s", (deck_alias, contenido_id))
    n = cargar_oraciones(conn, contenido_id, pares)
    if cli is not None:
        mazos = _mazos(conn, cli["id"], fallido)
        del_mazo = next(m.disponibles for m in mazos if m.deck_alias == deck_alias)
        primero = next((m for m in mazos if m.disponibles >= por_lote or m.pedidos), None)
        mazo_antes = primero.deck_alias if primero is not None and primero.deck_alias != deck_alias else None
        dia = _hoy(conn)
        sale_hoy = (aviso is None and es_dia_de_envio(dia) and not _tiene_envio_de_la_semana(conn, cli["id"], dia)
                    and bool(_partes_semanales(conn, cli["id"], por_lote, fallido)))
    abierta = None
    if cli is not None and peticion is None:
        fila = conn.execute(
            f"SELECT id FROM contenidos WHERE cliente_id = %s AND {ES_PEDIDO} AND estado = 'procesando' ORDER BY id LIMIT 1",
            (cli["id"],)).fetchone()
        abierta = fila["id"] if fila else None

    return Carga(
        contenido_id=contenido_id, codigo=cli["codigo"] if cli else None, nombre=cli["nombre"] if cli else None,
        oraciones=n, del_mazo=del_mazo, por_lote=por_lote, mazo_antes=mazo_antes, aviso=aviso,
        pedido_id=peticion["id"] if peticion else None, trabajo=peticion["trabajo"] if peticion else None,
        abierta=abierta, sale_hoy=sale_hoy,
    )


# ------------------------------------------------------------------ peticiones por enlace (DF3-67, DF3-69)
class PedidoNoExiste(Exception):
    """No hay una peticion pendiente con ese numero."""


class PedidoRepetido(Exception):
    """Ese enlace ya esta en la cola de ese cliente."""


class ClienteNoActivo(Exception):
    """DF3-16: solo se atienden peticiones de clientes activos."""


class LimiteDiario(Exception):
    """El cliente ya llego a sus enlaces del dia (solo frena lo que se pide solo, E4)."""


@dataclass(frozen=True)
class Pedido:
    pedido_id: int
    codigo: str
    nombre: str
    deck_alias: str
    trabajo: str | None
    periodo_vencido: bool = False
    enlace: str | None = None
    trabajo_anterior: str | None = None  # la peticion fallida que se reutiliza tenia este trabajo


def _pedido_pendiente(conn: psycopg.Connection[Any], pedido_id: int, cliente_id: int | None = None) -> dict[str, Any] | None:
    """La fila (bloqueada) de una peticion que todavia no tiene oraciones, o None."""
    if not 0 < pedido_id < 2**62:
        return None
    return conn.execute(
        f"SELECT id, cliente_id, trabajo, recibido_en FROM contenidos WHERE id = %s AND {ES_PEDIDO} "
        "AND estado IN ('en_cola', 'procesando') AND (%s::integer IS NULL OR cliente_id = %s::integer) FOR UPDATE",
        (pedido_id, cliente_id, cliente_id),
    ).fetchone()


def crear_pedido(
    conn: psycopg.Connection[Any], *, codigo: str, enlace: str, deck_alias: str,
    reintentable: Callable[[str | None], bool], limite_diario: int | None = None,
    origen: str = "enlace", titulo: str | None = None,
) -> Pedido:
    """Deja el enlace de un cliente en su cola, sin oraciones (estado 'en_cola').

    El mismo enlace del mismo cliente se rechaza (PedidoRepetido), salvo que `reintentable(job_id)` diga que su
    descarga fallo: entonces se usa la misma peticion. Lanza ClienteNoExiste o ClienteNoActivo.
    Con `limite_diario` (E4) no entra una peticion nueva si hoy ya entraron esas (LimiteDiario); cuentan todas las
    de hoy, enlaces y audios, tambien las que pidio el operador y las descartadas.

    Con `origen='audio'` (DF3-86) la peticion es un audio adjunto: `enlace` lleva su huella (`audio:<sha256>`) y
    `titulo` el nombre del archivo.
    """
    cli = conn.execute(
        "SELECT id, codigo, nombre, estado FROM clientes WHERE codigo = %s FOR UPDATE", (codigo.strip().lower(),)
    ).fetchone()
    if cli is None:
        raise ClienteNoExiste("No existe ese cliente.")
    if cli["estado"] != "activo":
        raise ClienteNoActivo(f"Ese cliente está {cli['estado']}.")
    previa = conn.execute(
        "SELECT id, estado, trabajo FROM contenidos WHERE cliente_id = %s AND origen = %s AND enlace = %s "
        "AND estado <> 'descartado' ORDER BY id LIMIT 1", (cli["id"], origen, enlace)
    ).fetchone()
    anterior = None
    if previa is None:
        if limite_diario is not None and _peticiones_de_hoy(conn, cli["id"]) >= limite_diario:
            raise LimiteDiario(f"Ya lleva {limite_diario} enlaces o audios hoy.")
        pedido_id = crear_contenido(
            conn, cliente_id=cli["id"], titulo=(titulo or enlace)[:200], origen=origen, enlace=enlace, deck_alias=deck_alias)
    elif previa["estado"] == "en_cola" and reintentable(previa["trabajo"]):
        pedido_id, anterior = previa["id"], previa["trabajo"]
        conn.execute("UPDATE contenidos SET deck_alias = %s WHERE id = %s", (deck_alias, pedido_id))
    else:
        raise PedidoRepetido(f"Ese {origen} ya lo pidió {cli['nombre']} ({cli['codigo']}): petición {previa['id']}.")
    vencido = not esta_cubierto(_vence_el(conn, cli["id"]), _hoy(conn))
    return Pedido(pedido_id, cli["codigo"], cli["nombre"], deck_alias, None, vencido, enlace, anterior)


def _peticiones_de_hoy(conn: psycopg.Connection[Any], cliente_id: int) -> int:
    """Peticiones (enlaces y audios) que entraron hoy (dia del negocio) para ese cliente."""
    return conn.execute(
        f"SELECT count(*) AS n FROM contenidos WHERE cliente_id = %s AND {ES_PEDIDO} "
        "AND (recibido_en AT TIME ZONE %s)::date = (now() AT TIME ZONE %s)::date",
        (cliente_id, ZONA_NEGOCIO, ZONA_NEGOCIO),
    ).fetchone()["n"]


def guardar_trabajo_pedido(conn: psycopg.Connection[Any], pedido_id: int, job_id: str) -> None:
    conn.execute("UPDATE contenidos SET trabajo = %s WHERE id = %s", (job_id, pedido_id))


# ------------------------------------------------------------------ turno de los mazos (DF3-76)
@dataclass
class _Mazo:
    """Lo que un cliente tiene de UN mazo suyo: contenidos con oraciones por enviar y enlaces sin oraciones todavia."""

    deck_alias: str
    primero: tuple[datetime, int]  # (recibido_en, id) de lo mas antiguo que le queda
    pendientes: list[tuple[int, int, int]] = field(default_factory=list)  # (contenido, entregadas, total)
    pedidos: list[dict[str, Any]] = field(default_factory=list)  # peticiones por enlace abiertas, en orden

    @property
    def disponibles(self) -> int:
        return sum(total - entregadas for _, entregadas, total in self.pendientes)


def _mazo_en_curso(conn: psycopg.Connection[Any], cliente_id: int) -> str | None:
    """El mazo del ultimo envio propio del cliente."""
    fila = conn.execute(
        "SELECT c.deck_alias FROM entregas e JOIN contenidos c ON c.id = e.contenido_id "
        "WHERE e.cliente_id = %s AND c.cliente_id = e.cliente_id AND e.estado <> 'descartado' "
        "ORDER BY e.numero_lote DESC LIMIT 1", (cliente_id,)).fetchone()
    return fila["deck_alias"] if fila else None


def _mazos(conn: psycopg.Connection[Any], cliente_id: int,
           fallido: Callable[[str | None], bool] | None = None) -> list[_Mazo]:
    """Los mazos propios del cliente con algo por enviar o por procesar, en el orden en que les toca: primero el que se
    viene enviando (mientras pueda seguir) y los demas por orden de llegada. Una peticion sin entregar cuya
    transcripcion fallo (`fallido`, por su trabajo) no cuenta: no frena el .txt, el envio ni el aviso (DF3-88)."""
    mazos: dict[str, _Mazo] = {}

    def de(alias: str, llegada: tuple[datetime, int]) -> _Mazo:
        m = mazos.setdefault(alias, _Mazo(alias, llegada))
        m.primero = min(m.primero, llegada)
        return m

    for c in _cola(conn, cliente_id, datetime.max.replace(tzinfo=timezone.utc)):  # sin contenido de clase
        if c["total"] and c["entregadas"] < c["total"]:
            de(c["deck_alias"], (c["recibido_en"], c["id"])).pendientes.append((c["id"], c["entregadas"], c["total"]))
    for p in conn.execute(
        f"SELECT id, deck_alias, estado, trabajo, recibido_en, enlace FROM contenidos WHERE cliente_id = %s AND {ES_PEDIDO} "
        "AND estado IN ('en_cola', 'procesando') ORDER BY recibido_en, id", (cliente_id,)):
        if fallido is not None and p["estado"] == "en_cola" and fallido(p["trabajo"]):
            continue
        de(p["deck_alias"], (p["recibido_en"], p["id"])).pedidos.append(p)
    actual = _mazo_en_curso(conn, cliente_id)
    return sorted(mazos.values(), key=lambda m: (m.deck_alias != actual, m.primero))


def _pedido_en_turno(conn: psycopg.Connection[Any], cliente_id: int, por_envio: int,
                     fallido: Callable[[str | None], bool] | None = None) -> dict[str, Any] | None:
    """La peticion cuyo .txt toca mandar ahora, o None. Sale de uno en uno: nada mientras haya otra esperando sus
    oraciones; y solo del mazo en turno cuando a ese mazo le falta para un envio completo (DF3-75, DF3-76)."""
    mazos = _mazos(conn, cliente_id, fallido)
    if any(p["estado"] == "procesando" for m in mazos for p in m.pedidos):
        return None
    for m in mazos:
        if m.disponibles >= por_envio:
            return None  # ya hay para el proximo envio: los demas .txt esperan
        if m.pedidos:
            return m.pedidos[0]
    return None


def pedido_tiene_delante(conn: psycopg.Connection[Any], pedido_id: int,
                         fallido: Callable[[str | None], bool] | None = None) -> bool:
    return all(p.pedido_id != pedido_id for p in pedidos_en_turno(conn, fallido))


def pedido_del_trabajo(conn: psycopg.Connection[Any], job_id: str) -> Pedido | None:
    """La peticion que espera ese trabajo, o None (no es de una peticion, o ya se descarto)."""
    f = conn.execute(
        "SELECT c.id, cl.codigo, cl.nombre, c.deck_alias, c.trabajo, c.enlace FROM contenidos c JOIN clientes cl "
        f"ON cl.id = c.cliente_id WHERE c.trabajo = %s AND {ES_PEDIDO_C} AND c.estado = 'en_cola'", (job_id,)).fetchone()
    if f is None:
        return None
    return Pedido(f["id"], f["codigo"], f["nombre"], f["deck_alias"], f["trabajo"], enlace=f["enlace"])


def pedidos_en_turno(conn: psycopg.Connection[Any],
                     fallido: Callable[[str | None], bool] | None = None) -> list[Pedido]:
    """Peticiones a las que les toca: aun no entregadas al operador (una por cliente como mucho)."""
    filas = conn.execute(
        "SELECT DISTINCT cl.id, cl.codigo, cl.nombre, cl.oraciones_por_lote FROM clientes cl JOIN contenidos c "
        f"ON c.cliente_id = cl.id WHERE {ES_PEDIDO_C} AND c.estado = 'en_cola'").fetchall()
    salida = []
    for cli in filas:
        p = _pedido_en_turno(conn, cli["id"], cli["oraciones_por_lote"], fallido)
        if p is not None and p["trabajo"] is not None:
            salida.append((p["recibido_en"], p["id"], Pedido(
                p["id"], cli["codigo"], cli["nombre"], p["deck_alias"], p["trabajo"], enlace=p["enlace"])))
    return [s[2] for s in sorted(salida, key=lambda s: s[:2])]


def pedidos_en_cola(conn: psycopg.Connection[Any]) -> list[Pedido]:
    """Todas las peticiones con descarga que aun no se entregan al operador, les toque o no."""
    filas = conn.execute(
        "SELECT c.id, c.deck_alias, c.trabajo, c.enlace, cl.codigo, cl.nombre FROM contenidos c "
        "JOIN clientes cl ON cl.id = c.cliente_id "
        f"WHERE {ES_PEDIDO_C} AND c.estado = 'en_cola' AND c.trabajo IS NOT NULL ORDER BY c.recibido_en, c.id").fetchall()
    return [Pedido(f["id"], f["codigo"], f["nombre"], f["deck_alias"], f["trabajo"], enlace=f["enlace"]) for f in filas]


def marcar_pedido_entregado(conn: psycopg.Connection[Any], pedido_id: int, titulo: str | None = None) -> None:
    """El operador ya recibio el .txt de la peticion: queda 'procesando'. Repetirlo no cambia nada."""
    if _pedido_pendiente(conn, pedido_id) is None:
        raise PedidoNoExiste("No hay una petición pendiente con ese número.")
    conn.execute(
        "UPDATE contenidos SET estado = 'procesando', titulo = coalesce(%s, titulo) WHERE id = %s",
        (titulo or None, pedido_id))


@dataclass(frozen=True)
class PedidoAbierto:
    """Una peticion sin oraciones todavia, con lo que hace falta para reintentarla o avisarle al cliente."""

    pedido_id: int
    codigo: str
    nombre: str
    email: str
    deck_alias: str
    trabajo: str | None
    enlace: str
    es_audio: bool
    titulo: str
    entregado: bool  # el operador ya recibio su .txt


def pedido_abierto(conn: psycopg.Connection[Any], pedido_id: int) -> PedidoAbierto:
    """La fila (bloqueada) de una peticion 'en_cola' o 'procesando' (DF3-89, DF3-90). Lanza PedidoNoExiste."""
    f = None
    if 0 < pedido_id < 2**62:
        f = conn.execute(
            "SELECT c.id, c.deck_alias, c.trabajo, c.enlace, c.origen, c.titulo, c.estado, cl.codigo, cl.nombre, cl.email "
            f"FROM contenidos c JOIN clientes cl ON cl.id = c.cliente_id WHERE c.id = %s AND {ES_PEDIDO_C} "
            "AND c.estado IN ('en_cola', 'procesando') FOR UPDATE OF c", (pedido_id,)).fetchone()
    if f is None:
        raise PedidoNoExiste("No hay una petición pendiente con ese número.")
    return PedidoAbierto(f["id"], f["codigo"], f["nombre"], f["email"], f["deck_alias"], f["trabajo"],
                         f["enlace"], f["origen"] == "audio", f["titulo"], f["estado"] == "procesando")


def correo_de_pedido_fallido(conn: psycopg.Connection[Any], p: PedidoAbierto) -> tuple[str, str, str | None]:
    """(asunto, texto, soporte) del correo al cliente cuyo audio o enlace no se pudo procesar (DF3-89)."""
    soporte = correo_soporte(conn)
    valores = {"nombre": p.nombre, "contenido": p.titulo if p.es_audio else p.enlace}
    texto = re.sub(r"\{(nombre|contenido)\}", lambda m: valores[m.group(1)], _texto_fijo(conn, "pedido_fallido_cuerpo"))
    return (mensaje(conn, "pedido_fallido_asunto", p.nombre), con_pie_de_soporte(conn, texto, soporte), soporte)


def descartar_pedido(conn: psycopg.Connection[Any], pedido_id: int) -> Pedido:
    """`descartar <numero>`: la peticion no se va a procesar y deja de frenar a las siguientes."""
    fila = _pedido_pendiente(conn, pedido_id)
    if fila is None:
        raise PedidoNoExiste("No hay una petición pendiente con ese número.")
    conn.execute("UPDATE contenidos SET estado = 'descartado' WHERE id = %s", (pedido_id,))
    d = conn.execute(
        "SELECT c.deck_alias, cl.codigo, cl.nombre FROM contenidos c JOIN clientes cl ON cl.id = c.cliente_id "
        "WHERE c.id = %s", (pedido_id,)).fetchone()
    return Pedido(pedido_id, d["codigo"], d["nombre"], d["deck_alias"], fila["trabajo"])


def _queda_contenido_propio(conn: psycopg.Connection[Any], cliente_id: int, contenido_id: int) -> bool:
    """Si al cliente le queda contenido SUYO aparte de `contenido_id` (cargado sin terminar de entregar, o un enlace
    esperando). El de clase no cuenta. Lo usa el acuse de recibo para decir que quedo en cola."""
    return conn.execute(
        "SELECT 1 FROM contenidos WHERE cliente_id = %s AND id <> %s AND estado IN ('en_cola', 'procesando', 'listo') LIMIT 1",
        (cliente_id, contenido_id)).fetchone() is not None


# ------------------------------------------------------------------ lotes
def siguiente_lote(
    conn: psycopg.Connection[Any], cliente_id: int, hoy: date | None = None, reparto: bool = False, clase: bool = False,
    fallido: Callable[[str | None], bool] | None = None,
) -> Lote | None:
    """Genera el siguiente envio del cliente (estado 'generado') o devuelve None si no toca ninguno.

    - Cliente que no esta 'activo': None (DF3-28). Periodo de pago vencido: None, tambien con un envio sin mandar (DF3-34).
    - Si ya tiene un envio de ese tipo generado y sin enviar, devuelve ese mismo (DF3-27).
    - Sin `clase` es el envio semanal: `oraciones_por_lote` oraciones EXACTAS de un solo mazo suyo (DF3-75, DF3-76). Con
      `reparto`, como mucho uno por semana (lunes a domingo): sale el primer dia de la semana en que alcance.
    - Con `clase`, el contenido de clase recibido desde su registro y aun sin entregar (hasta 300 oraciones de un mazo);
      con `reparto`, solo el cargado antes de hoy (sale al dia siguiente de cargarlo).
    """
    cli = conn.execute(
        "SELECT id, estado, oraciones_por_lote, registrado_en FROM clientes WHERE id = %s FOR UPDATE", (cliente_id,)
    ).fetchone()
    if cli is None:
        raise ClienteNoExiste("No existe ese cliente.")
    dia = hoy or _hoy(conn)
    if cli["estado"] != "activo" or not esta_cubierto(_vence_el(conn, cliente_id), dia):
        return None
    pendiente = conn.execute(
        "SELECT e.id FROM entregas e JOIN contenidos c ON c.id = e.contenido_id WHERE e.cliente_id = %s "
        "AND e.estado = 'generado' AND (c.cliente_id IS NULL) = %s ORDER BY e.numero_lote, e.id LIMIT 1",
        (cliente_id, clase),
    ).fetchone()
    if pendiente is not None:
        return _cargar_lote(conn, pendiente["id"], ya_generado=True)

    if clase:
        partes = _partes_de_clase(conn, cliente_id, cli["registrado_en"], dia if reparto else None)
    else:
        if reparto and _tiene_envio_de_la_semana(conn, cliente_id, dia):
            return None
        partes = _partes_semanales(conn, cliente_id, cli["oraciones_por_lote"], fallido)
    if not partes:
        return None
    numero = conn.execute(
        "SELECT coalesce(max(numero_lote), 0) + 1 AS n FROM entregas WHERE cliente_id = %s AND estado <> 'descartado'",
        (cliente_id,),
    ).fetchone()["n"]
    ids = []
    for contenido_id, desde, hasta in partes:
        ids.append(conn.execute(
            "INSERT INTO entregas (cliente_id, numero_lote, contenido_id, desde_pos, hasta_pos, cierra_contenido, generado_en) "
            "VALUES (%s, %s, %s, %s, %s, (SELECT max(posicion) FROM oraciones WHERE contenido_id = %s) = %s, "
            "now() + (%s::date - (now() AT TIME ZONE %s)::date) * interval '1 day') RETURNING id",
            (cliente_id, numero, contenido_id, desde, hasta, contenido_id, hasta, dia, ZONA_NEGOCIO),
        ).fetchone()["id"])
    return _cargar_lote(conn, ids[0], ya_generado=False)


def _partes_semanales(conn: psycopg.Connection[Any], cliente_id: int, por_envio: int,
                      fallido: Callable[[str | None], bool] | None = None) -> list[tuple[int, int, int]]:
    """Las partes del envio semanal: del primer mazo que alcanza. Un mazo anterior con enlaces por procesar se espera."""
    for m in _mazos(conn, cliente_id, fallido):
        partes = repartir(m.pendientes, por_envio)
        if partes:
            return partes
        if m.pedidos:
            return []
    return []


MAX_ORACIONES_DE_CLASE = 300  # el tope de lineas de un .apkg


def _partes_de_clase(
    conn: psycopg.Connection[Any], cliente_id: int, registrado_en: datetime, antes_de: date | None
) -> list[tuple[int, int, int]]:
    pendientes = [c for c in _cola(conn, cliente_id, registrado_en)
                  if c["cliente_id"] is None and c["total"] and c["entregadas"] < c["total"]
                  and (antes_de is None or c["dia"] < antes_de)]
    if not pendientes:
        return []
    mazo = [(c["id"], c["entregadas"], c["total"]) for c in pendientes if c["deck_alias"] == pendientes[0]["deck_alias"]]
    total = min(MAX_ORACIONES_DE_CLASE, sum(t - e for _, e, t in mazo))
    return repartir(mazo, total)


def _tiene_envio_de_la_semana(conn: psycopg.Connection[Any], cliente_id: int, dia: date) -> bool:
    """True si el cliente tiene un envio propio esperando salir, o uno que salio (o se genero) en la semana de `dia`."""
    lunes = lunes_de(dia)
    return conn.execute(
        "SELECT 1 FROM entregas e JOIN contenidos c ON c.id = e.contenido_id WHERE e.cliente_id = %s "
        "AND c.cliente_id = e.cliente_id AND e.estado <> 'descartado' AND (e.estado = 'generado' OR "
        "(coalesce(e.enviado_en, e.generado_en) AT TIME ZONE %s)::date BETWEEN %s AND %s) LIMIT 1",
        (cliente_id, ZONA_NEGOCIO, lunes, lunes + timedelta(days=6)),
    ).fetchone() is not None


def _entrega_a_enviar(
    conn: psycopg.Connection[Any], codigo: str, numero_lote: int, hoy: date | None, *, bloquear: bool,
) -> tuple[int, int]:
    """(id del cliente, id de la entrega) de un lote que todavia se puede enviar. Lo comparten `marcar_enviado` y
    `preparar_envio`. Lanza ClienteNoExiste, LoteNoExiste, LoteYaEnviado o, con el periodo vencido, PeriodoVencido."""
    cli = conn.execute(
        "SELECT id FROM clientes WHERE codigo = %s" + (" FOR UPDATE" if bloquear else ""), (codigo.strip().lower(),)
    ).fetchone()
    if cli is None:
        raise ClienteNoExiste("No existe ese cliente.")
    entrega = conn.execute(
        "SELECT id, estado FROM entregas WHERE cliente_id = %s AND numero_lote = %s AND estado <> 'descartado' ORDER BY id LIMIT 1",
        (cli["id"], numero_lote),
    ).fetchone()
    if entrega is None:
        raise LoteNoExiste("Ese cliente no tiene ese lote.")
    if entrega["estado"] == "enviado":
        raise LoteYaEnviado("Ese lote ya se envio.")
    vence = _vence_el(conn, cli["id"])
    if not esta_cubierto(vence, hoy or _hoy(conn)):
        raise PeriodoVencido(vence)
    return cli["id"], entrega["id"]


def marcar_enviado(conn: psycopg.Connection[Any], codigo: str, numero_lote: int, hoy: date | None = None) -> Lote:
    """Lo que hace `enviar <codigo> <lote>` una vez mandado el .apkg: deja el lote 'enviado' (DF3-8).

    Cada contenido propio que el envio termina queda 'completado'.
    Lanza ClienteNoExiste, LoteNoExiste, LoteYaEnviado o, con el periodo de pago vencido, PeriodoVencido (DF3-34),
    sin cambiar nada. El lote ya generado queda esperando y se envia cuando el cliente pague.
    """
    cliente_id, entrega_id = _entrega_a_enviar(conn, codigo, numero_lote, hoy, bloquear=True)
    terminados = conn.execute(
        "UPDATE entregas SET estado = 'enviado', enviado_en = now() + (%s::date - (now() AT TIME ZONE %s)::date) * interval '1 day' "
        "WHERE cliente_id = %s AND numero_lote = %s AND estado <> 'descartado' RETURNING contenido_id, cierra_contenido",
        (hoy or _hoy(conn), ZONA_NEGOCIO, cliente_id, numero_lote),
    ).fetchall()
    for fila in terminados:
        if fila["cierra_contenido"]:
            conn.execute("UPDATE contenidos SET estado = 'completado' WHERE id = %s AND cliente_id IS NOT NULL",
                         (fila["contenido_id"],))
    return _cargar_lote(conn, entrega_id, ya_generado=False)


@dataclass(frozen=True)
class Envio:
    """Lo que n8n necesita para mandar el correo de un lote (DF3-38): a quien, con que texto y que archivo adjuntar."""

    lote: Lote
    email: str
    asunto: str
    texto: str
    soporte: str | None = None  # correo de soporte (DF3-52): ya va en la ultima linea del texto y es el Reply-To; None si no hay


def preparar_envio(
    conn: psycopg.Connection[Any], codigo: str, numero_lote: int, hoy: date | None = None,
    nombres: dict[str, str] | None = None,
) -> Envio:
    """Datos del correo de un envio, SIN cambiar nada (solo lectura). Mismas reglas que `marcar_enviado`: lanza
    ClienteNoExiste, LoteNoExiste, LoteYaEnviado o PeriodoVencido. El texto sale de `mensajes`: `correo_asunto` y
    `correo_cuerpo` para el envio semanal, `clase_asunto` y `clase_cuerpo` para el de clase (DF3-78). `nombres`: alias ->
    nombre del mazo. Ya no hay aviso de ultimo lote: lo reemplaza el aviso del viernes (DF3-75)."""
    cliente_id, entrega_id = _entrega_a_enviar(conn, codigo, numero_lote, hoy, bloquear=False)
    lote = _cargar_lote(conn, entrega_id, ya_generado=False)
    email = conn.execute("SELECT email FROM clientes WHERE id = %s", (cliente_id,)).fetchone()["email"]
    tipo = "clase" if lote.clase else "correo"
    datos = {"mazo": (nombres or {}).get(lote.deck_alias, lote.deck_alias), "cantidad": lote.n_oraciones}
    texto = mensaje(conn, f"{tipo}_cuerpo", lote.nombre, **datos)
    soporte = correo_soporte(conn)
    asunto = mensaje(conn, f"{tipo}_asunto", lote.nombre, **datos)
    return Envio(lote, email, asunto, con_pie_de_soporte(conn, texto, soporte), soporte)


def armar_txt(conn: psycopg.Connection[Any], entrega_id: int) -> str:
    """El .txt del envio en el formato de siempre: '@deck: <alias>' y una linea 'ingles | espanol' por oracion."""
    partes = conn.execute(
        "SELECT p.contenido_id, p.desde_pos, p.hasta_pos, c.deck_alias FROM entregas e "
        "JOIN entregas p ON p.cliente_id = e.cliente_id AND p.numero_lote = e.numero_lote AND p.estado <> 'descartado' "
        "JOIN contenidos c ON c.id = p.contenido_id WHERE e.id = %s ORDER BY p.id",
        (entrega_id,),
    ).fetchall()
    if not partes:
        raise LoteNoExiste("No existe esa entrega.")
    lineas = []
    for e in partes:
        filas = conn.execute(
            "SELECT ingles, espanol FROM oraciones WHERE contenido_id = %s AND posicion BETWEEN %s AND %s ORDER BY posicion",
            (e["contenido_id"], e["desde_pos"], e["hasta_pos"]),
        ).fetchall()
        if len(filas) != e["hasta_pos"] - e["desde_pos"] + 1:
            raise RuntimeError("El lote no tiene todas sus oraciones en la base.")
        lineas += [f"{f['ingles']} | {f['espanol']}\n" for f in filas]
    return f"@deck: {partes[0]['deck_alias']}\n" + "".join(lineas)


def guardar_job(conn: psycopg.Connection[Any], entrega_id: int, job_id: str) -> None:
    """Deja anotado que el .apkg de ese lote lo hace el trabajo `job_id` (DF3-36). Reemplaza al anterior, si habia."""
    cambiadas = conn.execute(
        "UPDATE entregas SET job_id = %s WHERE (cliente_id, numero_lote) = "
        "(SELECT cliente_id, numero_lote FROM entregas WHERE id = %s) AND estado <> 'descartado'", (job_id, entrega_id)).rowcount
    if cambiadas < 1:
        raise LoteNoExiste("No existe esa entrega.")


_MARCADOR = re.compile(r"\{(nombre|fecha|detalle|datos_de_pago|mazo|cantidad)\}")


def _texto_fijo(conn: psycopg.Connection[Any], clave: str) -> str:
    row = conn.execute("SELECT texto FROM mensajes WHERE clave = %s", (clave,)).fetchone()
    if row is None:
        raise LookupError(f"No existe el mensaje '{clave}'.")
    return row["texto"]


def mensaje(
    conn: psycopg.Connection[Any], clave: str, nombre: str, fecha: str | None = None, mazo: str | None = None,
    cantidad: int | None = None,
) -> str:
    """Un texto fijo de la tabla `mensajes` con sus marcadores reemplazados: {nombre}; {fecha} (el texto de la fecha ya
    escrita, p. ej. 26 de diciembre de 2026); {mazo} y {cantidad} (mazo y numero de oraciones de un envio). Si el mensaje
    lleva uno de esos y no se da, es un error para no mandar la llave al cliente. Y {datos_de_pago}, que se toma de la clave
    `datos_de_pago` (solo con {nombre} reemplazado en ella).
    Todo se reemplaza en una sola pasada: un valor que traiga llaves (un nombre raro) no se vuelve a interpretar."""
    texto = _texto_fijo(conn, clave)

    def valor(m: re.Match[str]) -> str:
        marcador = m.group(1)
        if marcador == "nombre":
            return nombre
        if marcador in ("fecha", "mazo", "cantidad"):
            dado = {"fecha": fecha, "mazo": mazo, "cantidad": cantidad}[marcador]
            if dado is None:
                raise ValueError(f"El mensaje '{clave}' lleva {{{marcador}}} y no se dio ese dato.")
            return str(dado)
        return _texto_fijo(conn, "datos_de_pago").replace("{nombre}", nombre)

    return _MARCADOR.sub(valor, texto)


def correo_soporte(conn: psycopg.Connection[Any]) -> str | None:
    """El correo de soporte (DF3-52): el texto de la clave `correo_soporte` de `mensajes`, o None si no se cargo. Sin esa
    clave los correos salen como siempre, sin pie y sin Reply-To (no se inventa ninguna direccion)."""
    fila = conn.execute("SELECT texto FROM mensajes WHERE clave = 'correo_soporte'").fetchone()
    return fila["texto"].strip() if fila is not None else None


def con_pie_de_soporte(conn: psycopg.Connection[Any], texto: str, soporte: str | None) -> str:
    """Agrega al final del correo la linea de soporte (clave `soporte_pie`, con {soporte}) como ultimo parrafo. Sin
    correo de soporte devuelve el texto igual. El pie lo pone el servicio, asi ningun correo puede salir sin el."""
    if soporte is None:
        return texto
    return texto + "\n\n" + _texto_fijo(conn, "soporte_pie").replace("{soporte}", soporte)


# ------------------------------------------------------------------ aviso de vencimiento (DF3-49, DF3-50)
DIAS_AVISO = 3  # el aviso sale desde 3 dias antes del primer dia sin cobertura hasta el dia anterior a ese
TIPO_AVISO_PRUEBA = "prueba"  # el cliente todavia no tiene ningun pago que cuente: su periodo es la prueba gratuita
TIPO_AVISO_PAGO = "pago"


@dataclass(frozen=True)
class Aviso:
    """Un aviso de vencimiento listo para mandar por correo (solo datos: no cambia nada hasta `marcar_aviso`)."""

    codigo: str
    nombre: str
    email: str
    tipo: str
    vence_el: date  # primer dia sin cobertura
    cubierto_hasta: date  # ultimo dia con cobertura
    asunto: str
    texto: str
    soporte: str | None = None  # igual que en Envio (DF3-52)


def avisos_de_vencimiento(conn: psycopg.Connection[Any], hoy: date | None = None) -> list[Aviso]:
    """Los avisos de vencimiento que toca mandar hoy, por orden de registro, SIN cambiar nada (solo lectura).

    Toca avisar a un cliente 'activo' cuando hoy esta entre `vence_el - 3 dias` y el dia anterior a `vence_el` (incluidos) y
    para ese periodo todavia no se registro el aviso. Es una ventana, no un dia exacto: si el servicio estuvo apagado el
    dia justo, el aviso sale al siguiente. El aviso es de la prueba gratuita si el cliente aun no tiene un pago que
    cuente, y del periodo pagado si ya lo tiene (cada uno con su asunto y texto en `mensajes`).
    """
    dia = hoy or _hoy(conn)
    soporte = correo_soporte(conn)
    avisos = []
    for cid in clientes_activos(conn):
        periodo = _periodo_a_avisar(conn, cid, dia)
        if periodo is None:
            continue
        cli, vence, tipo = periodo
        if _aviso_registrado(conn, cid, tipo, vence):
            continue
        ultimo_dia = vence - timedelta(days=1)
        avisos.append(Aviso(
            codigo=cli["codigo"], nombre=cli["nombre"], email=cli["email"], tipo=tipo, vence_el=vence,
            cubierto_hasta=ultimo_dia,
            asunto=mensaje(conn, f"aviso_{tipo}_asunto", cli["nombre"], fecha_larga(ultimo_dia)),
            texto=con_pie_de_soporte(conn, mensaje(conn, f"aviso_{tipo}_cuerpo", cli["nombre"], fecha_larga(ultimo_dia)), soporte),
            soporte=soporte,
        ))
    return avisos


def marcar_aviso(conn: psycopg.Connection[Any], codigo: str, vence_el: date, hoy: date | None = None) -> str:
    """Deja registrado que el aviso de vencimiento de ese periodo ya se mando (lo hace n8n SOLO si el correo salio).
    Devuelve el tipo ('prueba' o 'pago'). Lanza ClienteNoExiste, AvisoNoVigente (el cliente no esta activo, esta fuera de
    la ventana o su `vence_el` ya no es el dado) o AvisoYaEnviado; en los tres casos no cambia nada."""
    cliente_id = id_por_codigo(conn, codigo)
    _bloquear_cliente(conn, cliente_id)
    periodo = _periodo_a_avisar(conn, cliente_id, hoy or _hoy(conn))
    if periodo is None or periodo[1] != vence_el:
        raise AvisoNoVigente("Ese aviso ya no corresponde al periodo actual del cliente.")
    _, vence, tipo = periodo
    fila = conn.execute(
        "INSERT INTO avisos (cliente_id, tipo, vence_el) VALUES (%s, %s, %s) "
        "ON CONFLICT (cliente_id, tipo, vence_el) DO NOTHING RETURNING id",
        (cliente_id, tipo, vence),
    ).fetchone()
    if fila is None:
        raise AvisoYaEnviado("Ese aviso ya se envio para este periodo.")
    return tipo


# ------------------------------------------------------------------ pagos (P39, paso 1)
MONTO_MAXIMO = Decimal("1000000")  # tope contra errores de tecleo (el campo admite mas)
DIAS_ATRAS_MAXIMO = 366  # una fecha mas vieja se toma como error de tecleo


@dataclass(frozen=True)
class ConfirmacionPago:
    """El correo «Recibimos tu pago» que n8n manda al cliente (DF3-60): ya lleva el nombre, la fecha y el pie de soporte."""

    codigo: str
    nombre: str
    email: str
    asunto: str
    texto: str
    soporte: str | None


@dataclass(frozen=True)
class PagoRegistrado:
    """Lo que paso al registrar un pago: sin la cedula (nunca se devuelve ni se guarda)."""

    pago_id: int
    codigo: str
    nombre: str
    monto: Decimal
    dia: date
    por_cedula: bool
    estado_antes: str
    estado_despues: str
    precio_mensual: Decimal
    meses: int  # meses que cubre este pago (0 si es menor al precio: no suma cobertura, DF3-34)
    vence_el: date | None  # primer dia sin cobertura despues de este pago
    confirmacion: ConfirmacionPago | None = None  # None si el pago no cubre un mes o el cliente sigue bloqueado: no se le escribe


def cliente_por_identificador(conn: psycopg.Connection[Any], identificador: str, *, bloquear: bool = False) -> tuple[Any, bool]:
    """(fila del cliente, por_cedula). 11 digitos (con o sin guiones) = cedula: se busca por su HMAC; otra cosa = codigo.
    Lanza ClienteNoExiste (sin repetir lo escrito) o ConfigError si falta CEDULA_HMAC_KEY."""
    texto = identificador.strip()
    por_cedula = _PARECE_CEDULA.fullmatch(texto) is not None
    candado = " FOR UPDATE" if bloquear else ""
    if por_cedula:
        fila = conn.execute(
            "SELECT id, codigo, nombre, email, estado, plan_id FROM clientes WHERE cedula_hmac = %s" + candado,
            (hmac_cedula(texto, clave_hmac()),),
        ).fetchone()
    else:
        fila = conn.execute(
            "SELECT id, codigo, nombre, email, estado, plan_id FROM clientes WHERE codigo = %s" + candado, (texto.lower(),)
        ).fetchone()
    if fila is None:
        raise ClienteNoExiste("No existe ese cliente.")
    return fila, por_cedula


def registrar_pago(
    conn: psycopg.Connection[Any], identificador: str, monto: Decimal, fecha: date | None = None, hoy: date | None = None
) -> PagoRegistrado:
    """Registra un pago del cliente (por codigo o cedula). Sin `fecha`, es de hoy (hora del negocio).

    Un pago menor al precio del plan se guarda pero no suma cobertura (DF3-34). Un pago de un cliente `inactivo` o
    `cancelado` lo reactiva; uno `bloqueado` sigue bloqueado (C5). Dos pagos del mismo cliente con el mismo monto y el
    mismo dia no se registran (PagoDuplicado). Lanza ClienteNoExiste, PagoInvalido o PagoDuplicado sin cambiar nada.
    """
    try:
        monto = Decimal(monto)
    except (InvalidOperation, TypeError, ValueError):
        raise PagoInvalido("El monto no es un numero.") from None
    if not monto.is_finite() or monto <= 0 or monto > MONTO_MAXIMO or monto != monto.quantize(Decimal("0.01")):
        raise PagoInvalido("El monto debe ser mayor que 0, de hasta 1,000,000 y con a lo sumo 2 decimales.")
    monto = monto.quantize(Decimal("0.01"))  # siempre con 2 decimales, como se guarda (850 -> 850.00)
    dia_hoy = hoy or _hoy(conn)
    dia = fecha or dia_hoy
    if dia > dia_hoy:
        raise PagoInvalido("La fecha del pago no puede ser futura.")
    if dia < dia_hoy - timedelta(days=DIAS_ATRAS_MAXIMO):
        raise PagoInvalido(f"La fecha del pago no puede ser de hace mas de {DIAS_ATRAS_MAXIMO} dias.")
    cli, por_cedula = cliente_por_identificador(conn, identificador, bloquear=True)
    repetido = conn.execute(
        "SELECT id FROM pagos WHERE cliente_id = %s AND monto = %s AND (pagado_en AT TIME ZONE %s)::date = %s LIMIT 1",
        (cli["id"], monto, ZONA_NEGOCIO, dia),
    ).fetchone()
    if repetido is not None:
        raise PagoDuplicado(repetido["id"], cli["codigo"], cli["nombre"], monto, dia)
    if fecha is None:
        pago = conn.execute(
            "INSERT INTO pagos (cliente_id, pagado_en, monto) VALUES (%s, now(), %s) RETURNING id", (cli["id"], monto)
        ).fetchone()
    else:  # un pago de otro dia se guarda al mediodia de ese dia en la hora del negocio
        pago = conn.execute(
            "INSERT INTO pagos (cliente_id, pagado_en, monto) VALUES (%s, (%s::date + time '12:00') AT TIME ZONE %s, %s) "
            "RETURNING id",
            (cli["id"], dia, ZONA_NEGOCIO, monto),
        ).fetchone()
    estado_despues = cli["estado"]
    if cli["estado"] in ("inactivo", "cancelado"):
        conn.execute("UPDATE clientes SET estado = 'activo' WHERE id = %s", (cli["id"],))
        estado_despues = "activo"
    precio = conn.execute("SELECT precio_mensual FROM planes WHERE id = %s", (cli["plan_id"],)).fetchone()["precio_mensual"]
    meses = int(monto // precio)
    vence = _vence_el(conn, cli["id"])
    confirmacion = None
    if meses >= 1 and estado_despues != "bloqueado" and vence is not None:
        soporte = correo_soporte(conn)
        texto = mensaje(conn, "pago_cuerpo", cli["nombre"], fecha_larga(vence - timedelta(days=1)))
        confirmacion = ConfirmacionPago(
            codigo=cli["codigo"], nombre=cli["nombre"], email=cli["email"], asunto=mensaje(conn, "pago_asunto", cli["nombre"]),
            texto=con_pie_de_soporte(conn, texto, soporte), soporte=soporte,
        )
    return PagoRegistrado(
        pago_id=pago["id"], codigo=cli["codigo"], nombre=cli["nombre"], monto=monto, dia=dia, por_cedula=por_cedula,
        estado_antes=cli["estado"], estado_despues=estado_despues, precio_mensual=precio, meses=meses, vence_el=vence,
        confirmacion=confirmacion,
    )


# ------------------------------------------------------------------ registrar clientes nuevos (P39, paso 2; DF3-56)
PRUEBA_DIAS = 14  # toda persona registrada con `registrar` tiene 14 dias de prueba gratis: no cambia (DF3-56)
LOTE_MINIMO, LOTE_MAXIMO = 1, 300  # 300 = el limite de lineas de POST /jobs/armar
NOMBRE_MAXIMO = 100


@dataclass(frozen=True)
class Bienvenida:
    """El correo de bienvenida de un cliente: lo manda n8n. El texto ya lleva el nombre, la fecha y el pie de soporte."""

    codigo: str
    nombre: str
    email: str
    asunto: str
    texto: str
    soporte: str | None


@dataclass(frozen=True)
class ClienteRegistrado:
    cliente_id: int
    codigo: str
    nombre: str
    email: str
    oraciones_por_lote: int
    prueba_hasta: date | None  # None = paga desde el primer dia, sin prueba gratis (DF3-57)
    bienvenida: Bienvenida


@dataclass(frozen=True)
class ClienteCambiado:
    """Lo que cambio `cambiar_cliente`: `cambios` trae solo los campos que de verdad cambiaron, con su valor antes y despues."""

    codigo: str
    nombre: str
    por_cedula: bool
    cambios: dict[str, dict[str, Any]]
    bienvenida: Bienvenida | None  # solo si cambio el correo: se le manda la bienvenida al correo nuevo (DF3-57)


def codigo_desde_nombre(conn: psycopg.Connection[Any], nombre: str) -> str:
    """Codigo libre a partir del primer nombre: minusculas, sin tildes ni signos; si ya existe, con numero (ana, ana2, ana3)."""
    primero = nombre.split()[0] if nombre.split() else ""
    base = re.sub(r"[^a-z0-9]", "", unicodedata.normalize("NFKD", primero).encode("ascii", "ignore").decode().lower())[:40]
    base = base or "cliente"
    candidato, n = base, 1
    while conn.execute("SELECT 1 FROM clientes WHERE codigo = %s", (candidato,)).fetchone() is not None:
        n += 1
        candidato = f"{base}{n}"
    return candidato


def bienvenida_de(conn: psycopg.Connection[Any], codigo: str) -> Bienvenida:
    """El correo de bienvenida de un cliente que ya existe, solo lectura: con la fecha en que termina su prueba, o la version
    de quien paga desde el primer dia (sin prueba, DF3-57) si no tiene. Lanza ClienteNoExiste."""
    fila = conn.execute(
        "SELECT codigo, nombre, email, prueba_hasta, oraciones_por_lote FROM clientes WHERE codigo = %s",
        (codigo.strip().lower(),)
    ).fetchone()
    if fila is None:
        raise ClienteNoExiste("No existe ese cliente.")
    if fila["prueba_hasta"] is None:
        texto = mensaje(conn, "bienvenida_pago_cuerpo", fila["nombre"], cantidad=fila["oraciones_por_lote"])
    else:
        texto = mensaje(conn, "bienvenida_cuerpo", fila["nombre"], fecha_larga(fila["prueba_hasta"]),
                        cantidad=fila["oraciones_por_lote"])
    soporte = correo_soporte(conn)
    return Bienvenida(
        codigo=fila["codigo"], nombre=fila["nombre"], email=fila["email"], asunto=mensaje(conn, "bienvenida_asunto", fila["nombre"]),
        texto=con_pie_de_soporte(conn, texto, soporte), soporte=soporte,
    )


def registrar_cliente(
    conn: psycopg.Connection[Any], *, cedula: str, email: str, nombre: str, lote: int = POR_ENVIO, codigo: str | None = None,
    hoy: date | None = None, con_prueba: bool = True,
) -> ClienteRegistrado:
    """Registra a una persona NUEVA con el plan unico y 14 dias de prueba gratis (DF3-56) y arma su correo de bienvenida.
    Con `con_prueba=False` (quien paga desde el primer dia, DF3-57) no tiene prueba: su servicio empieza con su primer pago.

    El codigo sale del primer nombre (con numero si ya existe) salvo que se indique. La cedula se guarda solo como HMAC.
    Lanza RegistroError con el campo que fallo (nunca repite el valor) y ConfigError si falta CEDULA_HMAC_KEY.
    """
    nombre = " ".join(nombre.split())
    if not nombre or len(nombre) > NOMBRE_MAXIMO:
        raise RegistroError("nombre", f"El nombre debe tener de 1 a {NOMBRE_MAXIMO} caracteres.")
    if not LOTE_MINIMO <= lote <= LOTE_MAXIMO:
        raise RegistroError("lote", f"El lote debe ser de {LOTE_MINIMO} a {LOTE_MAXIMO} oraciones.")
    if codigo is not None and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", codigo.strip()) is None:
        raise RegistroError("codigo", "El codigo solo puede tener letras, numeros, _ y -, hasta 64.")
    dia = hoy or _hoy(conn)
    codigo_final = codigo.strip().lower() if codigo is not None else codigo_desde_nombre(conn, nombre)
    cid = crear_cliente(
        conn, codigo=codigo_final, nombre=nombre, email=email, cedula=cedula, plan="unico", clave_hmac=clave_hmac(),
        oraciones_por_lote=lote, prueba_hasta=dia + timedelta(days=PRUEBA_DIAS) if con_prueba else None,
    )
    fila = conn.execute("SELECT codigo, nombre, email, oraciones_por_lote, prueba_hasta FROM clientes WHERE id = %s", (cid,)).fetchone()
    return ClienteRegistrado(
        cliente_id=cid, codigo=fila["codigo"], nombre=fila["nombre"], email=fila["email"],
        oraciones_por_lote=fila["oraciones_por_lote"], prueba_hasta=fila["prueba_hasta"], bienvenida=bienvenida_de(conn, fila["codigo"]),
    )


# ------------------------------------------------------------------ baja y reactivacion (DF3-82)
@dataclass(frozen=True)
class CambioDeEstado:
    codigo: str
    nombre: str
    cambio: bool  # False: ya estaba asi y no se toco nada
    descartadas: int = 0  # peticiones sin procesar descartadas por la baja
    guardadas: int = 0  # oraciones propias sin enviar, que se conservan
    vence_el: date | None = None
    cubierto: bool = False
    trabajos: tuple[str, ...] = ()  # los de las peticiones que descarto la baja


class ClienteBloqueado(Exception):
    """Un cliente bloqueado no se da de baja ni se reactiva desde el bot (el mensaje lleva nombre y codigo)."""


def _para_cambiar_estado(conn: psycopg.Connection[Any], codigo: str) -> dict[str, Any]:
    cli = conn.execute("SELECT id, codigo, nombre, estado FROM clientes WHERE codigo = %s FOR UPDATE",
                       (codigo.strip().lower(),)).fetchone()
    if cli is None:
        raise ClienteNoExiste("No existe ese cliente.")
    if cli["estado"] == "bloqueado":
        raise ClienteBloqueado(f"{cli['nombre']} ({cli['codigo']}) está bloqueado.")
    return cli


def dar_de_baja(conn: psycopg.Connection[Any], codigo: str) -> CambioDeEstado:
    """`baja <codigo>`: el cliente queda `cancelado` y sus enlaces sin procesar se descartan. Sus oraciones y sus
    pagos se conservan: si vuelve (con `reactivar` o pagando) sigue donde quedo. Repetirlo no cambia nada."""
    cli = _para_cambiar_estado(conn, codigo)
    if cli["estado"] == "cancelado":
        return CambioDeEstado(cli["codigo"], cli["nombre"], cambio=False)
    descartadas = conn.execute(
        f"UPDATE contenidos SET estado = 'descartado' WHERE cliente_id = %s AND {ES_PEDIDO} "
        "AND estado IN ('en_cola', 'procesando') RETURNING trabajo", (cli["id"],)).fetchall()
    conn.execute("UPDATE clientes SET estado = 'cancelado' WHERE id = %s", (cli["id"],))
    guardadas = sum(total - entregadas for m in _mazos(conn, cli["id"]) for _, entregadas, total in m.pendientes)
    return CambioDeEstado(cli["codigo"], cli["nombre"], cambio=True, descartadas=len(descartadas), guardadas=guardadas,
                          trabajos=tuple(f["trabajo"] for f in descartadas if f["trabajo"]))


def reactivar(conn: psycopg.Connection[Any], codigo: str) -> CambioDeEstado:
    """`reactivar <codigo>`: vuelve a `activo`. No regala cobertura ni recupera lo descartado."""
    cli = _para_cambiar_estado(conn, codigo)
    if cli["estado"] == "activo":
        return CambioDeEstado(cli["codigo"], cli["nombre"], cambio=False)
    conn.execute("UPDATE clientes SET estado = 'activo' WHERE id = %s", (cli["id"],))
    vence = _vence_el(conn, cli["id"])
    return CambioDeEstado(cli["codigo"], cli["nombre"], cambio=True, vence_el=vence,
                          cubierto=esta_cubierto(vence, _hoy(conn)))


def cliente_por_correo(conn: psycopg.Connection[Any], correo: str) -> tuple[str, str, Any] | None:
    """(codigo, nombre, precio mensual de su plan) del cliente con ese correo, o None. Solo lectura: nunca devuelve la cedula.
    Lo usa el aviso del correo de soporte para decir de quien es el correo que llego (DF3-59)."""
    fila = conn.execute(
        "SELECT c.codigo, c.nombre, pl.precio_mensual FROM clientes c JOIN planes pl ON pl.id = c.plan_id WHERE c.email = %s",
        (correo.strip().lower(),),
    ).fetchone()
    return None if fila is None else (fila["codigo"], fila["nombre"], fila["precio_mensual"])


@dataclass(frozen=True)
class ClienteDeContenido:
    codigo: str
    nombre: str
    email: str
    estado: str
    periodo_vencido: bool
    tiene_contenido: bool  # le queda contenido suyo por delante (el de clase no cuenta)


def cliente_de_contenido(conn: psycopg.Connection[Any], correo: str) -> ClienteDeContenido | None:
    """El cliente que escribio al buzon del negocio, o None (DF3-73). Solo lectura: nunca devuelve la cedula."""
    f = conn.execute(
        "SELECT id, codigo, nombre, email, estado FROM clientes WHERE email = %s", (correo.strip().lower(),)
    ).fetchone()
    if f is None:
        return None
    return ClienteDeContenido(
        f["codigo"], f["nombre"], f["email"], f["estado"],
        periodo_vencido=not esta_cubierto(_vence_el(conn, f["id"]), _hoy(conn)),
        tiene_contenido=_queda_contenido_propio(conn, f["id"], 0),
    )


def cambiar_cliente(
    conn: psycopg.Connection[Any], identificador: str, *, correo: str | None = None, lote: int | None = None, nombre: str | None = None,
) -> ClienteCambiado:
    """Cambia el correo, el lote (oraciones por lote) o el nombre de un cliente (por codigo o cedula). Solo cambia lo que se da y
    solo lo que de verdad es distinto. Si cambia el correo, trae la bienvenida para mandarla al correo nuevo (DF3-57). El codigo y la
    cedula no se cambian. Lanza ClienteNoExiste o RegistroError (campo; nunca repite el valor) sin cambiar nada."""
    if correo is None and lote is None and nombre is None:
        raise RegistroError("cambios", "No indicaste nada que cambiar.")
    if lote is not None and not LOTE_MINIMO <= lote <= LOTE_MAXIMO:
        raise RegistroError("lote", f"El lote debe ser de {LOTE_MINIMO} a {LOTE_MAXIMO} oraciones.")
    if nombre is not None:
        nombre = " ".join(nombre.split())
        if not nombre or len(nombre) > NOMBRE_MAXIMO:
            raise RegistroError("nombre", f"El nombre debe tener de 1 a {NOMBRE_MAXIMO} caracteres.")
    if correo is not None:
        correo = correo.strip().lower()
    cli, por_cedula = cliente_por_identificador(conn, identificador, bloquear=True)
    actual = conn.execute("SELECT email, oraciones_por_lote, nombre FROM clientes WHERE id = %s", (cli["id"],)).fetchone()
    cambios: dict[str, dict[str, Any]] = {}
    for campo, columna, nuevo in (("correo", "email", correo), ("lote", "oraciones_por_lote", lote), ("nombre", "nombre", nombre)):
        if nuevo is not None and nuevo != actual[columna]:
            cambios[campo] = {"antes": actual[columna], "despues": nuevo, "columna": columna}
    if cambios:
        try:
            with conn.transaction():  # punto de guardado: si falla, la conexion sigue sirviendo
                conn.execute(
                    "UPDATE clientes SET " + ", ".join(f"{c['columna']} = %s" for c in cambios.values()) + " WHERE id = %s",
                    (*[c["despues"] for c in cambios.values()], cli["id"]),
                )
        except errors.UniqueViolation as exc:
            campo = _UNIQUE_CAMPO.get(exc.diag.constraint_name or "", "desconocido")
            raise RegistroError(campo, f"Ya existe un cliente con ese dato ({campo}).", duplicado=True) from None
        except errors.CheckViolation as exc:
            campo = _CHECK_CAMPO.get(exc.diag.constraint_name or "", "desconocido")
            raise RegistroError(campo, f"Valor no valido ({campo}).") from None
    for c in cambios.values():
        c.pop("columna")
    final = conn.execute("SELECT nombre FROM clientes WHERE id = %s", (cli["id"],)).fetchone()["nombre"]
    return ClienteCambiado(
        codigo=cli["codigo"], nombre=final, por_cedula=por_cedula, cambios=cambios,
        bienvenida=bienvenida_de(conn, cli["codigo"]) if "correo" in cambios else None,
    )


# ------------------------------------------------------------------ internos
def _bloquear_cliente(conn: psycopg.Connection[Any], cliente_id: int) -> None:
    """Bloquea la fila del cliente hasta el final de la transaccion: dos peticiones del mismo cliente no se cruzan."""
    if conn.execute("SELECT 1 FROM clientes WHERE id = %s FOR UPDATE", (cliente_id,)).fetchone() is None:
        raise ClienteNoExiste("No existe ese cliente.")


def _periodo_a_avisar(conn: psycopg.Connection[Any], cliente_id: int, dia: date) -> tuple[Any, date, str] | None:
    """(fila del cliente, vence_el, tipo) si ese cliente esta activo y `dia` cae en la ventana de aviso; si no, None.
    No mira si el aviso ya se registro."""
    cli = conn.execute("SELECT codigo, nombre, email, estado FROM clientes WHERE id = %s", (cliente_id,)).fetchone()
    if cli is None or cli["estado"] != "activo":
        return None
    vence = _vence_el(conn, cliente_id)
    if vence is None or not (vence - timedelta(days=DIAS_AVISO) <= dia < vence):
        return None
    tipo = TIPO_AVISO_PAGO if _tiene_pagos_que_cuentan(conn, cliente_id) else TIPO_AVISO_PRUEBA
    return cli, vence, tipo


def _tiene_pagos_que_cuentan(conn: psycopg.Connection[Any], cliente_id: int) -> bool:
    """True si el cliente tiene algun pago que cubre un mes (mismo criterio que `_vence_el`: monto >= precio del plan)."""
    return conn.execute(
        "SELECT 1 FROM pagos p JOIN clientes c ON c.id = p.cliente_id JOIN planes pl ON pl.id = c.plan_id "
        "WHERE p.cliente_id = %s AND p.monto >= pl.precio_mensual LIMIT 1",
        (cliente_id,),
    ).fetchone() is not None


def _aviso_registrado(conn: psycopg.Connection[Any], cliente_id: int, tipo: str, vence: date) -> bool:
    return conn.execute(
        "SELECT 1 FROM avisos WHERE cliente_id = %s AND tipo = %s AND vence_el = %s", (cliente_id, tipo, vence)
    ).fetchone() is not None


def _hoy(conn: psycopg.Connection[Any]) -> date:
    """El dia de hoy en la hora del negocio (la hora de la base de datos, la misma con que se cuentan los pagos)."""
    return conn.execute("SELECT (now() AT TIME ZONE %s)::date AS hoy", (ZONA_NEGOCIO,)).fetchone()["hoy"]


def _vence_el(conn: psycopg.Connection[Any], cliente_id: int) -> date | None:
    cli = conn.execute("SELECT prueba_hasta FROM clientes WHERE id = %s", (cliente_id,)).fetchone()
    dias = conn.execute(
        """
        SELECT (p.pagado_en AT TIME ZONE %s)::date AS dia, floor(p.monto / pl.precio_mensual)::int AS meses
          FROM pagos p
          JOIN clientes c ON c.id = p.cliente_id
          JOIN planes pl ON pl.id = c.plan_id
         WHERE p.cliente_id = %s AND p.monto >= pl.precio_mensual
        """,
        (ZONA_NEGOCIO, cliente_id),
    ).fetchall()
    return calcular_vencimiento(cli["prueba_hasta"], [(d["dia"], d["meses"]) for d in dias])


def _cargar_lote(conn: psycopg.Connection[Any], entrega_id: int, *, ya_generado: bool) -> Lote:
    filas = conn.execute(
        """
        SELECT p.id, p.cliente_id, cl.codigo, cl.nombre, cl.oraciones_por_lote AS por_envio, p.numero_lote,
               p.contenido_id, c.deck_alias, c.cliente_id IS NULL AS clase, p.desde_pos, p.hasta_pos, p.n_oraciones,
               p.estado, p.job_id
          FROM entregas e
          JOIN entregas p ON p.cliente_id = e.cliente_id AND p.numero_lote = e.numero_lote
                         AND (p.estado <> 'descartado' OR p.id = e.id)
          JOIN clientes cl ON cl.id = p.cliente_id
          JOIN contenidos c ON c.id = p.contenido_id
         WHERE e.id = %s
         ORDER BY p.id
        """,
        (entrega_id,),
    ).fetchall()
    e = filas[0]
    indice, faltan = 1, 0
    if not e["clase"]:
        indice = conn.execute(
            "SELECT count(DISTINCT x.numero_lote) AS n FROM entregas x JOIN contenidos c ON c.id = x.contenido_id "
            "WHERE x.cliente_id = %s AND c.cliente_id = x.cliente_id AND c.deck_alias = %s AND x.numero_lote <= %s "
            "AND x.estado <> 'descartado'", (e["cliente_id"], e["deck_alias"], e["numero_lote"])).fetchone()["n"]
        faltan = next((m.disponibles for m in _mazos(conn, e["cliente_id"]) if m.deck_alias == e["deck_alias"]), 0)
    return Lote(
        entrega_id=e["id"], cliente_id=e["cliente_id"], codigo=e["codigo"], nombre=e["nombre"],
        numero_lote=e["numero_lote"], deck_alias=e["deck_alias"],
        partes=[(f["contenido_id"], f["desde_pos"], f["hasta_pos"]) for f in filas],
        n_oraciones=sum(f["n_oraciones"] for f in filas), cierra_contenido=faltan == 0, estado=e["estado"],
        indice_en_contenido=indice, total_lotes_contenido=indice + faltan // e["por_envio"], faltan_despues=faltan,
        clase=e["clase"], ya_generado=ya_generado, job_id=e["job_id"],
    )


# ------------------------------------------------------------------ aviso del viernes: falta contenido (DF3-75)
TIPO_AVISO_CONTENIDO = "contenido"


@dataclass(frozen=True)
class AvisoContenido:
    codigo: str
    nombre: str
    semana: date  # el lunes del envio al que se refiere
    detalle: list[str]
    email: str | None  # None: no se le escribe (aun tiene enlaces por procesar); solo se avisa al operador
    asunto: str | None = None
    texto: str | None = None
    soporte: str | None = None


def _detalle_de_contenido(mazos: list[_Mazo], por_envio: int, nombres: dict[str, str]) -> list[str]:
    """Una linea por cada mazo que no llega a un envio completo; o una sola si no le queda nada."""
    if not mazos:
        return ["No te queda contenido por enviar."]
    return [f"{nombres.get(m.deck_alias, m.deck_alias)}: tienes {m.disponibles} de {por_envio} (faltan {por_envio - m.disponibles})"
            for m in mazos if 0 < m.disponibles < por_envio and not m.pedidos]


def avisos_de_contenido(conn: psycopg.Connection[Any], nombres: dict[str, str], hoy: date | None = None,
                        fallido: Callable[[str | None], bool] | None = None) -> list[AvisoContenido]:
    """Los avisos de contenido que falta, SIN cambiar nada. Tocan viernes y sabado, una vez por semana, a cada cliente activo
    y con el periodo vigente cuyo proximo envio NO se pueda armar todavia (DF3-78); lista sus mazos por debajo de un envio
    completo, o dice que no le queda nada. `nombres`: alias -> nombre del mazo."""
    dia = hoy or _hoy(conn)
    if dia.weekday() < VIERNES or dia.weekday() > VIERNES + 1:
        return []
    semana = lunes_de(dia) + timedelta(days=7)
    soporte = correo_soporte(conn)
    avisos = []
    for cid in clientes_activos(conn):
        if not esta_cubierto(_vence_el(conn, cid), dia) or _aviso_registrado(conn, cid, TIPO_AVISO_CONTENIDO, semana):
            continue
        cli = conn.execute("SELECT codigo, nombre, email, oraciones_por_lote FROM clientes WHERE id = %s", (cid,)).fetchone()
        if _partes_semanales(conn, cid, cli["oraciones_por_lote"], fallido):
            continue  # la semana que viene ya esta cubierta
        mazos = _mazos(conn, cid, fallido)
        detalle = _detalle_de_contenido(mazos, cli["oraciones_por_lote"], nombres)
        if not detalle:
            continue
        if any(m.pedidos for m in mazos):
            avisos.append(AvisoContenido(cli["codigo"], cli["nombre"], semana, detalle, None))
            continue
        cuerpo = _MARCADOR.sub(
            lambda m: cli["nombre"] if m.group(1) == "nombre" else "\n".join(f"• {d}" for d in detalle),
            _texto_fijo(conn, "aviso_contenido_cuerpo"))
        avisos.append(AvisoContenido(
            cli["codigo"], cli["nombre"], semana, detalle, cli["email"], mensaje(conn, "aviso_contenido_asunto", cli["nombre"]),
            con_pie_de_soporte(conn, cuerpo, soporte), soporte))
    return avisos


def marcar_aviso_contenido(conn: psycopg.Connection[Any], codigo: str, semana: date) -> None:
    """Registra que el aviso de contenido de esa semana ya se mando. Lanza ClienteNoExiste o AvisoYaEnviado."""
    cid = id_por_codigo(conn, codigo)
    _bloquear_cliente(conn, cid)
    if _aviso_registrado(conn, cid, TIPO_AVISO_CONTENIDO, semana):
        raise AvisoYaEnviado("Ese aviso ya se envio.")
    conn.execute("INSERT INTO avisos (cliente_id, tipo, vence_el) VALUES (%s, %s, %s)", (cid, TIPO_AVISO_CONTENIDO, semana))
