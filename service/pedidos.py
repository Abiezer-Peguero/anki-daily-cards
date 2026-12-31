"""Peticiones por enlace (Fase 4, DF3-67 y DF3-69): el enlace de un cliente entra a su cola, se descarga y transcribe al
llegar, y el prompt espera a que termine lo anterior.

POST /pedidos                        {url, cliente, deck, n_sentences?, language?}: crea la peticion y encola la descarga.
GET  /pedidos/turno                  las que ya toca mandar al operador (`listo`) o fallaron (`fallido`).
POST /pedidos/{numero}/entregado     el operador ya recibio el prompt.
POST /pedidos/{numero}/descartar     no se va a procesar.
El prompt de cada una sale de GET /jobs/{job_id}/prompt y las oraciones vuelven por /cargar con `cargar <codigo> <numero>`.
"""
from __future__ import annotations

import logging
import os
import shutil
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path as Ruta
from typing import Annotated, Any

import psycopg
from fastapi import APIRouter, Depends, HTTPException, Path, Request
from pydantic import BaseModel, Field

from anki_pipeline import config
from anki_pipeline.decks import resolve_deck
from service import antivirus, links, pipeline, repo, settings
from service.jobs import FAILED, SUCCEEDED, Job, JobStore
from service.negocio import _base_o_503
from service.security import require_api_key
from service.worker import Worker

log = logging.getLogger("anki.service")

Numero = Annotated[int, Path(ge=1, le=10**18, description="Numero de la peticion")]


class PedidoNuevo(BaseModel):
    url: str = Field(min_length=1, max_length=links.MAX_URL_CHARS)
    cliente: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    deck: str = Field(min_length=1, max_length=40)
    n_sentences: int | None = Field(default=None, ge=1, le=settings.MAX_LINES)
    language: str = Field(default="en", pattern=r"^(auto|[a-z]{2,3})$")


def _pie(p: repo.Pedido) -> str:
    return f"cargar {p.codigo} {p.pedido_id}"


def _quien(p: repo.Pedido) -> str:
    return f"{p.nombre} ({p.codigo})"


def _mazo(alias: str) -> str:
    return config.DECKS.get(alias, alias)


@dataclass(frozen=True)
class Peticion:
    """Una peticion recien creada, con su descarga ya encolada."""

    pedido: repo.Pedido
    job_id: str
    delante: bool  # todavia no le toca


def crear_peticion(
    connect: Callable[[], AbstractContextManager[psycopg.Connection]], store: JobStore, worker: Worker, *,
    enlace: str, cliente: str, deck: str, n_sentences: int | None = None, language: str = "en",
    limite_diario: int | None = None,
) -> Peticion:
    """Deja el enlace en la cola del cliente y encola su descarga. La usan `POST /pedidos` y el correo del cliente (E4).

    Lanza LinkError, AntivirusError, ValueError (mazo), ClienteNoExiste, ClienteNoActivo, PedidoRepetido, LimiteDiario o
    HTTPException 503 (base). Ningun error guarda nada."""
    url = links.validate_url(enlace)
    url = links.youtube_corto(url) or url  # una sola forma: asi el mismo video no entra dos veces
    antivirus.ensure_ready()
    deck = resolve_deck(deck)[0]

    nuevo = None
    try:
        with _base_o_503(), connect() as conn:
            p = repo.crear_pedido(conn, codigo=cliente, enlace=url, deck_alias=deck, reintentable=store.fallo,
                                  limite_diario=limite_diario)
            job = store.create("descargar", client_ref=p.codigo, language=language, deck=deck,
                               n_sentences=n_sentences, input_file=pipeline.DOWNLOAD_AUDIO_NAME)
            nuevo = job.job_id
            (store.job_dir(nuevo) / pipeline.LINK_FILE).write_text(url, encoding="utf-8")
            repo.guardar_trabajo_pedido(conn, p.pedido_id, nuevo)
            delante = repo.pedido_tiene_delante(conn, p.pedido_id, store.fallo)
    except BaseException:  # la base no confirmo: el trabajo no debe quedar suelto
        if nuevo:
            store.discard(nuevo)
        raise
    worker.submit(nuevo)
    return Peticion(p, nuevo, delante)


