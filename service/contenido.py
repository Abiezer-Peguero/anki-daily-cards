"""Contenido que un cliente manda por correo al buzon del negocio (Fase 4, etapa 3b; DF3-16, DF3-65 a DF3-67, DF3-73).

POST /contenido/correo  {de, asunto, texto, html, adjuntos, automatico}
    -> {texto, comandos, acuse}

n8n solo lee el correo y avisa: aqui se decide que se le dice al operador (`texto`), las lineas que puede copiar al bot
(`comandos`) y el correo que le toca al cliente (`acuse`, o null): «Recibimos tu contenido», o la peticion del audio si el
asunto nombra un mazo y solo trae un enlace que no es de un video de YouTube. Solo se atiende a un remitente que sea un
cliente activo. No encola ni descarga nada: el operador manda la linea cuando quiera (etapa 4 lo automatizara).
El cuerpo del correo no se guarda ni se registra en logs.
"""
from __future__ import annotations

import html as html_lib
import os
import re
import unicodedata
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, urlsplit

import psycopg
from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from anki_pipeline import config
from service import repo, settings
from service.negocio import _base_o_503
from service.security import require_api_key

ORACIONES = settings.CLIENT_SENTENCES  # E3: las que pide la linea (siempre es material de un cliente)
MAX_COMANDOS = 5
MAX_EXTRACTO = 600
RECIBIDO = "recibido"   # correo que le toca al cliente
PEDIR_AUDIO = "pedir_audio"
MAZO_CLASE = "aula"     # el contenido de clase no lo pide el cliente: solo se avisa (DF3-17)
HUECO_MAZO = "MAZO"     # el bot la rechaza tal cual, asi el operador tiene que cambiarla

_URL = re.compile(r"""https?://[^\s<>"'()\[\]]+""", re.IGNORECASE)
_ID_YOUTUBE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_CEDULA = re.compile(r"(?<!\d)\d{3}[\s-]?\d{7}[\s-]?\d(?!\d)")
_CORTE_CITA = re.compile(r"^(el .+ escribi[oó]:|on .+ wrote:|-{2,}\s*(mensaje original|original message|forwarded message).*)$",
                         re.IGNORECASE)


class CorreoRecibido(BaseModel):
    """Cuerpo de POST /contenido/correo: lo que n8n saca de un correo nuevo del buzon del negocio."""

    de: str = Field(default="", max_length=320)
    asunto: str = Field(default="", max_length=2000)
    texto: str = Field(default="", max_length=100_000)
    html: str = Field(default="", max_length=500_000)
    adjuntos: list[str] = Field(default_factory=list, max_length=100)
    automatico: bool = False  # respuesta automatica o rebote: nunca se le contesta


@dataclass(frozen=True)
class Enlaces:
    youtube: list[str]   # forma corta canonica, sin repetidos
    drive: list[str]
    otros: list[str]


def cuerpo_propio(texto: str) -> str:
    """El texto sin lo citado de correos anteriores (lineas con `>` y todo lo que sigue a «El ... escribió:»)."""
    lineas = []
    for linea in texto.replace("\r", "").split("\n"):
        limpia = linea.strip()
        if _CORTE_CITA.match(limpia):
            break
        if not limpia.startswith(">"):
            lineas.append(linea)
    return "\n".join(lineas).strip()


def texto_de_html(html: str) -> str:
    """Texto plano aproximado de un correo que solo trae HTML, con los enlaces de los `href` al final."""
    sin_cita = re.split(r"""<blockquote|<div[^>]+class=["']gmail_quote""", html, maxsplit=1, flags=re.IGNORECASE)[0]
    hrefs = re.findall(r"""href=["'](https?://[^"']+)["']""", sin_cita, flags=re.IGNORECASE)
    sin_bloques = re.sub(r"(?is)<(style|script)\b.*?</\1>", " ", sin_cita)
    plano = re.sub(r"<[^>]+>", " ", re.sub(r"(?i)<br\s*/?>|</(p|div|li|tr)>", "\n", sin_bloques))
    return html_lib.unescape("\n".join([plano, *hrefs])).strip()


