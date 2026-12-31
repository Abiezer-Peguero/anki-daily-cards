"""Respaldo cifrado de la base del negocio (DF3-81).

El servicio vigila la base: cuando termino de trabajar (cola vacia y sin cambios durante unos minutos) y hay algo
nuevo desde la ultima copia, hace un `pg_dump`, lo cifra con BACKUP_PASSPHRASE, lo guarda en BACKUP_DIR y manda
la misma copia al chat del operador. Ninguna copia se borra. Ni la clave ni el token salen en los registros.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import subprocess
import threading
import time
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import psycopg
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt
from psycopg import sql

from anki_pipeline import config
from service import db, settings, telegram

log = logging.getLogger("anki.service")

MAGIA = b"ANKIDB1\n"  # primeros bytes de toda copia: identifica el formato
_SAL, _NONCE = 16, 12
MIN_CLAVE = 16
PREFIJO = "respaldo-negocio-DB_"
EXTENSION = ".dump.cifrado"
ESTADO = "estado.json"  # huella y nombre de la ultima copia: no lleva datos de clientes
MAX_TELEGRAM = 49 * 1024 * 1024  # un bot no puede mandar archivos de 50 MB o mas

CADA_S = 60.0  # cada cuanto mira el vigilante
CALMA_S = 300.0  # sin trabajos y sin cambios durante este tiempo = ya termino de procesar
MAXIMO_S = 7200.0  # si nunca hay calma, copia igual pasado este tiempo
REENVIO_S = 900.0  # espera entre reintentos de envio a Telegram
TIEMPO_DOCKER_S = 600


class RespaldoError(Exception):
    """Fallo del respaldo. Su mensaje nunca lleva la clave ni el token."""


# ------------------------------------------------------------------ cifrado
def _llave(clave: str, sal: bytes) -> bytes:
    return Scrypt(salt=sal, length=32, n=2**15, r=8, p=1).derive(clave.encode("utf-8"))


def cifrar(datos: bytes, clave: str) -> bytes:
    sal, nonce = os.urandom(_SAL), os.urandom(_NONCE)
    return MAGIA + sal + nonce + AESGCM(_llave(clave, sal)).encrypt(nonce, datos, MAGIA)


def descifrar(copia: bytes, clave: str) -> bytes:
    if not copia.startswith(MAGIA) or len(copia) < len(MAGIA) + _SAL + _NONCE:
        raise RespaldoError("Ese archivo no es una copia de la base del negocio.")
    resto = copia[len(MAGIA):]
    sal, nonce, cifrado = resto[:_SAL], resto[_SAL:_SAL + _NONCE], resto[_SAL + _NONCE:]
    try:
        return AESGCM(_llave(clave, sal)).decrypt(nonce, cifrado, MAGIA)
    except InvalidTag:
        raise RespaldoError("No se pudo abrir la copia: la clave no es la de esa copia o el archivo esta "
                            "danado.") from None


# ------------------------------------------------------------------ configuracion
@dataclass(frozen=True)
class Config:
    clave: str
    carpeta: Path
    contenedor: str
    usuario: str
    base: str


def carpeta_por_defecto() -> Path:
    """Junto a la carpeta del proyecto, fuera del repo."""
    return config.PROJECT_ROOT.parent / "respaldos-negocio-DB"


def leer_config() -> Config:
    clave = os.environ.get("BACKUP_PASSPHRASE", "").strip()
    if not clave:
        raise settings.ConfigError("Falta BACKUP_PASSPHRASE en .env: no se hacen copias de la base.")
    if len(clave) < MIN_CLAVE:
        raise settings.ConfigError(f"BACKUP_PASSPHRASE debe tener al menos {MIN_CLAVE} caracteres.")
    carpeta = os.environ.get("BACKUP_DIR", "").strip()
    return Config(
        clave=clave,
        carpeta=Path(carpeta) if carpeta else carpeta_por_defecto(),
        contenedor=os.environ.get("BACKUP_CONTAINER", "").strip() or "anki_postgres",
        usuario=os.environ.get("POSTGRES_USER", "").strip() or db.DEFAULT_USER,
        base=db.real_db_name(),
    )


# ------------------------------------------------------------------ Postgres dentro del contenedor
class Herramientas:
    """pg_dump, pg_restore y compania, ejecutados dentro del contenedor (dentro no piden contrasena)."""

    def __init__(self, cfg: Config, prefijo: list[str] | None = None) -> None:
        self.cfg = cfg
        self.prefijo = ["docker", "exec", "-i", cfg.contenedor] if prefijo is None else prefijo

    def _correr(self, programa: str, *args: str, entrada: bytes | None = None) -> bytes:
        orden = [*self.prefijo, programa, "-U", self.cfg.usuario, *args]
        try:
            hecho = subprocess.run(orden, input=entrada, capture_output=True, timeout=TIEMPO_DOCKER_S, check=False)
        except FileNotFoundError:
            raise RespaldoError("No encuentro `docker`. ¿Está instalado Docker Desktop?") from None
        except subprocess.TimeoutExpired:
            raise RespaldoError(f"`{programa}` tardó demasiado.") from None
        if hecho.returncode != 0:
            detalle = hecho.stderr.decode("utf-8", "replace").strip()[-400:]
            raise RespaldoError(f"`{programa}` falló. ¿Está encendido Docker Desktop? {detalle}")
        return hecho.stdout

    def volcar(self) -> bytes:
        datos = self._correr("pg_dump", "-d", self.cfg.base, "-Fc")
        if not datos.startswith(b"PGDMP"):
            raise RespaldoError("pg_dump no devolvió una copia válida.")
        return datos

    def crear_base(self, nombre: str) -> None:
        self._correr("createdb", nombre)

    def borrar_base(self, nombre: str) -> None:
        self._correr("dropdb", "--if-exists", "--force", nombre)

    def cargar(self, datos: bytes, nombre: str) -> None:
        self._correr("pg_restore", "-d", nombre, "--exit-on-error", "--single-transaction", entrada=datos)

    def renombrar(self, actual: str, nuevo: str) -> None:
        """Cierra las conexiones a `actual` y le cambia el nombre."""
        cerrar = sql.SQL("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = {} "
                         "AND pid <> pg_backend_pid()").format(sql.Literal(actual)).as_string(None)
        cambiar = sql.SQL("ALTER DATABASE {} RENAME TO {}").format(
            sql.Identifier(actual), sql.Identifier(nuevo)).as_string(None)
        self._correr("psql", "-d", "postgres", "-v", "ON_ERROR_STOP=1", "-q", "-c", cerrar, "-c", cambiar)


# ------------------------------------------------------------------ huella de la base
def resumen(conn: psycopg.Connection) -> dict[str, tuple[int, str]]:
    """Por cada tabla: (filas, huella del contenido). Dos bases iguales dan el mismo resumen."""
    tablas = conn.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename").fetchall()
    salida = {}
    for fila in tablas:
        nombre = fila["tablename"]
        r = conn.execute(sql.SQL(
            "SELECT count(*) AS n, md5(coalesce(string_agg(md5(t::text), '' ORDER BY md5(t::text)), '')) AS h "
            "FROM {} AS t").format(sql.Identifier(nombre))).fetchone()
        salida[nombre] = (r["n"], r["h"])
    return salida


def huella(conn: psycopg.Connection) -> str:
    return hashlib.sha256(json.dumps(resumen(conn), sort_keys=True).encode("utf-8")).hexdigest()


# ------------------------------------------------------------------ copias en disco y envio
def leer_estado(carpeta: Path) -> dict:
    try:
        estado = json.loads((carpeta / ESTADO).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return estado if isinstance(estado, dict) else {}


def escribir_estado(carpeta: Path, estado: dict) -> None:
    temporal = carpeta / (ESTADO + ".tmp")
    temporal.write_text(json.dumps(estado, indent=2), encoding="utf-8")
    temporal.replace(carpeta / ESTADO)


def guardar_copia(cfg: Config, datos: bytes, ahora: datetime) -> Path:
    """Cifra y escribe la copia; nunca pisa una anterior. Se escribe aparte y se renombra: no quedan copias a medias."""
    cfg.carpeta.mkdir(parents=True, exist_ok=True)
    base = PREFIJO + ahora.strftime("%Y-%m-%d_%H%M%S")
    destino = cfg.carpeta / (base + EXTENSION)
    n = 2
    while destino.exists():
        destino, n = cfg.carpeta / f"{base}_{n}{EXTENSION}", n + 1
    temporal = destino.with_name(destino.name + ".tmp")
    temporal.write_bytes(cifrar(datos, cfg.clave))
    temporal.replace(destino)
    return destino


def _con_telegram(accion: Callable[[telegram.TelegramClient, int], None],
                  cliente: Callable[[str], telegram.TelegramClient]) -> None:
    token, chat = settings.telegram_config()
    canal = cliente(token)
    try:
        accion(canal, chat)
    finally:
        canal.close()


def enviar_copia(archivo: Path, cliente: Callable[[str], telegram.TelegramClient] = telegram.TelegramClient) -> None:
    datos = archivo.read_bytes()
    if len(datos) > MAX_TELEGRAM:
        raise RespaldoError(f"La copia pesa {len(datos) / 1048576:.0f} MB y Telegram no deja mandarla. "
                            f"Está guardada en la carpeta de respaldos.")
    _con_telegram(lambda c, chat: c.send_document(chat, archivo.name, datos, "Respaldo de la base (cifrado)."), cliente)


def avisar(texto: str, cliente: Callable[[str], telegram.TelegramClient] = telegram.TelegramClient) -> None:
    """Mensaje al operador. Si tampoco se puede avisar, queda en el registro."""
    try:
        _con_telegram(lambda c, chat: c.send_message(chat, texto), cliente)
    except (telegram.TelegramError, settings.ConfigError) as exc:
        log.warning("respaldo: no se pudo avisar al operador: %s", exc)


# ------------------------------------------------------------------ vigilante
class Vigilante:
    """Decide cuando copiar. `ocupado` dice si hay trabajos en cola; lo demas es inyectable para probarlo."""

    def __init__(self, cfg: Config, ocupado: Callable[[], bool],
                 conectar: Callable[[], AbstractContextManager] = db.connect,
                 herramientas: Herramientas | None = None,
                 enviar: Callable[[Path], None] = enviar_copia,
                 avisar_operador: Callable[[str], None] = avisar,
                 reloj: Callable[[], float] = time.monotonic,
                 ahora: Callable[[], datetime] = datetime.now) -> None:
        self.cfg = cfg
        self.ocupado = ocupado
        self.conectar = conectar
        self.herramientas = herramientas or Herramientas(cfg)
        self.enviar = enviar
        self.avisar = avisar_operador
        self.reloj = reloj
        self.ahora = ahora
        self._visto: str | None = None  # ultima huella nueva observada
        self._desde = 0.0  # desde cuando no cambia
        self._primer_cambio: float | None = None
        self._reintento = 0.0
        self._avisado = False  # fallo de la copia ya avisado
        self._sin_base = False  # caida de la base ya avisada
        self._parar = threading.Event()
        self._hilo: threading.Thread | None = None

    def copiar(self) -> Path:
        """Hace una copia ahora, la guarda y la manda. Si el envio falla, la copia queda y se reintenta."""
        with self.conectar() as conn:
            actual = huella(conn)  # antes de volcar: un cambio durante la copia provoca otra despues
        archivo = guardar_copia(self.cfg, self.herramientas.volcar(), self.ahora())
        estado = {"huella": actual, "archivo": archivo.name, "enviada": False}
        escribir_estado(self.cfg.carpeta, estado)
        log.info("respaldo: copia %s (%d KB)", archivo.name, archivo.stat().st_size // 1024)
        self._mandar(estado)
        return archivo

    def _mandar(self, estado: dict) -> None:
        self._reintento = self.reloj() + REENVIO_S
        self.enviar(self.cfg.carpeta / estado["archivo"])
        escribir_estado(self.cfg.carpeta, {**estado, "enviada": True})
        self._reintento, self._avisado = 0.0, False

    def revisar(self) -> None:
        """Una vuelta del vigilante. Nunca lanza: un fallo se registra y se avisa una vez.

        La base caida se avisa aparte, una vez por cada caida (DF3-85)."""
        try:
            self._revisar()
        except psycopg.OperationalError as exc:
            if not self._sin_base:
                self._sin_base = True
                log.warning("respaldo: la base no responde: %s", type(exc).__name__)
                self.avisar("⚠️ La base de datos no responde. Mientras siga así no hay repartos ni copias: "
                            f"revisa que Docker Desktop y el contenedor {self.cfg.contenedor} estén encendidos.")
        except Exception as exc:  # noqa: BLE001  (el hilo no debe morir)
            detalle = str(exc) if isinstance(exc, (RespaldoError, telegram.TelegramError, settings.ConfigError)) \
                else type(exc).__name__
            if not self._avisado:  # una vez hasta que una copia vuelva a salir bien
                self._avisado = True
                log.warning("respaldo: fallo: %s", detalle)
                self.avisar(f"⚠️ No pude completar el respaldo de la base: {detalle}")

    def _revisar(self) -> None:
        t = self.reloj()
        with self.conectar() as conn:
            actual = huella(conn)
        self._sin_base = False  # la base contesta: la proxima caida se avisa otra vez
        estado = leer_estado(self.cfg.carpeta)
        if actual == estado.get("huella"):
            self._visto = self._primer_cambio = None
            archivo = estado.get("archivo")
            if not estado.get("enviada") and archivo and (self.cfg.carpeta / archivo).is_file() \
                    and t >= self._reintento:
                self._mandar(estado)
            return
        if self._primer_cambio is None:
            self._primer_cambio = t
        if actual != self._visto or self.ocupado():
            self._visto, self._desde = actual, t
        if t - self._desde >= CALMA_S or t - self._primer_cambio >= MAXIMO_S:
            if t < self._reintento:  # el ultimo intento fallo hace poco
                return
            self._reintento = t + REENVIO_S
            self.copiar()
            self._visto = self._primer_cambio = None

    def iniciar(self) -> None:
        def bucle() -> None:
            while not self._parar.wait(CADA_S):
                self.revisar()

        self._hilo = threading.Thread(target=bucle, name="respaldo", daemon=True)
        self._hilo.start()
        log.info("respaldo: activo; copias en %s", self.cfg.carpeta)

    def detener(self, timeout: float = 5.0) -> None:
        self._parar.set()
        if self._hilo is not None:
            self._hilo.join(timeout)
            self._hilo = None