def crear_peticion_audio(
    connect: Callable[[], AbstractContextManager[psycopg.Connection]], store: JobStore, worker: Worker, *,
    archivo: Ruta, nombre: str, huella: str, cliente: str, deck: str, n_sentences: int | None = None,
    limite_diario: int | None = None,
) -> Peticion:
    """Como `crear_peticion`, para un audio adjunto (DF3-86). `archivo` es la copia temporal, que se mueve al trabajo;
    `huella` es su sha256 (el mismo audio no entra dos veces, salvo que su transcripcion fallara).

    Lanza AntivirusError, ValueError (mazo), ClienteNoExiste, ClienteNoActivo, PedidoRepetido, LimiteDiario o
    HTTPException 503 (base). Ningun error guarda nada."""
    antivirus.ensure_ready()
    deck = resolve_deck(deck)[0]
    base, extension = os.path.splitext(nombre)
    extension = extension.lower()

    nuevo = None
    try:
        with _base_o_503(), connect() as conn:
            p = repo.crear_pedido(conn, codigo=cliente, enlace=f"audio:{huella}", deck_alias=deck, reintentable=store.fallo,
                                  limite_diario=limite_diario, origen="audio", titulo=nombre)
            job = store.create("adjunto", client_ref=p.codigo, language="en", deck=deck, n_sentences=n_sentences,
                               input_file=f"entrada{extension}",
                               source_name=links.build_source_name(base, p.codigo, suffix=extension))
            nuevo = job.job_id
            shutil.move(archivo, store.job_dir(nuevo) / job.input_file)
            repo.guardar_trabajo_pedido(conn, p.pedido_id, nuevo)
            delante = repo.pedido_tiene_delante(conn, p.pedido_id, store.fallo)
    except BaseException:  # la base no confirmo: el trabajo no debe quedar suelto
        if nuevo:
            store.discard(nuevo)
        raise
    worker.submit(nuevo)
    return Peticion(p, nuevo, delante)


def _cabeza(p: repo.Pedido) -> str:
    return f"Petición {p.pedido_id} de {_quien(p)}, mazo {_mazo(p.deck_alias)}."


def _mensaje_de_fallo(p: repo.Pedido, motivo: str) -> str:
    es_audio = (p.enlace or "").startswith("audio:")
    que_hacer = "Pide al cliente que reenvíe el audio" if es_audio else "Vuelve a mandar el enlace"
    mensaje = f"❌ {_cabeza(p)} Falló: {motivo} {que_hacer} o escribe: descartar {p.pedido_id}"
    if p.enlace and not es_audio:  # la linea lista para reenviar: con las que se piden solas el operador no la tiene a mano
        mensaje += f"\nPara reenviarlo, manda al bot:\n{p.enlace} {p.codigo} {p.deck_alias} {settings.CLIENT_SENTENCES}"
    return mensaje


def avisar_fallo(connect: Callable[[], AbstractContextManager[psycopg.Connection]], avisar: Callable[[str], None],
                 job: Job) -> None:
    """Avisa al operador en cuanto falla la transcripcion de una peticion (DF3-87), sin esperar al resumen."""
    if job.kind not in ("descargar", "adjunto"):
        return
    with connect() as conn:
        p = repo.pedido_del_trabajo(conn, job.job_id)
    if p is not None:
        avisar(_mensaje_de_fallo(p, job.error or "sin detalle"))


