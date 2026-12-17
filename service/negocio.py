"""Endpoints del negocio que usan la base de datos (DF3-35). Todos piden X-API-Key.

    POST /clientes/{codigo}/lote   genera el siguiente lote del cliente (o devuelve el que ya esta generado sin
                                   enviar) y se asegura de que su .apkg tenga un trabajo `armar` (DF3-36): lo
                                   encola si el lote es nuevo o si el trabajo anterior fallo o se perdio. La
                                   respuesta trae `lote.job_id`; el avance se consulta en GET /jobs/{job_id}.
    POST /clientes/{codigo}/lotes/{numero_lote}/enviado
                                   marca ese lote como enviado (lo que hace `enviar <codigo> <lote>` al terminar).
                                   404 si no existe el cliente o el lote; 409 si ya se envio o si el periodo de
                                   pago esta vencido (el lote queda generado, esperando el pago).
"""
from __future__ import annotations

import dataclasses
import logging
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from typing import Annotated, Any

import psycopg
from fastapi import APIRouter, Depends, HTTPException, Path, Request

from service import pipeline, repo
from service.jobs import QUEUED, RUNNING, SUCCEEDED, JobStore
from service.security import require_api_key
from service.settings import ConfigError

log = logging.getLogger("anki.service")

CodigoCliente = Annotated[
    str, Path(pattern=r"^[A-Za-z0-9_-]{1,64}$", description="Codigo del cliente (sin importar mayusculas)")
]
NumeroLote = Annotated[int, Path(ge=1, le=100_000, description="Numero de lote del cliente (el de `enviar <codigo> <lote>`)")]


@contextmanager
def _base_o_503() -> Iterator[None]:
    """Falta configuracion o la base no responde: 503 sin detalles (ni contrasena ni host); el detalle va al registro."""
    try:
        yield
    except ConfigError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except psycopg.OperationalError as exc:
        log.warning("base de datos: %s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="La base de datos no responde.") from exc


def _lote_a_json(lote: repo.Lote) -> dict[str, Any]:
    datos = dataclasses.asdict(lote)
    datos.pop("cliente_id")  # id interno: afuera se usa el codigo
    return datos


class LoteNoArmable(Exception):
    """Las oraciones del lote o su mazo no sirven para armar el .apkg (por ejemplo, un alias de mazo que no existe)."""


def _apkg_vigente(store: JobStore, job_id: str | None) -> bool:
    """True si el .apkg de un lote ya esta en marcha o listo: el trabajo esta en cola, corriendo, o termino bien y su
    archivo sigue en disco. Un trabajo fallido, perdido (reinicio, carpeta borrada) o sin archivo no cuenta."""
    job = store.get(job_id) if job_id else None
    if job is None or job.kind != "armar":
        return False
    if job.status in (QUEUED, RUNNING):
        return True
    return job.status == SUCCEEDED and bool(job.result_file) and (store.job_dir(job.job_id) / job.result_file).is_file()


def _asegurar_apkg(conn: psycopg.Connection, store: JobStore, lote: repo.Lote, creados: list[str]) -> repo.Lote:
    """Si el lote no tiene un trabajo `armar` vigente, crea uno con sus oraciones y anota su job_id en la base.
    El trabajo se crea pero NO se encola: eso lo hace quien llama, despues de confirmar la base (DF3-36).
    `creados` recibe el job_id nuevo para poder borrarlo si la transaccion no se confirma."""
    if _apkg_vigente(store, lote.job_id):
        return lote
    try:
        deck, texto, n = pipeline.prepare_sentences(repo.armar_txt(conn, lote.entrega_id))
    except ValueError as exc:
        raise LoteNoArmable(str(exc)) from exc
    job = store.create("armar", deck=deck, n_sentences=n, client_ref=lote.codigo)
    creados.append(job.job_id)
    (store.job_dir(job.job_id) / "oraciones.txt").write_text(texto, encoding="utf-8")
    repo.guardar_job(conn, lote.entrega_id, job.job_id)
    return dataclasses.replace(lote, job_id=job.job_id)


def crear_router(connect: Callable[[], AbstractContextManager[psycopg.Connection]]) -> APIRouter:
    router = APIRouter(dependencies=[Depends(require_api_key)])

    @router.post("/clientes/{codigo}/lote")
    def siguiente_lote(codigo: CodigoCliente, request: Request) -> dict[str, Any]:
        """Siguiente lote del cliente. Si hoy no le toca ninguno responde 200 con `lote: null` y el `motivo`
        (`cliente_inactivo`, `periodo_vencido` o `sin_contenido`). Si ya habia un lote generado sin enviar,
        devuelve ese mismo (`ya_generado: true`). `vence_el` es el primer dia sin cobertura de pago.
        El lote trae `job_id`, el trabajo que arma su .apkg (DF3-36): si no tenia uno vigente se crea y se encola
        aqui. 409 `lote_no_armable` si sus oraciones o su mazo no sirven para armar el .apkg (no queda reservado nada)."""
        store: JobStore = request.app.state.store
        creados: list[str] = []
        try:
            try:
                with _base_o_503(), connect() as conn:
                    cliente_id = repo.id_por_codigo(conn, codigo)
                    lote = repo.siguiente_lote(conn, cliente_id)
                    if lote is not None:
                        lote = _asegurar_apkg(conn, store, lote, creados)
                    motivo = None if lote is not None else repo.motivo_sin_lote(conn, cliente_id)
                    vence = repo.vence_el(conn, cliente_id)
            except BaseException:  # la transaccion se deshizo: los trabajos creados no deben quedar sueltos
                for job_id in creados:
                    store.discard(job_id)
                raise
        except repo.ClienteNoExiste as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except LoteNoArmable as exc:
            raise HTTPException(status_code=409, detail={"motivo": "lote_no_armable", "mensaje": str(exc)}) from exc
        for job_id in creados:  # ya esta confirmado en la base: ahora si entra a la cola de la GPU
            request.app.state.worker.submit(job_id)
        return {
            "lote": _lote_a_json(lote) if lote is not None else None,
            "motivo": motivo,
            "vence_el": vence.isoformat() if vence is not None else None,
        }

    @router.post("/clientes/{codigo}/lotes/{numero_lote}/enviado")
    def lote_enviado(codigo: CodigoCliente, numero_lote: NumeroLote) -> dict[str, Any]:
        """Deja el lote como enviado (DF3-8) y, si cierra un contenido del cliente, lo da por completado.
        404: no existe el cliente o ese lote. 409 con `detail.motivo`: `lote_ya_enviado` o `periodo_vencido`
        (con `vence_el`): en ese caso no cambia nada y el lote queda esperando hasta que el cliente pague."""
        try:
            with _base_o_503(), connect() as conn:
                cliente_id = repo.id_por_codigo(conn, codigo)
                lote = repo.marcar_enviado(conn, codigo, numero_lote)
                vence = repo.vence_el(conn, cliente_id)
        except (repo.ClienteNoExiste, repo.LoteNoExiste) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except repo.LoteYaEnviado as exc:
            raise HTTPException(status_code=409, detail={"motivo": "lote_ya_enviado", "mensaje": str(exc)}) from exc
        except repo.PeriodoVencido as exc:
            detalle = {
                "motivo": "periodo_vencido",
                "mensaje": str(exc),
                "vence_el": exc.vence_el.isoformat() if exc.vence_el is not None else None,
            }
            raise HTTPException(status_code=409, detail=detalle) from exc
        return {"lote": _lote_a_json(lote), "vence_el": vence.isoformat() if vence is not None else None}

    return router
