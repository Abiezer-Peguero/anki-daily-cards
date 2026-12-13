"""Pruebas del interruptor del antivirus (service/antivirus.py)."""
from pathlib import Path

import pytest

from service import antivirus
from service.antivirus import AntivirusError


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    monkeypatch.delenv("ANTIVIRUS_PROVIDER", raising=False)


def test_default_is_off_and_nothing_is_scanned():
    called = []
    assert antivirus.scan_file(Path("x.mp3"), {"virustotal": called.append, "clamav": called.append}) == "off"
    assert called == [] and antivirus.ensure_ready() == "off"


@pytest.mark.parametrize("raw", ["", "  ", "OFF", " Off "])
def test_off_in_any_spelling(monkeypatch, raw):
    monkeypatch.setenv("ANTIVIRUS_PROVIDER", raw)
    assert antivirus.provider_name() == "off"


@pytest.mark.parametrize("raw", ["virus", "on", "virustotal,clamav", "true"])
def test_unknown_value_is_an_error_not_a_silent_skip(monkeypatch, raw):
    monkeypatch.setenv("ANTIVIRUS_PROVIDER", raw)
    with pytest.raises(AntivirusError, match="debe ser uno de"):
        antivirus.provider_name()
    with pytest.raises(AntivirusError):
        antivirus.scan_file(Path("x.mp3"))
    with pytest.raises(AntivirusError):
        antivirus.ensure_ready()


@pytest.mark.parametrize("name, stage", [("virustotal", "25c"), ("clamav", "25d")])
def test_a_configured_provider_that_is_not_implemented_fails_closed(monkeypatch, name, stage):
    monkeypatch.setenv("ANTIVIRUS_PROVIDER", name)
    with pytest.raises(AntivirusError, match=f"etapa {stage}"):
        antivirus.ensure_ready()
    with pytest.raises(AntivirusError, match=f"etapa {stage}"):
        antivirus.scan_file(Path("x.mp3"))


def test_an_implemented_provider_is_called_with_the_file_and_can_reject_it(monkeypatch):
    monkeypatch.setenv("ANTIVIRUS_PROVIDER", "clamav")
    seen = []

    def infected(path):
        seen.append(path)
        raise AntivirusError("infectado")

    assert antivirus.ensure_ready({"clamav": infected}) == "clamav"
    with pytest.raises(AntivirusError, match="infectado"):
        antivirus.scan_file(Path("a.mp3"), {"clamav": infected})
    assert seen == [Path("a.mp3")]
    assert antivirus.scan_file(Path("b.mp3"), {"clamav": lambda p: None}) == "clamav"
