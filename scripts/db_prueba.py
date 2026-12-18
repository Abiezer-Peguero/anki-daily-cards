"""Ayuda de desarrollo: crea y borra un cliente de PRUEBA en la base real. Solo datos inventados.

    uv run python -m scripts.db_prueba crear     # cliente `prueba_lote` con 25 oraciones y 7 dias de prueba
    uv run python -m scripts.db_prueba crear tu@correo.com   # igual, pero con tu correo para recibir el envio de prueba
    uv run python -m scripts.db_prueba borrar    # borra ese cliente y todo lo suyo (nunca toca a otros clientes)

La cedula y la clave del HMAC de aqui son inventadas: NO es la CEDULA_HMAC_KEY real (Fase 4).
"""
from __future__ import annotations

import sys
from datetime import timedelta

from service import db, repo, settings
from service.periodo import ZONA_NEGOCIO

CODIGO = "prueba_lote"
EMAIL = "prueba.lote@example.com"
CEDULA = "001-0000000-1"
CLAVE_DE_PRUEBA = b"clave-solo-de-prueba-0123456789-abc"
N_ORACIONES = 25


def crear(email: str = EMAIL) -> int:
    with db.connect() as conn:
        if conn.execute("SELECT 1 FROM clientes WHERE codigo = %s", (CODIGO,)).fetchone():
            print(f"Ya existe el cliente de prueba '{CODIGO}'. Corre primero: borrar")
            return 1
        hoy = conn.execute("SELECT (now() AT TIME ZONE %s)::date AS hoy", (ZONA_NEGOCIO,)).fetchone()["hoy"]
        cliente_id = repo.crear_cliente(
            conn, codigo=CODIGO, nombre="Cliente de prueba", email=email, cedula=CEDULA, plan="unico",
            clave_hmac=CLAVE_DE_PRUEBA, oraciones_por_lote=10, prueba_hasta=hoy + timedelta(days=7),
        )
        contenido_id = repo.crear_contenido(
            conn, cliente_id=cliente_id, titulo="Contenido de prueba", origen="texto", deck_alias="aula"
        )
        pares = [(f"This is test sentence number {i}.", f"Esta es la oracion de prueba numero {i}.")
                 for i in range(1, N_ORACIONES + 1)]
        repo.cargar_oraciones(conn, contenido_id, pares)
        print(f"Creado el cliente '{CODIGO}' (id {cliente_id}) con {N_ORACIONES} oraciones, lotes de 10, "
              f"prueba hasta {hoy + timedelta(days=7)}.")
    return 0


def borrar() -> int:
    with db.connect() as conn:
        fila = conn.execute("SELECT id FROM clientes WHERE codigo = %s", (CODIGO,)).fetchone()
        if fila is None:
            print(f"No hay cliente de prueba '{CODIGO}'. No se borro nada.")
            return 0
        cid = fila["id"]
        conn.execute("DELETE FROM entregas WHERE cliente_id = %s", (cid,))
        conn.execute("DELETE FROM oraciones WHERE contenido_id IN (SELECT id FROM contenidos WHERE cliente_id = %s)", (cid,))
        conn.execute("DELETE FROM contenidos WHERE cliente_id = %s", (cid,))
        conn.execute("DELETE FROM pagos WHERE cliente_id = %s", (cid,))
        conn.execute("DELETE FROM clientes WHERE id = %s", (cid,))
        print(f"Borrado el cliente '{CODIGO}' y todo lo suyo.")
    return 0


def main(argv: list[str]) -> int:
    ok = (len(argv) == 2 and argv[1] in ("crear", "borrar")) or (len(argv) == 3 and argv[1] == "crear" and "@" in argv[2])
    if not ok:
        print("Uso: uv run python -m scripts.db_prueba crear [correo]|borrar")
        return 2
    settings.load_env()
    return crear(argv[2]) if len(argv) == 3 else (crear() if argv[1] == "crear" else borrar())


if __name__ == "__main__":
    sys.exit(main(sys.argv))
