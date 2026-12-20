"""Ayuda de desarrollo: crea y borra clientes de PRUEBA en la base real. Solo datos inventados.

    uv run python -m scripts.db_prueba crear     # cliente `prueba_lote` con 25 oraciones y 7 dias de prueba
    uv run python -m scripts.db_prueba crear tu@correo.com   # igual, pero con tu correo para recibir el envio de prueba
    uv run python -m scripts.db_prueba crear2 [tu@correo.com]  # segundo cliente `prueba_lote2` (varios lotes a la vez); su correo debe ser DISTINTO al del primero (el correo es unico)
    uv run python -m scripts.db_prueba borrar    # borra los dos clientes de prueba y todo lo suyo (nunca toca a otros clientes)

La cedula y la clave del HMAC de aqui son inventadas: NO es la CEDULA_HMAC_KEY real (Fase 4).
"""
from __future__ import annotations

import sys
from datetime import timedelta

from service import db, repo, settings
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
N_ORACIONES = 25


def crear(email: str = EMAIL, codigo: str = CODIGO) -> int:
    nombre, cedula = CLIENTES[codigo]
    with db.connect() as conn:
        if conn.execute("SELECT 1 FROM clientes WHERE codigo = %s", (codigo,)).fetchone():
            print(f"Ya existe el cliente de prueba '{codigo}'. Corre primero: borrar")
            return 1
        hoy = conn.execute("SELECT (now() AT TIME ZONE %s)::date AS hoy", (ZONA_NEGOCIO,)).fetchone()["hoy"]
        cliente_id = repo.crear_cliente(
            conn, codigo=codigo, nombre=nombre, email=email, cedula=cedula, plan="unico",
            clave_hmac=CLAVE_DE_PRUEBA, oraciones_por_lote=10, prueba_hasta=hoy + timedelta(days=7),
        )
        contenido_id = repo.crear_contenido(
            conn, cliente_id=cliente_id, titulo="Contenido de prueba", origen="texto", deck_alias="aula"
        )
        pares = [(f"This is test sentence number {i}.", f"Esta es la oracion de prueba numero {i}.")
                 for i in range(1, N_ORACIONES + 1)]
        repo.cargar_oraciones(conn, contenido_id, pares)
        print(f"Creado el cliente '{codigo}' (id {cliente_id}) con {N_ORACIONES} oraciones, lotes de 10, "
              f"prueba hasta {hoy + timedelta(days=7)}.")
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
    ok = (len(argv) == 2 and comando in ("crear", "crear2", "borrar")) or (
        len(argv) == 3 and comando in ("crear", "crear2") and "@" in argv[2]
    )
    if not ok:
        print("Uso: uv run python -m scripts.db_prueba crear [correo]|crear2 [correo]|borrar")
        return 2
    settings.load_env()
    if comando == "borrar":
        return borrar()
    codigo, correo_por_defecto = (CODIGO, EMAIL) if comando == "crear" else (CODIGO2, EMAIL2)
    return crear(argv[2] if len(argv) == 3 else correo_por_defecto, codigo)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