def crear_router(connect: Callable[[], AbstractContextManager[psycopg.Connection]]) -> APIRouter:
    router = APIRouter(prefix="/pedidos", dependencies=[Depends(require_api_key)])

    @router.post("", status_code=202)
    def crear(cuerpo: PedidoNuevo, request: Request) -> dict[str, Any]:
        """404 cliente que no existe; 409 `cliente_no_activo` o `pedido_repetido`; 422 enlace o mazo no validos; 503
        antivirus o base. Ningun error guarda nada."""
        try:
            nueva = crear_peticion(connect, request.app.state.store, request.app.state.worker, enlace=cuerpo.url,
                                   cliente=cuerpo.cliente, deck=cuerpo.deck, n_sentences=cuerpo.n_sentences,
                                   language=cuerpo.language)
        except antivirus.AntivirusError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except (links.LinkError, ValueError) as exc:
            raise HTTPException(status_code=422, detail={"motivo": "pedido_no_valido", "mensaje": str(exc)}) from exc
        except repo.ClienteNoExiste as exc:
            raise HTTPException(404, {"motivo": "cliente_no_existe", "mensaje": str(exc)}) from exc
        except repo.ClienteNoActivo as exc:
            raise HTTPException(409, {"motivo": "cliente_no_activo", "mensaje": str(exc)}) from exc
        except repo.PedidoRepetido as exc:
            raise HTTPException(409, {"motivo": "pedido_repetido", "mensaje": str(exc)}) from exc
        p, nuevo, delante, deck = nueva.pedido, nueva.job_id, nueva.delante, nueva.pedido.deck_alias

        mensaje = f"📥 Petición {p.pedido_id} de {_quien(p)}, mazo {_mazo(deck)}. Transcribiendo…"
        if delante:
            mensaje += " Todavía no le toca: te mando el .txt cuando haga falta."
        if p.periodo_vencido:
            mensaje += "\n⚠️ Ese cliente tiene el período vencido."
        return {"pedido_id": p.pedido_id, "codigo": p.codigo, "nombre": p.nombre, "deck": deck, "job_id": nuevo,
                "status_url": f"/jobs/{nuevo}", "en_turno": not delante, "pie": _pie(p), "mensaje": mensaje}

    @router.get("/turno")
    def en_turno(request: Request) -> dict[str, Any]:
        """Solo lectura. Salen las que les toca (ya transcritas) y las fallidas; las demas esperan."""
        store: JobStore = request.app.state.store
        with _base_o_503(), connect() as conn:
            pedidos = repo.pedidos_en_turno(conn, store.fallo)
            en_cola = repo.pedidos_en_cola(conn)
        # una descarga fallida se informa aunque todavia no le toque: el operador tiene que reenviar o descartar
        turno = {p.pedido_id for p in pedidos}
        for p in en_cola:
            job = store.get(p.trabajo)
            if p.pedido_id not in turno and (job is None or job.status == FAILED):
                pedidos.append(p)
        salida = []
        for p in pedidos:
            job = store.get(p.trabajo) if p.trabajo else None
            base = {"pedido_id": p.pedido_id, "codigo": p.codigo, "nombre": p.nombre, "deck": p.deck_alias,
                    "job_id": p.trabajo, "pie": _pie(p)}
            if job is None or job.status == FAILED:
                motivo = (job.error if job else None) or "no encuentro su trabajo"
                salida.append({**base, "estado": "fallido", "archivo": None, "mensaje": _mensaje_de_fallo(p, motivo)})
            elif job.status == SUCCEEDED:
                nombre = os.path.splitext(job.source_name or f"{p.codigo}__audio")[0]
                salida.append({**base, "estado": "listo", "archivo": f"{nombre}.txt", "mensaje": _cabeza(p)})
        return {"pedidos": salida}

    @router.post("/{numero}/entregado")
    def entregado(numero: Numero, request: Request) -> dict[str, Any]:
        store: JobStore = request.app.state.store
        try:
            with _base_o_503(), connect() as conn:
                fila = next((p for p in repo.pedidos_en_turno(conn, store.fallo) if p.pedido_id == numero), None)
                job = store.get(fila.trabajo) if fila and fila.trabajo else None
                titulo = os.path.splitext(job.source_name)[0] if job and job.source_name else None
                repo.marcar_pedido_entregado(conn, numero, titulo)
        except repo.PedidoNoExiste as exc:
            raise HTTPException(404, {"motivo": "pedido_no_existe", "mensaje": str(exc)}) from exc
        return {"pedido_id": numero}

    @router.post("/{numero}/descartar")
    def descartar(numero: Numero, request: Request) -> dict[str, Any]:
        try:
            with _base_o_503(), connect() as conn:
                p = repo.descartar_pedido(conn, numero)
        except repo.PedidoNoExiste as exc:
            raise HTTPException(404, {"motivo": "pedido_no_existe", "mensaje": str(exc)}) from exc
        store: JobStore = request.app.state.store
        if p.trabajo and store.get(p.trabajo) is not None:
            try:  # su transcripcion deja de estar pendiente
                store.update(p.trabajo, cargado=True)
            except (OSError, KeyError):
                log.warning("no pude marcar la transcripcion como usada")
        return {"pedido_id": p.pedido_id, "codigo": p.codigo, "mensaje": f"🗑️ Descarté la petición {p.pedido_id} de {_quien(p)}."}

    return router