def _id_youtube(url: str) -> str | None:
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
    return candidato if candidato and _ID_YOUTUBE.match(candidato) else None


def enlaces(texto: str) -> Enlaces:
    youtube: list[str] = []
    drive: list[str] = []
    otros: list[str] = []
    for url in _URL.findall(texto):
        url = url.rstrip(".,;:!?*_>")
        video = _id_youtube(url)
        if video:
            destino, valor = youtube, f"https://youtu.be/{video}"
        elif re.match(r"https?://(drive|docs)\.google\.com/", url, re.IGNORECASE):
            destino, valor = drive, url
        else:
            destino, valor = otros, url
        if valor not in destino:
            destino.append(valor)
    return Enlaces(youtube, drive, otros)


def _plano(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", s.lower()) if not unicodedata.combining(c))


def mazo_del_asunto(asunto: str) -> str | None:
    """El alias del mazo que nombra el asunto (en singular o plural). None si no nombra ninguno o nombra varios distintos.
    `aula` = pide contenido de clase (dice clase, aula o English Immersion)."""
    palabras = re.findall(r"[a-z]+", _plano(asunto))
    formas: dict[str, str] = {}
    for alias in config.DECKS:
        if alias != MAZO_CLASE:
            formas |= {alias: alias, alias + "s": alias, alias.removesuffix("s"): alias}
    formas |= {"documentary": "documentaries"}
    hallados = {formas[p] for p in palabras if p in formas}
    if {"clase", "clases", "aula", "immersion"} & set(palabras):
        hallados.add(MAZO_CLASE)
    return hallados.pop() if len(hallados) == 1 else None


def tapar_cedulas(s: str) -> str:
    return _CEDULA.sub("[cédula]", s)


def _extracto(cuerpo: str) -> str:
    limpio = tapar_cedulas(re.sub(r"\n\s*\n+", "\n", cuerpo)).strip()
    if len(limpio) > MAX_EXTRACTO:
        limpio = limpio[:MAX_EXTRACTO].rstrip() + "…"
    return f"Texto del correo:\n{limpio}" if limpio else "El correo no trae texto."


def _mazos_para_elegir() -> str:
    return ", ".join(a for a in config.DECKS if a != MAZO_CLASE)


def analizar(correo: CorreoRecibido, cliente: repo.ClienteDeContenido | None) -> tuple[str, list[str], str | None]:
    """(texto para el operador, lineas para copiar, correo que le toca al cliente: RECIBIDO, PEDIR_AUDIO o None). Pura."""
    asunto = tapar_cedulas(correo.asunto.strip())[:150] or "(sin asunto)"
    remitente = correo.de.strip()[:120] or "alguien"
    if cliente is None:
        clase = "Aviso automático o rebote" if correo.automatico else "Correo"
        extra = "" if correo.automatico else " No es de ningún cliente registrado."
        return (f"📭 {clase} en el buzón del negocio, de {remitente}: «{asunto}».{extra} No lo procesé: léelo en el buzón.",
                [], None)
    quien = f"{cliente.nombre} ({cliente.codigo})"
    if correo.automatico:
        return f"📭 Respuesta automática de {quien}: «{asunto}». No le contesté.", [], None
    if cliente.estado != "activo":
        return (f"⛔ {quien} está {cliente.estado} y mandó un correo: «{asunto}». No lo proceses; no le contesté.", [], None)

    cuerpo = cuerpo_propio(correo.texto) or cuerpo_propio(texto_de_html(correo.html))
    hallados = enlaces(cuerpo)
    mazo = mazo_del_asunto(correo.asunto)
    audios = [a for a in correo.adjuntos if os.path.splitext(a)[1].lower() in settings.AUDIO_EXTENSIONS]
    textos = [a for a in correo.adjuntos if a.lower().endswith(".txt")]
    cabeza = f"📨 Contenido de {quien}: «{asunto}»."
    if mazo == MAZO_CLASE:
        return (f"🏫 {quien} escribió sobre contenido de clase: «{asunto}». Tú decides; no le contesté.\n{_extracto(cuerpo)}",
                [], None)

    partes = [cabeza]
    comandos: list[str] = []
    elegido = mazo or HUECO_MAZO
    if mazo:
        partes.append(f"Mazo: {config.DECKS[mazo]}.")
    elif hallados.youtube or audios or hallados.drive:
        partes.append(f"No reconocí el mazo en el asunto: cambia {HUECO_MAZO} por uno de: {_mazos_para_elegir()}.")

    if hallados.youtube:
        comandos += [f"{u} {cliente.codigo} {elegido} {ORACIONES}" for u in hallados.youtube[:MAX_COMANDOS]]
        partes.append("Para pedirlo, manda al bot la línea de abajo (una por mensaje).")
        if len(hallados.youtube) > MAX_COMANDOS:
            partes.append(f"Trae {len(hallados.youtube)} enlaces: te paso {MAX_COMANDOS}; los demás están en el buzón.")
    if audios:
        nombre = f"{cliente.codigo}__audio{os.path.splitext(audios[0])[1].lower()}"
        comandos.append(f"{nombre} {elegido} {ORACIONES}")
        partes.append(f"Trae audio adjunto ({', '.join(audios[:3])[:200]}): guárdalo en data\\inbox como {nombre} "
                      "y manda al bot esa línea.")
    if hallados.drive:
        partes.append(f"Trae un enlace de Drive (puede ser un audio grande): {hallados.drive[0][:300]}\n"
                      f"Descárgalo a data\\inbox como {cliente.codigo}__audio y su extensión, y manda ese nombre al bot.")
    if textos:
        comandos.append(f"cargar {cliente.codigo}")
        partes.append(f"Trae un .txt ({', '.join(textos[:3])[:200]}), por ejemplo un capítulo de libro: es a mano. "
                      "Cuando tengas las oraciones, mándalas con el pie de foto de abajo.")

    if not (hallados.youtube or audios or hallados.drive or textos):
        # sin mazo en el asunto un enlace puede ser el de la firma: ahi no se le escribe
        if hallados.otros and mazo:
            return "\n".join([
                (f"🔗 {quien}, mazo {config.DECKS[mazo]}: «{asunto}». El enlace no es de un video de YouTube: "
                 "le mando un correo pidiéndole el audio."),
                hallados.otros[0][:300]]), [], PEDIR_AUDIO
        partes = [f"❔ {quien} escribió: «{asunto}». No trae enlace de YouTube ni adjunto que procesar; no le contesté."]
        if hallados.otros:
            partes.append(f"Trae otro enlace, pero el asunto no dice el mazo: {hallados.otros[0][:300]}")
        partes.append(_extracto(cuerpo))
        return "\n".join(partes), [], None

    if cliente.periodo_vencido:
        partes.append("⚠️ Ese cliente tiene el período vencido.")
    return "\n".join(partes), comandos, RECIBIDO


def crear_router(connect: Callable[[], AbstractContextManager[psycopg.Connection]]) -> APIRouter:
    router = APIRouter(prefix="/contenido", dependencies=[Depends(require_api_key)])

    @router.post("/correo")
    def correo_recibido(cuerpo: CorreoRecibido) -> dict[str, Any]:
        """Solo lectura: se puede repetir sin efectos."""
        with _base_o_503(), connect() as conn:
            cliente = repo.cliente_de_contenido(conn, cuerpo.de)
            texto, comandos, toca = analizar(cuerpo, cliente)
            acuse = None
            if toca and cliente is not None:
                soporte = repo.correo_soporte(conn)
                if toca == PEDIR_AUDIO:
                    asunto, clave = "contenido_audio_asunto", "contenido_audio_cuerpo"
                else:
                    asunto = "contenido_asunto"
                    clave = "contenido_en_cola" if cliente.tiene_contenido else "contenido_recibido"
                acuse = {
                    "email": cliente.email,
                    "asunto": repo.mensaje(conn, asunto, cliente.nombre),
                    "texto": repo.con_pie_de_soporte(conn, repo.mensaje(conn, clave, cliente.nombre), soporte),
                    "soporte": soporte,
                }
        return {"texto": texto, "comandos": comandos, "acuse": acuse}

    return router
