"""Contenido que un cliente manda por correo al buzon del negocio (Fase 4, etapa 3b; DF3-16, DF3-65 a DF3-67, DF3-73).

POST /contenido/correo  {de, asunto, texto, html, adjuntos, automatico}
    -> {texto, comandos, acuse}

n8n solo lee el correo y avisa: aqui se decide que se le dice al operador (`texto`), las lineas que puede copiar al bot
(`comandos`) y el correo que le toca al cliente (`acuse`, o null): «Recibimos tu contenido», o la peticion del audio si el
asunto nombra un mazo y solo trae un enlace que no es de un video de YouTube. Solo se atiende a un remitente que sea un
cliente activo.

E4: si el asunto nombra un mazo y el periodo esta al dia, cada video de YouTube se pide solo (crea la peticion y encola
la descarga), hasta `settings.MAX_LINKS_PER_DAY` al dia. Lo que no se pueda pedir solo sale como linea para el operador.
Audio adjunto, .txt, Drive y clase siguen a mano. Repetir el correo no duplica nada: el mismo enlace no entra dos veces.
El cuerpo del correo no se guarda ni se registra en logs.
"""
from __future__ import annotations

import hashlib
import html as html_lib
import logging
import os
import re
import tempfile
import unicodedata
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import psycopg
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile

from anki_pipeline import config
from service import antivirus, links, pending, repo, settings
from service.negocio import _base_o_503
from service.pedidos import crear_peticion, crear_peticion_audio
from service.security import require_api_key

log = logging.getLogger("anki.service")

ORACIONES = settings.CLIENT_SENTENCES  # E3: las que pide la linea (siempre es material de un cliente)
MAX_COMANDOS = 5           # lineas de enlace que se dan para copiar
MAX_ENLACES_POR_CORREO = 10  # enlaces de un correo que se intentan pedir solos
MAX_AUDIOS_POR_CORREO = 5    # audios adjuntos de un correo que se piden solos (DF3-86)
MAX_EXTRACTO = 600
RECIBIDO = "recibido"   # correo que le toca al cliente
PEDIR_AUDIO = "pedir_audio"
MAZO_CLASE = "aula"     # el contenido de clase no lo pide el cliente: solo se avisa (DF3-17)
HUECO_MAZO = "MAZO"     # el bot la rechaza tal cual, asi el operador tiene que cambiarla

_URL = re.compile(r"""https?://[^\s<>"'()\[\]]+""", re.IGNORECASE)
_CODIGO = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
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
    sube_audios: bool = False  # el workflow sabe mandar los adjuntos a /contenido/audio (DF3-86)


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


def enlaces(texto: str) -> Enlaces:
    youtube: list[str] = []
    drive: list[str] = []
    otros: list[str] = []
    for url in _URL.findall(texto):
        url = url.rstrip(".,;:!?*_>")
        video = links.youtube_corto(url)
        if video:
            destino, valor = youtube, video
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


class NoPedido(Exception):
    """Un enlace que no se pidio solo. Con `a_mano` se le da al operador la linea para pedirlo."""

    def __init__(self, motivo: str, a_mano: bool = True):
        super().__init__(motivo)
        self.a_mano = a_mano


Pedir = Callable[[str, str], int]  # (enlace, mazo) -> numero de la peticion creada; NoPedido si no la crea


def _linea(url: str, codigo: str, mazo: str) -> str:
    return f"{url} {codigo} {mazo} {ORACIONES}"


def _pedir_solos(urls: list[str], codigo: str, mazo: str, pedir: Pedir) -> tuple[list[str], list[str]]:
    """Pide cada video. Devuelve (frases para el operador, lineas para copiar: primero las de enlace, luego `descartar`)."""
    frases: list[str] = []
    a_mano: list[str] = []
    descartes: list[str] = []
    for url in urls[:MAX_ENLACES_POR_CORREO]:
        try:
            numero = pedir(url, mazo)
        except NoPedido as exc:
            if not exc.a_mano:
                frases.append(f"↩️ {url}: {exc}")
                continue
            frases.append(f"✋ No pedí {url}: {exc}")
            a_mano.append(_linea(url, codigo, mazo))
        else:
            frases.append(f"📥 Petición {numero} creada: {url}")
            descartes.append(f"descartar {numero}")
    if descartes:
        frases.append("Transcribiendo: el .txt te llega aquí cuando le toque. Si alguna no la vas a procesar, manda su «descartar».")
    if a_mano:
        frases.append("Lo que no pedí, pídelo con su línea de abajo (una por mensaje).")
    if len(urls) > MAX_ENLACES_POR_CORREO:
        frases.append(f"Trae {len(urls)} enlaces: revisé {MAX_ENLACES_POR_CORREO}; los demás están en el buzón.")
    return frases, a_mano[:MAX_COMANDOS] + descartes


