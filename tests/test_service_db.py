"""Pruebas de como el servicio arma la conexion a Postgres (DF3-24). No se conecta: solo mira la configuracion."""
import pytest

from service import db
from service.settings import ConfigError

VARS = ("POSTGRES_PASSWORD", "POSTGRES_USER", "POSTGRES_DB", "POSTGRES_HOST_PORT")


@pytest.fixture(autouse=True)
def entorno_limpio(monkeypatch):
    for nombre in VARS:
        monkeypatch.delenv(nombre, raising=False)


def test_valores_por_defecto_son_los_del_compose(monkeypatch):
    monkeypatch.setenv("POSTGRES_PASSWORD", "clave-falsa")
    kw = db.connection_kwargs()
    assert (kw["host"], kw["port"], kw["user"], kw["dbname"]) == ("127.0.0.1", 5433, "anki_admin", "anki_negocio")
    assert kw["password"] == "clave-falsa"


def test_las_variables_cambian_la_conexion(monkeypatch):
    monkeypatch.setenv("POSTGRES_PASSWORD", "clave-falsa")
    monkeypatch.setenv("POSTGRES_USER", "otro")
    monkeypatch.setenv("POSTGRES_DB", "otra_base")
    monkeypatch.setenv("POSTGRES_HOST_PORT", "6000")
    kw = db.connection_kwargs()
    assert (kw["port"], kw["user"], kw["dbname"]) == (6000, "otro", "otra_base")
    assert db.real_db_name() == "otra_base"


def test_dbname_explicito_reemplaza_a_la_base_real(monkeypatch):
    monkeypatch.setenv("POSTGRES_PASSWORD", "clave-falsa")
    assert db.connection_kwargs("anki_test")["dbname"] == "anki_test"


@pytest.mark.parametrize("valor", [None, "", "   "])
def test_sin_contrasena_falla(monkeypatch, valor):
    if valor is not None:
        monkeypatch.setenv("POSTGRES_PASSWORD", valor)
    with pytest.raises(ConfigError, match="POSTGRES_PASSWORD"):
        db.connection_kwargs()


def test_puerto_que_no_es_numero_falla_sin_mostrar_la_contrasena(monkeypatch):
    monkeypatch.setenv("POSTGRES_PASSWORD", "clave-secreta-falsa")
    monkeypatch.setenv("POSTGRES_HOST_PORT", "abc")
    with pytest.raises(ConfigError) as exc:
        db.connection_kwargs()
    assert "clave-secreta-falsa" not in str(exc.value)
