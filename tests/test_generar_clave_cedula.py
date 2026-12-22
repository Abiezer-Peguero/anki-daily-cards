"""scripts/generar_clave_cedula.py (P39, paso 0): crea la clave una sola vez y nunca la cambia ni la muestra."""
import importlib.util
from pathlib import Path

import pytest

RUTA = Path(__file__).resolve().parents[1] / "scripts" / "generar_clave_cedula.py"
_spec = importlib.util.spec_from_file_location("generar_clave_cedula", RUTA)
modulo = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(modulo)


def valor(ruta: Path) -> str | None:
    for linea in ruta.read_text(encoding="utf-8").splitlines():
        if linea.startswith("CEDULA_HMAC_KEY="):
            return linea.split("=", 1)[1]
    return None


def test_crea_la_clave_de_64_caracteres_hex_y_el_archivo_si_no_existe(tmp_path):
    env = tmp_path / ".env"
    assert modulo.generar(env) == "creada"
    clave = valor(env)
    assert clave is not None and len(clave) == 64 and int(clave, 16) >= 0


def test_agrega_al_final_sin_tocar_lo_que_ya_habia_aunque_no_termine_en_salto(tmp_path):
    env = tmp_path / ".env"
    env.write_text("A=1\nB=2", encoding="utf-8")
    assert modulo.generar(env) == "creada"
    lineas = env.read_text(encoding="utf-8").splitlines()
    assert lineas[:2] == ["A=1", "B=2"] and lineas[2].startswith("CEDULA_HMAC_KEY=") and len(lineas) == 3


def test_no_cambia_una_clave_que_ya_existe(tmp_path):
    env = tmp_path / ".env"
    env.write_text("X=1\nCEDULA_HMAC_KEY=" + "ab" * 32 + "\n", encoding="utf-8")
    antes = env.read_text(encoding="utf-8")
    assert modulo.generar(env) == "ya_existe"
    assert env.read_text(encoding="utf-8") == antes


@pytest.mark.parametrize("linea", ["CEDULA_HMAC_KEY=", "CEDULA_HMAC_KEY=''", '# CEDULA_HMAC_KEY=abc', "  CEDULA_HMAC_KEY =  "])
def test_una_linea_vacia_o_comentada_no_cuenta_como_clave(tmp_path, linea):
    env = tmp_path / ".env"
    env.write_text(linea + "\n", encoding="utf-8")
    assert modulo.generar(env) == "creada"
    valores = [ln.split("=", 1)[1].strip() for ln in env.read_text(encoding="utf-8").splitlines() if ln.startswith("CEDULA_HMAC_KEY=")]
    assert len(valores[-1]) == 64  # la linea nueva va al final; la vacia o comentada queda como estaba


def test_main_no_imprime_el_valor_de_la_clave(tmp_path, capsys, monkeypatch):
    env = tmp_path / ".env"
    monkeypatch.setattr(modulo, "Path", lambda *a, **k: tmp_path / "scripts" / "x.py")  # parents[1] == tmp_path
    assert modulo.main() == 0
    salida = capsys.readouterr().out
    clave = valor(env)
    assert clave is not None and clave not in salida and "creada" in salida
