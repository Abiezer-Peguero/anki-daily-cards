"""Validacion del enlace que llega a POST /jobs/descargar y nombre del audio descargado (etapa 25a).

El enlace lo escribe un alumno (o el bot) y acaba en yt-dlp, que corre en la maquina del negocio. Por eso se
exige un enlace https publico, de UN solo sitio: nada de direcciones locales o privadas (el servicio y n8n viven
en esa misma red) ni de credenciales dentro del enlace.

Limite conocido: se comprueba a donde apunta el dominio al recibir el enlace, pero yt-dlp puede seguir redirecciones
despues; eso no se controla aqui.
"""
from __future__ import annotations

import ipaddress
import re
import socket
import unicodedata
from typing import Callable
from urllib.parse import parse_qs, urlsplit

MAX_URL_CHARS = 2048
# Largo maximo de '<cliente>__<titulo>' (sin extension). Telegram cambio el nombre de un .txt de 74 caracteres que mando el bot
# (junto los '__' y quito '-_', y lo corto); uno de 18 llego intacto (2026-12-13). El limite exacto no se conoce: 40 deja margen.
MAX_STEM_CHARS = 40
MIN_TITLE_CHARS = 10  # aunque el cliente sea largo, del titulo entran al menos estos caracteres
_ID_YOUTUBE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_LABEL_RE = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?$")
_BLOCKED_SUFFIXES = (".localhost", ".local", ".internal", ".lan", ".home.arpa", ".localdomain", ".intranet", ".corp")


class LinkError(ValueError):
    """El enlace no se puede aceptar. El mensaje se muestra tal cual al operador."""


def _check_host(host: str) -> None:
    if not host:
        raise LinkError("El enlace no tiene dominio.")
    if not host.isascii():
        raise LinkError("El dominio debe estar en ASCII (usa la forma punycode si tiene tildes o letras especiales).")
    if host == "localhost" or host.endswith(_BLOCKED_SUFFIXES):
        raise LinkError("No se aceptan enlaces a direcciones locales o internas.")
    try:
        ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        pass
    else:
        raise LinkError("No se aceptan enlaces con una direccion IP; usa el enlace con el dominio del sitio.")
    labels = host.split(".")
    if len(labels) < 2 or not all(_LABEL_RE.match(label) for label in labels):
        raise LinkError("El dominio del enlace no es valido.")
    last = labels[-1]
    if last.isdigit() or last.startswith("0x"):  # 2130706433, 0x7f.1 ... : formas disfrazadas de una IP
        raise LinkError("No se aceptan enlaces con una direccion IP; usa el enlace con el dominio del sitio.")


def _check_public(host: str, resolver: Callable) -> None:
    try:
        infos = resolver(host, 443, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise LinkError(f"No se pudo resolver el dominio {host!r}: revisa el enlace o la conexion.") from exc
    for info in infos:
        address = str(info[4][0]).split("%")[0]
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            raise LinkError("El dominio apunta a una direccion que no se pudo comprobar.") from None
        if not ip.is_global:
            raise LinkError("El dominio apunta a una red local o privada: no se acepta.")


def validate_url(raw: str, *, resolve: bool = True, resolver: Callable | None = None) -> str:
    """Devuelve el enlace limpio o lanza LinkError. `resolve=False` omite la consulta DNS (solo revisa el texto)."""
    url = (raw or "").strip()
    if not url:
        raise LinkError("Falta el enlace.")
    if len(url) > MAX_URL_CHARS:
        raise LinkError(f"El enlace es demasiado largo (maximo {MAX_URL_CHARS} caracteres).")
    if any(ch.isspace() or ord(ch) < 32 for ch in url):
        raise LinkError("El enlace no puede tener espacios ni saltos de linea: manda UN solo enlace.")
    if not url.lower().startswith("https://"):
        raise LinkError(f"Solo se aceptan enlaces que empiecen con https:// (llego: {url[:40]!r}).")
    if url.lower().count("http") > 1:
        raise LinkError("El enlace parece tener otro enlace pegado dentro. Usa UN solo enlace completo.")
    try:
        parts = urlsplit(url)
        port = parts.port
        host = (parts.hostname or "").lower()
    except ValueError as exc:
        raise LinkError("El enlace no es valido.") from exc
    if "@" in parts.netloc:
        raise LinkError("El enlace no puede llevar usuario ni clave dentro.")
    if port not in (None, 443):
        raise LinkError("Solo se aceptan enlaces al puerto normal de https.")
    _check_host(host)
    if resolve:
        _check_public(host, resolver or socket.getaddrinfo)
    return url


def youtube_corto(url: str) -> str | None:
    """La forma corta `https://youtu.be/<id>` de un enlace a un VIDEO de YouTube, o None si no es uno."""
    try:
        partes = urlsplit(url)
        host = (partes.hostname or "").lower()
    except ValueError:
        return None
    ruta = [p for p in partes.path.split("/") if p]
    candidato = None
    if host == "youtu.be" and ruta:
        candidato = ruta[0]
    elif host == "youtube.com" or host.endswith(".youtube.com"):
        if ruta[:1] == ["watch"]:
            candidato = (parse_qs(partes.query).get("v") or [None])[0]
        elif len(ruta) >= 2 and ruta[0] in ("shorts", "live", "embed"):
            candidato = ruta[1]
    return f"https://youtu.be/{candidato}" if candidato and _ID_YOUTUBE.match(candidato) else None


def build_source_name(title: str | None, client_ref: str | None, suffix: str = ".mp3") -> str:
    """Nombre del audio para emparejar con su .txt de oraciones: '<cliente>__<titulo>.mp3' (o solo '<titulo>.mp3').

    El titulo se pasa a ASCII sin tildes y SOLO letras, numeros y '_' (cualquier otra cosa, incluido '-', pasa a '_');
    se recorta para que '<cliente>__<titulo>' no pase de MAX_STEM_CHARS. Si queda vacio se usa 'audio'.
    """
    ascii_title = unicodedata.normalize("NFKD", title or "").encode("ascii", "ignore").decode("ascii")
    stem = re.sub(r"[^A-Za-z0-9]+", "_", ascii_title).strip("_")
    prefix = f"{client_ref}__" if client_ref else ""
    room = max(MIN_TITLE_CHARS, MAX_STEM_CHARS - len(prefix))
    stem = stem[:room].strip("_") or "audio"
    return f"{prefix}{stem}{suffix}"
