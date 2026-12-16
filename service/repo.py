"""Acceso a la base de datos del negocio (Fase 3: DF3-3, DF3-8 a DF3-11, DF3-13, DF3-19, DF3-20, DF3-27 a DF3-31).

Cada funcion recibe una conexion abierta (service.db.connect, filas como diccionarios) y NO hace commit: quien
llama decide cuando confirmar. Los errores esperados son excepciones propias; ninguna lleva datos sensibles.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any

import psycopg
from psycopg import errors

from service.cedula import CedulaInvalida, hmac_cedula
from service.lotes import siguiente_rango, simular

COLA = ("en_cola", "procesando", "listo")  # estados de un contenido propio que todavia no termina de entregarse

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

    def __init__(self, campo: str, mensaje: str) -> None:
        super().__init__(mensaje)
        self.campo = campo


class ClienteNoExiste(LookupError):
    """No hay un cliente con ese id o codigo."""


class ContenidoEnCola(Exception):
    """El cliente ya tiene un contenido en cola: debe recibirlo todo antes de pedir otro (DF3-19, mensaje contenido_en_cola)."""


class LoteNoExiste(LookupError):
    """El cliente no tiene ese numero de lote (o fue descartado)."""


class LoteYaEnviado(Exception):
    """Ese lote ya se envio: no se vuelve a enviar (DF3-8)."""


@dataclass(frozen=True)
class Lote:
    """Un lote de oraciones de UN contenido para UN cliente, con lo que el bot necesita para el pie del mensaje."""

    entrega_id: int
    cliente_id: int
    codigo: str
    nombre: str
    numero_lote: int  # el numero de `enviar <codigo> <lote>`; sigue contando entre contenidos del mismo cliente
    contenido_id: int
    deck_alias: str
    desde_pos: int
    hasta_pos: int
    n_oraciones: int
    cierra_contenido: bool  # ultimo lote de ese contenido para ese cliente (DF3-11: aviso de ultimo lote)
    estado: str  # generado | enviado
    indice_en_contenido: int  # el 'i' de 'lote i de k'
    total_lotes_contenido: int  # el 'k' de 'lote i de k'
    faltan_despues: int  # oraciones de ese contenido que quedan por entregar despues de este lote
    ya_generado: bool = False  # True si ya existia sin enviar y se devuelve el mismo (DF3-27)


# ------------------------------------------------------------------ clientes
def crear_cliente(
    conn: psycopg.Connection[Any], *, codigo: str, nombre: str, email: str, cedula: str, plan: str,
    clave_hmac: bytes, oraciones_por_lote: int = 10, prueba_hasta: date | None = None,
) -> int:
    """Registra un cliente y devuelve su id. El codigo y el email se guardan en minusculas.

    La cedula se convierte en su HMAC (DF3-29) y no se guarda. Si algo falla lanza RegistroError con el campo.
    """
    codigo = codigo.strip().lower()
    email = email.strip().lower()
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
        raise RegistroError(campo, f"Ya existe un cliente con ese dato ({campo}).") from None
    except errors.CheckViolation as exc:
        campo = _CHECK_CAMPO.get(exc.diag.constraint_name or "", "desconocido")
        raise RegistroError(campo, f"Valor no valido ({campo}).") from None
    return row["id"]


def clientes_activos(conn: psycopg.Connection[Any]) -> list[int]:
    """Ids de los clientes a quienes se les genera lote hoy (DF3-28): los de estado 'activo'."""
    return [r["id"] for r in conn.execute("SELECT id FROM clientes WHERE estado = 'activo' ORDER BY id")]


# ------------------------------------------------------------------ contenidos y oraciones
def crear_contenido(
    conn: psycopg.Connection[Any], *, cliente_id: int | None, titulo: str, origen: str, deck_alias: str,
    enlace: str | None = None,
) -> int:
    """Registra un contenido en cola. `cliente_id=None` es contenido de clase (de todos).

    Si el cliente ya tiene un contenido propio sin terminar de entregar lanza ContenidoEnCola y no guarda nada (DF3-19).
    """
    if cliente_id is not None:
        _bloquear_cliente(conn, cliente_id)
        en_cola = conn.execute(
            "SELECT 1 FROM contenidos WHERE cliente_id = %s AND estado = ANY(%s) LIMIT 1", (cliente_id, list(COLA))
        ).fetchone()
        if en_cola is not None:
            raise ContenidoEnCola("El cliente ya tiene un contenido en cola.")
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


# ------------------------------------------------------------------ lotes
def siguiente_lote(conn: psycopg.Connection[Any], cliente_id: int) -> Lote | None:
    """Genera el siguiente lote del cliente (estado 'generado') o devuelve None si no toca ninguno.

    - Cliente que no esta 'activo': None (DF3-28).
    - Si ya tiene un lote generado y sin enviar, devuelve ese mismo, no uno nuevo (DF3-27).
    - Contenido activo (DF3-31): el primero, por orden de llegada, que aun tiene oraciones sin entregar; vale su
      contenido propio 'listo' y el contenido de clase 'listo' recibido desde que el cliente se registro (DF3-20).
    """
    cli = conn.execute(
        "SELECT id, estado, oraciones_por_lote, registrado_en FROM clientes WHERE id = %s FOR UPDATE", (cliente_id,)
    ).fetchone()
    if cli is None:
        raise ClienteNoExiste("No existe ese cliente.")
    if cli["estado"] != "activo":
        return None
    pendiente = conn.execute(
        "SELECT id FROM entregas WHERE cliente_id = %s AND estado = 'generado' ORDER BY numero_lote LIMIT 1",
        (cliente_id,),
    ).fetchone()
    if pendiente is not None:
        return _cargar_lote(conn, pendiente["id"], ya_generado=True)

    candidatos = conn.execute(
        """
        SELECT c.id,
               (SELECT max(o.posicion) FROM oraciones o WHERE o.contenido_id = c.id) AS total,
               coalesce((SELECT max(e.hasta_pos) FROM entregas e
                          WHERE e.cliente_id = %(cli)s AND e.contenido_id = c.id AND e.estado <> 'descartado'), 0)
                   AS entregadas
          FROM contenidos c
         WHERE c.estado = 'listo'
           AND (c.cliente_id = %(cli)s OR (c.cliente_id IS NULL AND c.recibido_en >= %(reg)s))
         ORDER BY c.recibido_en, c.id
        """,
        {"cli": cliente_id, "reg": cli["registrado_en"]},
    ).fetchall()
    activo = next((c for c in candidatos if c["total"] and c["entregadas"] < c["total"]), None)
    if activo is None:
        return None

    desde, hasta = siguiente_rango(activo["total"], activo["entregadas"], cli["oraciones_por_lote"])
    numero = conn.execute(
        "SELECT coalesce(max(numero_lote), 0) + 1 AS n FROM entregas WHERE cliente_id = %s AND estado <> 'descartado'",
        (cliente_id,),
    ).fetchone()["n"]
    nuevo = conn.execute(
        "INSERT INTO entregas (cliente_id, numero_lote, contenido_id, desde_pos, hasta_pos, cierra_contenido) "
        "VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
        (cliente_id, numero, activo["id"], desde, hasta, hasta == activo["total"]),
    ).fetchone()
    return _cargar_lote(conn, nuevo["id"], ya_generado=False)


def marcar_enviado(conn: psycopg.Connection[Any], codigo: str, numero_lote: int) -> Lote:
    """Lo que hace `enviar <codigo> <lote>` una vez mandado el .apkg: deja el lote 'enviado' (DF3-8).

    Si el lote cierra un contenido propio del cliente, el contenido queda 'completado'.
    Lanza ClienteNoExiste, LoteNoExiste o LoteYaEnviado sin cambiar nada.
    """
    cli = conn.execute(
        "SELECT id FROM clientes WHERE codigo = %s FOR UPDATE", (codigo.strip().lower(),)
    ).fetchone()
    if cli is None:
        raise ClienteNoExiste("No existe ese cliente.")
    entrega = conn.execute(
        "SELECT id, estado FROM entregas WHERE cliente_id = %s AND numero_lote = %s AND estado <> 'descartado'",
        (cli["id"], numero_lote),
    ).fetchone()
    if entrega is None:
        raise LoteNoExiste("Ese cliente no tiene ese lote.")
    if entrega["estado"] == "enviado":
        raise LoteYaEnviado("Ese lote ya se envio.")
    conn.execute("UPDATE entregas SET estado = 'enviado', enviado_en = now() WHERE id = %s", (entrega["id"],))
    lote = _cargar_lote(conn, entrega["id"], ya_generado=False)
    if lote.cierra_contenido:
        conn.execute(
            "UPDATE contenidos SET estado = 'completado' WHERE id = %s AND cliente_id IS NOT NULL", (lote.contenido_id,)
        )
    return lote


def armar_txt(conn: psycopg.Connection[Any], entrega_id: int) -> str:
    """El .txt del lote en el formato de siempre: '@deck: <alias>' y una linea 'ingles | espanol' por oracion."""
    e = conn.execute(
        "SELECT e.contenido_id, e.desde_pos, e.hasta_pos, c.deck_alias "
        "FROM entregas e JOIN contenidos c ON c.id = e.contenido_id WHERE e.id = %s",
        (entrega_id,),
    ).fetchone()
    if e is None:
        raise LoteNoExiste("No existe esa entrega.")
    filas = conn.execute(
        "SELECT ingles, espanol FROM oraciones WHERE contenido_id = %s AND posicion BETWEEN %s AND %s "
        "ORDER BY posicion",
        (e["contenido_id"], e["desde_pos"], e["hasta_pos"]),
    ).fetchall()
    if len(filas) != e["hasta_pos"] - e["desde_pos"] + 1:
        raise RuntimeError("El lote no tiene todas sus oraciones en la base.")
    return f"@deck: {e['deck_alias']}\n" + "".join(f"{f['ingles']} | {f['espanol']}\n" for f in filas)


def mensaje(conn: psycopg.Connection[Any], clave: str, nombre: str) -> str:
    """Un texto fijo de la tabla `mensajes` (ultimo_lote, contenido_en_cola) con {nombre} reemplazado."""
    row = conn.execute("SELECT texto FROM mensajes WHERE clave = %s", (clave,)).fetchone()
    if row is None:
        raise LookupError(f"No existe el mensaje '{clave}'.")
    return row["texto"].replace("{nombre}", nombre)


# ------------------------------------------------------------------ internos
def _bloquear_cliente(conn: psycopg.Connection[Any], cliente_id: int) -> None:
    """Bloquea la fila del cliente hasta el final de la transaccion: dos peticiones del mismo cliente no se cruzan."""
    if conn.execute("SELECT 1 FROM clientes WHERE id = %s FOR UPDATE", (cliente_id,)).fetchone() is None:
        raise ClienteNoExiste("No existe ese cliente.")


def _cargar_lote(conn: psycopg.Connection[Any], entrega_id: int, *, ya_generado: bool) -> Lote:
    e = conn.execute(
        """
        SELECT e.id, e.cliente_id, cl.codigo, cl.nombre, cl.oraciones_por_lote AS por_lote, e.numero_lote,
               e.contenido_id, c.deck_alias, e.desde_pos, e.hasta_pos, e.n_oraciones, e.cierra_contenido, e.estado,
               (SELECT max(o.posicion) FROM oraciones o WHERE o.contenido_id = e.contenido_id) AS total
          FROM entregas e
          JOIN clientes cl ON cl.id = e.cliente_id
          JOIN contenidos c ON c.id = e.contenido_id
         WHERE e.id = %s
        """,
        (entrega_id,),
    ).fetchone()
    p = conn.execute(
        "SELECT count(*) FILTER (WHERE numero_lote <= %(n)s) AS indice, count(*) AS cuantos, max(hasta_pos) AS hasta "
        "FROM entregas WHERE cliente_id = %(cli)s AND contenido_id = %(con)s AND estado <> 'descartado'",
        {"n": e["numero_lote"], "cli": e["cliente_id"], "con": e["contenido_id"]},
    ).fetchone()
    faltan = len(simular(e["total"], p["hasta"], e["por_lote"]))
    return Lote(
        entrega_id=e["id"], cliente_id=e["cliente_id"], codigo=e["codigo"], nombre=e["nombre"],
        numero_lote=e["numero_lote"], contenido_id=e["contenido_id"], deck_alias=e["deck_alias"],
        desde_pos=e["desde_pos"], hasta_pos=e["hasta_pos"], n_oraciones=e["n_oraciones"],
        cierra_contenido=e["cierra_contenido"], estado=e["estado"], indice_en_contenido=p["indice"],
        total_lotes_contenido=p["cuantos"] + faltan, faltan_despues=e["total"] - e["hasta_pos"],
        ya_generado=ya_generado,
    )
