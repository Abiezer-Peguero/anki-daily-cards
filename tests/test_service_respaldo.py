"""Respaldo cifrado de la base (DF3-81): cifrado, cuando copiar, envio a Telegram y restauracion.

No usa Docker ni Telegram: la base, pg_dump, el envio y el reloj son falsos.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

import httpx
import psycopg
import pytest

from service import respaldo, settings, telegram

CLAVE = "una-clave-de-prueba-larga"
AHORA = datetime(2026, 12, 30, 23, 15, 0)


def _cfg(carpeta: Path) -> respaldo.Config:
    return respaldo.Config(clave=CLAVE, carpeta=carpeta, contenedor="anki_postgres", usuario="u", base="b")


class Escena:
    """Base, herramientas, Telegram y reloj falsos alrededor de un Vigilante real."""

    def __init__(self, carpeta: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.t = 0.0
        self.datos = "v1"
        self.ocupado = False
        self.enviados: list[str] = []
        self.avisos: list[str] = []
        self.volcados = 0
        self.falla_volcado = False
        self.falla_envio = False
        self.base_caida = False
        monkeypatch.setattr(respaldo, "huella", lambda conn: self.datos)

        @contextmanager
        def conectar():
            if self.base_caida:
                raise psycopg.errors.ConnectionTimeout("connection timeout expired")
            yield None

        self.v = respaldo.Vigilante(
            _cfg(carpeta), ocupado=lambda: self.ocupado, conectar=conectar, herramientas=self,
            enviar=self._enviar, avisar_operador=self.avisos.append, reloj=lambda: self.t, ahora=lambda: AHORA)

    def volcar(self) -> bytes:
        if self.falla_volcado:
            raise respaldo.RespaldoError("Docker apagado")
        self.volcados += 1
        return b"PGDMP" + self.datos.encode()

    def _enviar(self, archivo: Path) -> None:
        if self.falla_envio:
            raise telegram.TelegramError("sin internet")
        self.enviados.append(archivo.name)

    def pasan(self, segundos: float) -> None:
        """Avanza el reloj revisando cada minuto, como el hilo real."""
        fin = self.t + segundos
        while self.t < fin:
            self.t += respaldo.CADA_S
            self.v.revisar()


@pytest.fixture
def escena(tmp_path, monkeypatch) -> Escena:
    return Escena(tmp_path / "copias", monkeypatch)


def test_cifrar_y_descifrar():
    copia = respaldo.cifrar(b"PGDMP datos de clientes", CLAVE)
    assert copia.startswith(respaldo.MAGIA)
    assert b"clientes" not in copia
    assert respaldo.descifrar(copia, CLAVE) == b"PGDMP datos de clientes"
    assert respaldo.cifrar(b"x", CLAVE) != respaldo.cifrar(b"x", CLAVE)


@pytest.mark.parametrize("copia, clave", [
    (respaldo.cifrar(b"x", CLAVE), "otra-clave-distinta-1"),
    (respaldo.cifrar(b"x", CLAVE)[:-1] + b"?", CLAVE),
    (b"cualquier cosa", CLAVE),
])
def test_descifrar_rechaza(copia, clave):
    with pytest.raises(respaldo.RespaldoError):
        respaldo.descifrar(copia, clave)


def test_configuracion(monkeypatch, tmp_path):
    monkeypatch.delenv("BACKUP_PASSPHRASE", raising=False)
    with pytest.raises(settings.ConfigError):
        respaldo.leer_config()
    monkeypatch.setenv("BACKUP_PASSPHRASE", "corta")
    with pytest.raises(settings.ConfigError) as error:
        respaldo.leer_config()
    assert "corta" not in str(error.value)
    monkeypatch.setenv("BACKUP_PASSPHRASE", CLAVE)
    monkeypatch.delenv("BACKUP_DIR", raising=False)
    cfg = respaldo.leer_config()
    assert cfg.carpeta.name == "respaldos-negocio-DB"
    monkeypatch.setenv("BACKUP_DIR", str(tmp_path))
    assert respaldo.leer_config().carpeta == tmp_path


def test_nunca_pisa_una_copia(tmp_path):
    cfg = _cfg(tmp_path)
    primera = respaldo.guardar_copia(cfg, b"uno", AHORA)
    segunda = respaldo.guardar_copia(cfg, b"dos", AHORA)
    assert primera.name == "respaldo-negocio-DB_2026-12-30_231500.dump.cifrado"
    assert segunda != primera
    assert respaldo.descifrar(primera.read_bytes(), CLAVE) == b"uno"
    assert not list(tmp_path.glob("*.tmp"))


def test_copia_cuando_termina_de_procesar(escena):
    escena.pasan(respaldo.CALMA_S)  # todavia no cumplio la calma desde que vio el cambio
    assert escena.enviados == []
    escena.pasan(respaldo.CADA_S)
    assert len(escena.enviados) == 1
    escena.pasan(3600)  # sin cambios no hay mas copias
    assert len(escena.enviados) == 1
    escena.datos = "v2"
    escena.pasan(respaldo.CALMA_S + 2 * respaldo.CADA_S)
    assert len(escena.enviados) == 2  # la siguiente no espera los 15 minutos de reintento
    assert len(list(escena.v.cfg.carpeta.glob("*" + respaldo.EXTENSION))) == 2  # no se borra ninguna


def test_espera_a_que_no_haya_trabajos_ni_cambios(escena):
    escena.ocupado = True
    escena.pasan(3600)
    assert escena.volcados == 0
    escena.ocupado = False
    for n in range(10):  # sigue habiendo movimiento cada 2 minutos
        escena.datos = f"cambio{n}"
        escena.pasan(120)
    assert escena.volcados == 0
    escena.pasan(respaldo.CALMA_S + respaldo.CADA_S)
    assert escena.volcados == 1


def test_si_nunca_hay_calma_copia_igual(escena):
    escena.ocupado = True
    escena.pasan(respaldo.MAXIMO_S + 2 * respaldo.CADA_S)
    assert escena.volcados == 1


def test_al_reiniciar_solo_copia_si_hubo_cambios(escena, tmp_path, monkeypatch):
    escena.pasan(respaldo.CALMA_S + 2 * respaldo.CADA_S)
    otra = Escena(escena.v.cfg.carpeta, monkeypatch)
    otra.pasan(3600)
    assert otra.volcados == 0
    otra.datos = "v2"
    otra.pasan(respaldo.CALMA_S + 2 * respaldo.CADA_S)
    assert otra.volcados == 1


def test_envio_fallido_se_reintenta_sin_repetir_la_copia(escena):
    escena.falla_envio = True
    escena.pasan(3600)
    assert escena.volcados == 1
    assert len(escena.avisos) == 1
    escena.falla_envio = False
    escena.pasan(respaldo.REENVIO_S + respaldo.CADA_S)
    assert escena.volcados == 1
    assert len(escena.enviados) == 1
    assert respaldo.leer_estado(escena.v.cfg.carpeta)["enviada"] is True


def test_volcado_fallido_avisa_una_sola_vez(escena):
    escena.pasan(respaldo.CALMA_S + 2 * respaldo.CADA_S)
    escena.datos = "v2"
    escena.falla_volcado = True
    escena.pasan(3 * 3600)
    assert len(escena.avisos) == 1
    assert "Docker apagado" in escena.avisos[0]
    escena.falla_volcado = False
    escena.pasan(respaldo.REENVIO_S + respaldo.CALMA_S)
    assert escena.volcados == 2
    escena.datos = "v3"
    escena.falla_volcado = True
    escena.pasan(3600)
    assert len(escena.avisos) == 2  # tras una copia buena, el siguiente fallo vuelve a avisar


def test_base_caida_avisa_una_vez_por_cada_caida(escena):
    escena.pasan(respaldo.CALMA_S + 2 * respaldo.CADA_S)
    for caida in (1, 2):
        escena.base_caida = True
        escena.pasan(3600)
        assert len(escena.avisos) == caida
        assert "La base de datos no responde" in escena.avisos[-1]
        assert "anki_postgres" in escena.avisos[-1]
        escena.base_caida = False
        escena.pasan(2 * respaldo.CADA_S)  # vuelve sin cambios: no hay copia nueva y aun asi se rearma
    assert escena.volcados == 1


def test_la_base_caida_no_gasta_el_aviso_de_la_copia(escena):
    escena.base_caida = True
    escena.pasan(600)
    escena.base_caida = False
    escena.falla_volcado = True
    escena.pasan(3600)
    assert len(escena.avisos) == 2
    assert "No pude completar el respaldo" in escena.avisos[-1]


def test_envio_a_telegram_sin_sonido_y_sin_filtrar_el_token(monkeypatch, tmp_path):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:SECRETO")
    monkeypatch.setenv("TELEGRAM_OPERATOR_CHAT_ID", "42")
    peticiones = []

    def responder(request: httpx.Request) -> httpx.Response:
        peticiones.append(request)
        return httpx.Response(200, json={"ok": True, "result": {}})

    archivo = respaldo.guardar_copia(_cfg(tmp_path), b"datos", AHORA)
    respaldo.enviar_copia(archivo, lambda token: telegram.TelegramClient(token, transport=httpx.MockTransport(responder)))
    cuerpo = peticiones[0].read()
    assert peticiones[0].url.path.endswith("/sendDocument")
    assert b"disable_notification" in cuerpo and archivo.name.encode() in cuerpo

    def rechazar(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"ok": False, "description": "chat 123:SECRETO not found"})

    def cortar(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"fallo en {request.url}")

    for manejador in (rechazar, cortar):
        with pytest.raises(telegram.TelegramError) as error:
            respaldo.enviar_copia(archivo, lambda t, m=manejador: telegram.TelegramClient(t, transport=httpx.MockTransport(m)))
        assert "SECRETO" not in str(error.value)


def test_copia_demasiado_grande_no_se_manda(monkeypatch, tmp_path):
    monkeypatch.setattr(respaldo, "MAX_TELEGRAM", 10)
    archivo = respaldo.guardar_copia(_cfg(tmp_path), b"datos", AHORA)
    with pytest.raises(respaldo.RespaldoError):
        respaldo.enviar_copia(archivo, lambda token: pytest.fail("no debia conectar"))


def test_orden_que_corre_en_el_contenedor(monkeypatch, tmp_path):
    ordenes = []

    class Hecho:
        returncode, stdout, stderr = 0, b"PGDMP...", b""

    monkeypatch.setattr(respaldo.subprocess, "run", lambda orden, **kw: ordenes.append(orden) or Hecho())
    respaldo.Herramientas(_cfg(tmp_path)).volcar()
    assert ordenes[0] == ["docker", "exec", "-i", "anki_postgres", "pg_dump", "-U", "u", "-d", "b", "-Fc"]


def test_el_servicio_de_las_pruebas_no_hace_respaldos(monkeypatch):
    from fastapi.testclient import TestClient

    from service import main

    monkeypatch.setenv("BACKUP_PASSPHRASE", CLAVE)
    monkeypatch.setattr(main, "_start_backups", lambda *a: pytest.fail("no debia arrancar"))
    with TestClient(main.create_app(start_worker=False)) as cliente:
        assert cliente.get("/health").status_code == 200


def test_sin_clave_el_servicio_arranca_y_no_hace_respaldos(monkeypatch):
    from service import main

    monkeypatch.delenv("BACKUP_PASSPHRASE", raising=False)
    assert main._start_backups(None, None) is None


def test_con_clave_el_vigilante_mira_la_cola_de_trabajos(monkeypatch, tmp_path):
    from service import main

    monkeypatch.setenv("BACKUP_PASSPHRASE", CLAVE)
    monkeypatch.setenv("BACKUP_DIR", str(tmp_path))
    trabajos = []
    store = type("Store", (), {"all_jobs": lambda self: trabajos})()
    vigilante = main._start_backups(store, None)
    try:
        assert vigilante.ocupado() is False
        trabajos.append(type("Job", (), {"status": "running"})())
        assert vigilante.ocupado() is True
    finally:
        vigilante.detener()