def _linea_de_audio(codigo: str, adjunto: str, mazo: str | None) -> str:
    """La linea para pedir a mano un audio adjunto guardado en data\\inbox."""
    return f"{codigo}__audio{os.path.splitext(adjunto)[1].lower()} {mazo or 'MAZO'} {ORACIONES}"


def analizar(
    correo: CorreoRecibido, cliente: repo.ClienteDeContenido | None, pedir: Pedir | None = None,
    subir: list[dict[str, Any]] | None = None,
) -> tuple[str, list[str], str | None]:
    """(texto para el operador, lineas para copiar, correo que le toca al cliente: RECIBIDO, PEDIR_AUDIO o None).

    Sin `pedir` no toca nada; con `pedir` (E4) los videos se piden solos si hay mazo y el periodo esta al dia. En
    `subir` (DF3-86) quedan, con las mismas condiciones, los audios adjuntos que n8n debe mandar a POST /contenido/audio:
    `indice` es su posicion en `adjuntos`."""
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

    if hallados.youtube and pedir and mazo and not cliente.periodo_vencido:
        frases, lineas = _pedir_solos(hallados.youtube, cliente.codigo, mazo, pedir)
        partes += frases
        comandos += lineas
    elif hallados.youtube:
        comandos += [_linea(u, cliente.codigo, elegido) for u in hallados.youtube[:MAX_COMANDOS]]
        partes.append("Para pedirlo, manda al bot la línea de abajo (una por mensaje).")
        if len(hallados.youtube) > MAX_COMANDOS:
            partes.append(f"Trae {len(hallados.youtube)} enlaces: te paso {MAX_COMANDOS}; los demás están en el buzón.")
    if audios and subir is not None and mazo and not cliente.periodo_vencido:
        indices = [i for i, a in enumerate(correo.adjuntos)
                   if os.path.splitext(a)[1].lower() in settings.AUDIO_EXTENSIONS]
        subir += [{"indice": i, "cliente": cliente.codigo, "mazo": mazo,
                   "linea": _linea_de_audio(cliente.codigo, correo.adjuntos[i], mazo)} for i in indices[:MAX_AUDIOS_POR_CORREO]]
        partes.append(f"Trae audio adjunto ({', '.join(audios[:3])[:200]}): lo pido solo; la confirmación llega aparte.")
        if len(audios) > MAX_AUDIOS_POR_CORREO:
            partes.append(f"Trae {len(audios)} audios: pido {MAX_AUDIOS_POR_CORREO}; los demás están en el buzón.")
    elif audios:
        linea = _linea_de_audio(cliente.codigo, audios[0], mazo)
        nombre = linea.split()[0]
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
    def correo_recibido(cuerpo: CorreoRecibido, request: Request) -> dict[str, Any]:
        """Avisa del correo y, si se puede, pide solos sus videos (E4). Repetirlo no duplica peticiones."""
        with _base_o_503(), connect() as conn:
            cliente = repo.cliente_de_contenido(conn, cuerpo.de)

        def pedir(url: str, mazo: str) -> int:
            try:
                nueva = crear_peticion(
                    connect, request.app.state.store, request.app.state.worker, enlace=url, cliente=cliente.codigo,
                    deck=mazo, n_sentences=ORACIONES, limite_diario=settings.MAX_LINKS_PER_DAY)
            except repo.PedidoRepetido as exc:
                raise NoPedido(str(exc), a_mano=False) from exc
            except (repo.LimiteDiario, links.LinkError, antivirus.AntivirusError, ValueError) as exc:
                raise NoPedido(str(exc)) from exc
            except HTTPException as exc:
                raise NoPedido(str(exc.detail)) from exc
            except Exception as exc:  # el correo ya quedo leido: el aviso no se puede perder
                log.warning("correo de cliente: no pude crear una peticion (%s)", type(exc).__name__)
                raise NoPedido("error inesperado; mira la terminal del servicio.") from exc
            return nueva.pedido.pedido_id

        subir: list[dict[str, Any]] = []
        texto, comandos, toca = analizar(cuerpo, cliente, pedir if cliente else None,
                                         subir if cuerpo.sube_audios else None)
        acuse = None
        if toca and cliente is not None:
            with _base_o_503(), connect() as conn:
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
        return {"texto": texto, "comandos": comandos, "acuse": acuse, "subir": subir}

    @router.post("/audio")
    async def audio_adjunto(request: Request) -> dict[str, Any]:
        """Un audio que un cliente adjunto en un correo (DF3-86), en un formulario `file`, `cliente`, `mazo`. Crea su
        peticion y encola la transcripcion. Si no se puede, 200 con el motivo y la linea para pedirlo a mano."""
        limite = settings.max_upload_bytes()
        declarado = request.headers.get("content-length", "")
        demasiado = f"El archivo supera el maximo de {limite // (1024 * 1024)} MB."
        if declarado.isdigit() and int(declarado) > limite + settings.UPLOAD_OVERHEAD_BYTES:
            raise HTTPException(status_code=413, detail=demasiado)
        form = await request.form(max_files=1, max_fields=5)
        temporal: Path | None = None
        try:
            archivo = form.get("file")
            cliente, mazo = str(form.get("cliente") or ""), str(form.get("mazo") or "")
            if not isinstance(archivo, UploadFile) or not _CODIGO.match(cliente) or mazo not in config.DECKS:
                raise HTTPException(status_code=422, detail="Faltan 'file', 'cliente' o 'mazo'.")
            nombre = pending.clean_name(archivo.filename) or "audio"
            extension = os.path.splitext(nombre)[1].lower()
            if extension not in settings.AUDIO_EXTENSIONS:
                raise HTTPException(status_code=422, detail=f"Extension no permitida ({extension or 'sin extension'}).")
            huella, total = hashlib.sha256(), 0
            with tempfile.NamedTemporaryFile(prefix="adjunto_", suffix=extension, delete=False) as salida:
                temporal = Path(salida.name)
                while trozo := await archivo.read(1024 * 1024):
                    total += len(trozo)
                    if total > limite:
                        raise HTTPException(status_code=413, detail=demasiado)
                    huella.update(trozo)
                    salida.write(trozo)
            if total == 0:
                raise HTTPException(status_code=422, detail="El archivo esta vacio.")
            return await run_in_threadpool(_pedir_audio, request, temporal, nombre, huella.hexdigest(), cliente, mazo)
        finally:
            await form.close()
            if temporal:
                temporal.unlink(missing_ok=True)

    def _pedir_audio(request: Request, temporal: Path, nombre: str, huella: str, cliente: str, mazo: str) -> dict[str, Any]:
        try:
            nueva = crear_peticion_audio(
                connect, request.app.state.store, request.app.state.worker, archivo=temporal, nombre=nombre,
                huella=huella, cliente=cliente, deck=mazo, n_sentences=ORACIONES,
                limite_diario=settings.MAX_LINKS_PER_DAY)
        except repo.PedidoRepetido as exc:
            return {"texto": f"↩️ «{nombre}»: {exc}", "comandos": []}
        except (repo.LimiteDiario, repo.ClienteNoExiste, repo.ClienteNoActivo, antivirus.AntivirusError, ValueError) as exc:
            linea = _linea_de_audio(cliente, nombre, mazo)
            return {"texto": (f"✋ No pedí «{nombre}»: {exc}\nPara pedirlo a mano, guárdalo en data\\inbox como "
                              f"{linea.split()[0]} y manda al bot la línea de abajo."),
                    "comandos": [linea]}
        p = nueva.pedido
        return {"texto": (f"📥 Petición {p.pedido_id} creada: audio «{nombre}» de {p.nombre} ({p.codigo}), "
                          f"mazo {config.DECKS[p.deck_alias]}.\nTranscribiendo: el .txt te llega aquí cuando le toque. "
                          "Si no la vas a procesar, manda su «descartar»."),
                "comandos": [f"descartar {p.pedido_id}"]}

    return router
