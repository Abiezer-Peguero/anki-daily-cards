"""Respaldo de la base a mano (DF3-81). El automatico lo hace el servicio.

    uv run python scripts/respaldo.py ahora               hace una copia ya y la manda a Telegram
    uv run python scripts/respaldo.py probar              copia, la restaura en una base temporal y compara
    uv run python scripts/respaldo.py restaurar ARCHIVO   vuelve a una copia (apaga antes el servicio)

`restaurar` no borra nada: la base que habia queda renombrada a <base>_anterior_<fecha>.
"""
from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from service import db, respaldo, settings, telegram

BASE_PRUEBA = "anki_prueba_restauracion"


def comparar(a: dict, b: dict) -> list[str]:
    return sorted(t for t in set(a) | set(b) if a.get(t) != b.get(t))


def probar(cfg: respaldo.Config, herramientas: respaldo.Herramientas, archivo: Path) -> None:
    """Restaura `archivo` en una base temporal, la compara con la real y la borra. La real no se toca."""
    herramientas.borrar_base(BASE_PRUEBA)
    try:
        herramientas.crear_base(BASE_PRUEBA)
        herramientas.cargar(respaldo.descifrar(archivo.read_bytes(), cfg.clave), BASE_PRUEBA)
        with db.connect() as real, db.connect(BASE_PRUEBA) as copia:
            original, restaurada = respaldo.resumen(real), respaldo.resumen(copia)
    finally:
        herramientas.borrar_base(BASE_PRUEBA)
    print(f"{'tabla':<16}{'base real':>10}{'copia':>10}")
    for tabla in sorted(original):
        print(f"{tabla:<16}{original[tabla][0]:>10}{restaurada.get(tabla, (0, ''))[0]:>10}")
    distintas = comparar(original, restaurada)
    if distintas:
        raise respaldo.RespaldoError(
            f"La copia no coincide en: {', '.join(distintas)}. Si el servicio trabajó mientras probabas, repite.")
    print("OK: la copia se restaura y es idéntica a la base real. La base temporal ya se borró.")


def restaurar(cfg: respaldo.Config, herramientas: respaldo.Herramientas, archivo: Path, confirmar=input) -> None:
    datos = respaldo.descifrar(archivo.read_bytes(), cfg.clave)  # antes de tocar nada
    print(f"Vas a reemplazar la base '{cfg.base}' por la copia {archivo.name}.\n"
          f"La base actual NO se borra: queda renombrada. Apaga antes el servicio (Ctrl+C).")
    if confirmar("Escribe RESTAURAR para seguir: ").strip() != "RESTAURAR":
        print("Cancelado. No se cambió nada.")
        return
    marca = datetime.now().strftime("%Y%m%d_%H%M%S")
    nueva, anterior = f"{cfg.base}_nueva_{marca}", f"{cfg.base}_anterior_{marca}"
    herramientas.crear_base(nueva)
    try:
        herramientas.cargar(datos, nueva)
    except respaldo.RespaldoError:
        herramientas.borrar_base(nueva)
        raise
    herramientas.renombrar(cfg.base, anterior)
    herramientas.renombrar(nueva, cfg.base)
    print(f"Listo. La base anterior quedó como '{anterior}'.")


def main(argv: list[str]) -> int:
    orden = argv[0] if argv else ""
    if orden not in ("ahora", "probar", "restaurar") or (orden == "restaurar") != (len(argv) == 2):
        print(__doc__)
        return 2
    settings.load_env()
    try:
        cfg = respaldo.leer_config()
        herramientas = respaldo.Herramientas(cfg)
        if orden == "restaurar":
            restaurar(cfg, herramientas, Path(argv[1]))
            return 0
        vigilante = respaldo.Vigilante(cfg, ocupado=lambda: False, herramientas=herramientas)
        archivo = vigilante.copiar()
        print(f"Copia guardada y enviada a Telegram: {archivo}")
        if orden == "probar":
            probar(cfg, herramientas, archivo)
        return 0
    except (respaldo.RespaldoError, telegram.TelegramError, settings.ConfigError) as exc:
        print(f"ERROR: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
