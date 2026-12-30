"""Ayuda de desarrollo: crea y borra clientes de PRUEBA en la base real. Solo datos inventados.

    uv run python -m scripts.db_prueba crear     # cliente `prueba_lote` con 25 oraciones y 7 dias de prueba
    uv run python -m scripts.db_prueba crear tu@correo.com   # igual, pero con tu correo para recibir el envio de prueba
    uv run python -m scripts.db_prueba crear2 [tu@correo.com]  # segundo cliente `prueba_lote2` (varios lotes a la vez); su correo debe ser DISTINTO al del primero (el correo es unico)
    uv run python -m scripts.db_prueba crear tu@correo.com dias=2   # prueba que termina en 2 dias: cae en la ventana del aviso de vencimiento (3 dias)
    uv run python -m scripts.db_prueba crear tu@correo.com vacio   # sin oraciones en cola: para probar peticiones por enlace
    uv run python -m scripts.db_prueba borrar    # borra los dos clientes de prueba y todo lo suyo (nunca toca a otros clientes)
    uv run python -m scripts.db_prueba borrar2   # borra solo `prueba_lote2` y deja `prueba_lote` como esta

Las cedulas de aqui son inventadas (001-0000000-1 y 001-0000000-2). Se guardan con la CEDULA_HMAC_KEY de tu .env si existe, para que
`pago <cedula> <monto>` encuentre al cliente de prueba; si no existe, con una clave de prueba.
"""
from __future__ import annotations

import sys
from datetime import timedelta

from service import db, repo, settings
from service.cedula import clave_hmac
from service.periodo import ZONA_NEGOCIO

CODIGO = "prueba_lote"
CODIGO2 = "prueba_lote2"
EMAIL = "prueba.lote@example.com"
EMAIL2 = "prueba.lote2@example.com"
# codigo -> (nombre, cedula inventada): la cedula debe ser distinta en cada cliente (el HMAC es unico)
CLIENTES = {
    CODIGO: ("Cliente de prueba", "001-0000000-1"),
    CODIGO2: ("Cliente de prueba 2", "001-0000000-2"),
}
CLAVE_DE_PRUEBA = b"clave-solo-de-prueba-0123456789-abc"


def _clave() -> bytes:
    """La clave real de .env (asi `pago <cedula>` encuentra al cliente de prueba); sin ella, la de prueba."""
    settings.load_env()
    try:
        return clave_hmac()
    except settings.ConfigError:
        return CLAVE_DE_PRUEBA

N_ORACIONES = 25


def crear(email: str = EMAIL, codigo: str = CODIGO, dias: int = 7, vacio: bool = False) -> int:
    nombre, cedula = CLIENTES[codigo]
    with db.connect() as conn:
        if conn.execute("SELECT 1 FROM clientes WHERE codigo = %s", (codigo,)).fetchone():
            print(f"Ya existe el cliente de prueba '{codigo}'. Corre primero: borrar")
            return 1
        hoy = conn.execute("SELECT (now() AT TIME ZONE %s)::date AS hoy", (ZONA_NEGOCIO,)).fetchone()["hoy"]
        cliente_id = repo.crear_cliente(
            conn, codigo=codigo, nombre=nombre, email=email, cedula=cedula, plan="unico",
            clave_hmac=_clave(), oraciones_por_lote=10, prueba_hasta=hoy + timedelta(days=dias),
        )
        if vacio:
            print(f"Creado el cliente '{codigo}' (id {cliente_id}) sin oraciones en cola, envíos semanales de 10, "
                  f"prueba hasta {hoy + timedelta(days=dias)}.")
            return 0
        contenido_id = repo.crear_contenido(
            conn, cliente_id=cliente_id, titulo="Contenido de prueba", origen="texto", deck_alias="aula"
        )
        pares = [(f"This is test sentence number {i}.", f"Esta es la oracion de prueba numero {i}.")
                 for i in range(1, N_ORACIONES + 1)]
        repo.cargar_oraciones(conn, contenido_id, pares)
        print(f"Creado el cliente '{codigo}' (id {cliente_id}) con {N_ORACIONES} oraciones, envíos semanales de 10, "
              f"prueba hasta {hoy + timedelta(days=dias)}.")
    return 0


def _borrar_uno(codigo: str) -> None:
    with db.connect() as conn:
        fila = conn.execute("SELECT id FROM clientes WHERE codigo = %s", (codigo,)).fetchone()
        if fila is None:
            print(f"No hay cliente de prueba '{codigo}'. No se borro nada.")
            return
        cid = fila["id"]
        conn.execute("DELETE FROM entregas WHERE cliente_id = %s", (cid,))
        conn.execute("DELETE FROM oraciones WHERE contenido_id IN (SELECT id FROM contenidos WHERE cliente_id = %s)", (cid,))
        conn.execute("DELETE FROM contenidos WHERE cliente_id = %s", (cid,))
        conn.execute("DELETE FROM pagos WHERE cliente_id = %s", (cid,))
        conn.execute("DELETE FROM avisos WHERE cliente_id = %s", (cid,))
        conn.execute("DELETE FROM clientes WHERE id = %s", (cid,))
        print(f"Borrado el cliente '{codigo}' y todo lo suyo.")


def borrar() -> int:
    for codigo in CLIENTES:  # solo estos dos codigos de prueba: nunca toca a otros clientes
        _borrar_uno(codigo)
    return 0


def main(argv: list[str]) -> int:
    comando = argv[1] if len(argv) >= 2 else ""
    extras = argv[2:]
    correo = next((a for a in extras if "@" in a), None)
    dias_txt = next((a[5:] for a in extras if a.startswith("dias=")), None)
    resto = [a for a in extras if a != correo and a != "vacio" and not a.startswith("dias=")]
    ok = (
        (comando in ("borrar", "borrar2") and not extras)
        or (comando in ("crear", "crear2") and not resto and len([a for a in extras if "@" in a]) <= 1
            and len([a for a in extras if a.startswith("dias=")]) <= 1
            and (dias_txt is None or (dias_txt.isdigit() and 0 <= int(dias_txt) <= 60)))
    )
    if not ok:
        print("Uso: uv run python -m scripts.db_prueba crear [correo] [dias=N] [vacio]|crear2 [correo] [dias=N] [vacio]|borrar|borrar2   (N entre 0 y 60; por defecto 7)")
        return 2
    settings.load_env()
    if comando == "borrar":
        return borrar()
    if comando == "borrar2":
        _borrar_uno(CODIGO2)
        return 0
    codigo, correo_por_defecto = (CODIGO, EMAIL) if comando == "crear" else (CODIGO2, EMAIL2)
    return crear(correo or correo_por_defecto, codigo, int(dias_txt) if dias_txt is not None else 7, "vacio" in extras)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
