"""Crea la clave secreta CEDULA_HMAC_KEY en .env (DF3-29, P39 paso 0). No muestra su valor.

Uso (desde la carpeta del proyecto):
    uv run python scripts/generar_clave_cedula.py

- Si .env ya trae una CEDULA_HMAC_KEY con valor, NO la cambia: cambiarla dejaria de reconocer las cedulas ya guardadas.
- Si no la trae, agrega una clave aleatoria de 64 caracteres al final de .env y dice cuantos caracteres tiene.
- El valor no se imprime. Respaldarla (en tu gestor de contrasenas, fuera del repo) es un paso tuyo: abre .env y copia esa linea.
"""
from __future__ import annotations

import re
import secrets
import sys
from pathlib import Path

NOMBRE = "CEDULA_HMAC_KEY"
_LINEA = re.compile(rf"^\s*{NOMBRE}\s*=\s*(.*?)\s*$")


def generar(ruta_env: Path) -> str:
    """Devuelve 'creada' o 'ya_existe'. Crea .env si no existe. Nunca devuelve ni imprime el valor."""
    texto = ruta_env.read_text(encoding="utf-8") if ruta_env.exists() else ""
    for linea in texto.splitlines():
        m = _LINEA.match(linea)
        if m and m.group(1).strip("'\""):
            return "ya_existe"
    separador = "" if not texto or texto.endswith("\n") else "\n"
    with ruta_env.open("a", encoding="utf-8", newline="\n") as f:
        f.write(f"{separador}{NOMBRE}={secrets.token_hex(32)}\n")
    return "creada"


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    ruta = Path(__file__).resolve().parents[1] / ".env"
    if generar(ruta) == "ya_existe":
        print(f"{NOMBRE} ya existe en .env: no se cambia (cambiarla dejaria de reconocer las cedulas ya guardadas).")
        return 0
    print(f"{NOMBRE} creada en .env ({len(secrets.token_hex(32))} caracteres). No se muestra.")
    print("Falta tu paso: abre .env, copia esa linea a tu gestor de contrasenas y no la subas ni la pegues en un chat.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
