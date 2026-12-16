"""Pruebas del HMAC de la cedula (DF3-21, DF3-29). Sin base de datos, sin red ni disco."""
import hashlib
import hmac

import pytest

from service import cedula
from service.settings import ConfigError

KEY = b"k" * 32


@pytest.mark.parametrize("texto", ["00112345678", "001-1234567-8", " 001 1234567 8 ", "001.1234567.8"])
def test_normaliza_a_once_digitos(texto):
    assert cedula.normalizar_cedula(texto) == "00112345678"


@pytest.mark.parametrize("texto", [
    "", "   ", "0011234567", "001123456789", "00112345678a", "abc", "001/1234567/8",
    "٠٠١١٢٣٤٥٦٧٨",  # digitos arabes: no son 0-9
])
def test_rechaza_lo_que_no_es_una_cedula(texto):
    with pytest.raises(cedula.CedulaInvalida):
        cedula.normalizar_cedula(texto)


def test_el_error_no_repite_lo_que_se_escribio():
    with pytest.raises(cedula.CedulaInvalida) as exc:
        cedula.normalizar_cedula("1234567890")
    assert "1234567890" not in str(exc.value)


def test_hmac_es_hex_de_64_y_coincide_con_hmac_sha256():
    esperado = hmac.new(KEY, b"00112345678", hashlib.sha256).hexdigest()
    assert cedula.hmac_cedula("001-1234567-8", KEY) == esperado
    assert len(esperado) == 64 and esperado == esperado.lower()


def test_misma_cedula_en_distinto_formato_da_el_mismo_codigo():
    assert cedula.hmac_cedula("001-1234567-8", KEY) == cedula.hmac_cedula("00112345678", KEY)


def test_distinta_cedula_o_distinta_clave_da_otro_codigo():
    base = cedula.hmac_cedula("00112345678", KEY)
    assert cedula.hmac_cedula("00112345679", KEY) != base
    assert cedula.hmac_cedula("00112345678", b"z" * 32) != base


def test_clave_desde_el_entorno(monkeypatch):
    monkeypatch.setenv("CEDULA_HMAC_KEY", "x" * 40)
    assert cedula.clave_hmac() == b"x" * 40


@pytest.mark.parametrize("valor", [None, "", "   ", "corta"])
def test_clave_faltante_o_corta_falla_sin_mostrar_su_valor(monkeypatch, valor):
    if valor is None:
        monkeypatch.delenv("CEDULA_HMAC_KEY", raising=False)
    else:
        monkeypatch.setenv("CEDULA_HMAC_KEY", valor)
    with pytest.raises(ConfigError) as exc:
        cedula.clave_hmac()
    assert "CEDULA_HMAC_KEY" in str(exc.value)
    if valor and valor.strip():
        assert valor not in str(exc.value)
