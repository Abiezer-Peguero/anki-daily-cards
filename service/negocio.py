"""Endpoints del negocio que usan la base de datos (DF3-35). Todos piden X-API-Key.

    POST /clientes/{codigo}/lote   genera el siguiente lote del cliente (o devuelve el que ya esta generado sin
                                   enviar). Sin GPU y sin .apkg: solo reserva las oraciones en la base.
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
from fastapi import APIRouter, Depends, HTTPException, Path

from service import repo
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


def crear_router(connect: Callable[[], AbstractContextManager[psycopg.Connection]]) -> APIRouter:
    router = APIRouter(dependencies=[Depends(require_api_key)])

    @router.post("/clientes/{codigo}/lote")
    def siguiente_lote(codigo: CodigoCliente) -> dict[str, Any]:
        """Siguiente lote del cliente. Si hoy no le toca ninguno responde 200 con `lote: null` y el `motivo`
        (`cliente_inactivo`, `periodo_vencido` o `sin_contenido`). Si ya habia un lote generado sin enviar,
        devuelve ese mismo (`ya_generado: true`). `vence_el` es el primer dia sin cobertura de pago."""
        try:
            with _base_o_503(), connect() as conn:
                cliente_id = repo.id_por_codigo(conn, codigo)
                lote = repo.siguiente_lote(conn, cliente_id)
                motivo = None if lote is not None else repo.motivo_sin_lote(conn, cliente_id)
                vence = repo.vence_el(conn, cliente_id)
        except repo.ClienteNoExiste as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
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
