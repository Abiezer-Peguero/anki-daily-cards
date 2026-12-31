"""Endpoints del negocio que usan la base de datos (DF3-35). Todos piden X-API-Key.

    POST /clientes/{codigo}/lote   genera el siguiente lote del cliente (o devuelve el que ya esta generado sin
                                   enviar) y se asegura de que su .apkg tenga un trabajo `armar` (DF3-36): lo
                                   encola si el lote es nuevo o si el trabajo anterior fallo o se perdio. La
                                   respuesta trae `lote.job_id`; el avance se consulta en GET /jobs/{job_id}.
    GET  /avisos/contenido         viernes y sabado (DF3-75): a quien le falta contenido para su proximo envio; y
    POST /clientes/{codigo}/avisos/contenido/enviado   anota que ese aviso ya se mando.
    POST /lotes/hoy                el reparto diario (DF3-37): para cada cliente activo genera el lote del dia (o
                                   devuelve el que sigue sin enviar) con su .apkg en la cola. De lunes a sabado; el
                                   domingo no genera nada. A quien ya tiene el lote de hoy no le genera otro.
    POST /reparto/iniciar          reclama el reparto del dia (DF3-40): solo la primera llamada de un dia habil recibe
                                   `primera_vez: true` y esa hace el reparto. No genera lotes: solo anota el dia.
    POST /clientes/{codigo}/lotes/{numero_lote}/enviado
                                   marca ese lote como enviado (lo que hace `enviar <codigo> <lote>` al terminar).
                                   404 si no existe el cliente o el lote; 409 si ya se envio o si el periodo de
                                   pago esta vencido (el lote queda generado, esperando el pago).
    GET  /clientes/{codigo}/lotes/{numero_lote}/envio
                                   solo lectura (DF3-38): lo que n8n necesita para mandar el correo de ese lote
                                   (email, asunto, texto, job_id del .apkg). Mismos 404 y 409 que `enviado`, y 409
                                   `apkg_no_listo` si el .apkg todavia no esta terminado.
    POST /cargar                   `cargar <codigo>` o `cargar clase` (DF3-61): las oraciones de un .txt entran a la cola
                                   de ese cliente o quedan como contenido de clase. No usa la GPU. 404 si no existe
                                   el cliente; 409 `contenido_repetido`; 422 pie de foto u oraciones no validos.
    GET  /avisos/vencimiento       solo lectura (DF3-49): los avisos de vencimiento que toca mandar hoy (clientes activos
                                   a 3 dias o menos del fin de su periodo, prueba gratis o pagado, que aun no lo recibieron).
    POST /clientes/{codigo}/avisos/vencimiento/enviado
                                   registra que ese aviso ya se mando (n8n lo llama SOLO si el correo salio). Cuerpo:
                                   {"vence_el": "AAAA-MM-DD"}, el `vence_el` del aviso. 404 si no existe el cliente; 409
                                   `aviso_ya_enviado` o `aviso_no_vigente`.
"""
from __future__ import annotations

import dataclasses
import logging
import os
import re
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from datetime import date, timedelta
from decimal import Decimal
from typing import Annotated, Any

import psycopg
from fastapi import APIRouter, Depends, HTTPException, Path, Request
from pydantic import BaseModel, Field

from anki_pipeline import config
from service import pending, pipeline, repo
from service.jobs import QUEUED, RUNNING, SUCCEEDED, JobStore
from service.security import require_api_key
from service.settings import ConfigError

log = logging.getLogger("anki.service")

CodigoCliente = Annotated[
    str, Path(pattern=r"^[A-Za-z0-9_-]{1,64}$", description="Codigo del cliente (sin importar mayusculas)")
]
NumeroLote = Annotated[int, Path(ge=1, le=100_000, description="Numero de lote del cliente (el de `enviar <codigo> <lote>`)")]


class AvisoEnviado(BaseModel):
    """Cuerpo de POST .../avisos/vencimiento/enviado: el `vence_el` del aviso que se mando."""

    vence_el: date


class AvisoContenidoEnviado(BaseModel):
    """Cuerpo de POST .../avisos/contenido/enviado: la `semana` del aviso que se mando."""

    semana: date


class ClienteNuevo(BaseModel):
    """Cuerpo de POST /clientes. La cedula nunca se devuelve ni se repite en un error."""

    cedula: str
    email: str
    nombre: str
    lote: int = repo.POR_ENVIO
    codigo: str | None = None
    con_prueba: bool = True  # False = paga desde el primer dia, sin prueba gratis (DF3-57)


class CorreoABuscar(BaseModel):
    """Cuerpo de POST /clientes/por-correo: el correo de quien escribio al correo de soporte."""

    correo: str


class ClienteCambios(BaseModel):
    """Cuerpo de POST /clientes/cambios. `cliente` es el codigo o la cedula (nunca se devuelve ni se repite)."""

    cliente: str
    correo: str | None = None
    lote: int | None = None
    nombre: str | None = None


def _bienvenida_a_json(b: repo.Bienvenida) -> dict[str, Any]:
    return dataclasses.asdict(b)


class PagoNuevo(BaseModel):
    """Cuerpo de POST /pagos. `cliente` es el codigo o la cedula (11 digitos): nunca se devuelve ni se registra en logs."""

    cliente: str
    monto: Decimal
    fecha: date | None = None


class CargaNueva(BaseModel):
    """Cuerpo de POST /cargar: el pie de foto del .txt y su contenido."""

    pie: str = Field(max_length=1024)  # el tope de Telegram para un pie de foto
    oraciones: str = Field(max_length=2 * 1024 * 1024)
    archivo: str | None = None


_PIE_CARGAR = re.compile(r"\s*cargar\s+([A-Za-z0-9_-]{1,64})(?:\s+([0-9]{1,18}))?\s*", re.IGNORECASE)
_PIE_MAL = "El pie de foto debe ser «cargar <código>», «cargar <código> <número>» o «cargar clase»."
_AVISOS_DE_CARGA = {
    "cliente_inactivo": "Ese cliente está inactivo",
    "cliente_cancelado": "Ese cliente está cancelado",
    "cliente_bloqueado": "Ese cliente está bloqueado",
    "periodo_vencido": "Ese cliente tiene el período vencido",
}


def _cuantos(n: int, uno: str, varios: str) -> str:
    return f"{n} {uno if n == 1 else varios}"


def _mensaje_de_carga(carga: repo.Carga, mazo: str, repetidas: int) -> str:
    oraciones = _cuantos(carga.oraciones, "oración", "oraciones")
    if carga.codigo is None:
        texto = f"✅ Cargué {oraciones} como contenido de clase, mazo {mazo}. Lo reciben los clientes ya registrados, desde mañana."
    else:
        texto = f"✅ Cargué {oraciones} en la cola de {carga.nombre} ({carga.codigo}), mazo {mazo}. "
        envios, sobran = divmod(carga.del_mazo, carga.por_lote)
        if not envios:
            texto += f"Tiene {carga.del_mazo} de {carga.por_lote} en ese mazo: faltan {carga.por_lote - sobran}."
        else:
            texto += (f"Tiene {carga.del_mazo} en ese mazo: {_cuantos(envios, 'envío', 'envíos')} de {carga.por_lote}"
                      + (f" y sobran {sobran}." if sobran else "."))
        if carga.mazo_antes:
            texto += f" Antes va el mazo {carga.mazo_antes}."
    if repetidas:
        texto += f" Omití {_cuantos(repetidas, 'línea repetida', 'líneas repetidas')}."
    if carga.pedido_id is not None:
        texto += f" Cerré la petición {carga.pedido_id}."
    if carga.abierta is not None:
        texto += (f"\n⚠️ La petición {carga.abierta} sigue abierta y frena las siguientes. Si este .txt era de ella, "
                  f"escribe: descartar {carga.abierta}")
    if carga.aviso:
        texto += f"\n⚠️ {_AVISOS_DE_CARGA[carga.aviso]}: hoy no recibiría envíos."
    if carga.sale_hoy:
        texto += "\n📬 Ya completa el envío de esta semana y aún no le ha salido: escribe hoy para mandarlo."
    return texto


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
    datos["mazo"] = config.DECKS.get(lote.deck_alias, lote.deck_alias)  # nombre visible, para el resumen del bot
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


def _estado_apkg(store: JobStore, job_id: str | None) -> str:
    """`listo` si el .apkg del lote esta terminado y su archivo sigue en disco; si no, por que no: `sin_trabajo`,
    `sin_archivo` o el estado del trabajo (queued, running, failed)."""
    job = store.get(job_id) if job_id else None
    if job is None or job.kind != "armar":
        return "sin_trabajo"
    if job.status != SUCCEEDED:
        return job.status
    if job.result_file and (store.job_dir(job.job_id) / job.result_file).is_file():
        return "listo"
    return "sin_archivo"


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


DOMINGO = 6  # date.weekday(): el plan es de lunes a sabado (DF3-37)


def _pedir_lote(
    connect: Callable[[], AbstractContextManager[psycopg.Connection]], store: JobStore, worker: Any, *,
    cliente_id: int | None = None, codigo: str | None = None, hoy: date | None = None, reparto: bool = False,
    clase: bool = False,
) -> tuple[repo.Lote | None, str | None, date | None]:
    """El lote del cliente, con su trabajo `armar` asegurado, en UNA transaccion. Devuelve (lote, motivo, vence_el).

    El trabajo se encola solo despues de confirmar la base; si algo falla se descartan los trabajos creados y no
    queda nada reservado. Lanza ClienteNoExiste o LoteNoArmable (y los errores de la base, que traduce quien llama).
    """
    creados: list[str] = []
    try:
        with connect() as conn:
            if cliente_id is None:
                cliente_id = repo.id_por_codigo(conn, codigo or "")
            lote = repo.siguiente_lote(conn, cliente_id, hoy=hoy, reparto=reparto, clase=clase, fallido=store.fallo)
            if lote is not None:
                lote = _asegurar_apkg(conn, store, lote, creados)
            motivo = None if lote is not None else repo.motivo_sin_lote(conn, cliente_id, hoy=hoy, reparto=reparto)
            vence = repo.vence_el(conn, cliente_id)
    except BaseException:  # la transaccion se deshizo: los trabajos creados no deben quedar sueltos
        for job_id in creados:
            store.discard(job_id)
        raise
    for job_id in creados:  # ya esta confirmado en la base: ahora si entra a la cola de la GPU
        worker.submit(job_id)
    return lote, motivo, vence


def crear_router(connect: Callable[[], AbstractContextManager[psycopg.Connection]]) -> APIRouter:
    router = APIRouter(dependencies=[Depends(require_api_key)])

    @router.post("/clientes/{codigo}/lote")
    def siguiente_lote(codigo: CodigoCliente, request: Request) -> dict[str, Any]:
        """Siguiente envio del cliente, a mano (sin la regla de uno por semana): el semanal si alcanza, y si no, el contenido de
        clase pendiente. Si no hay ninguno responde 200 con `lote: null` y el `motivo` (`cliente_inactivo`,
        `periodo_vencido`, `faltan_oraciones` o `sin_contenido`). Si ya habia uno generado sin enviar,
        devuelve ese mismo (`ya_generado: true`). `vence_el` es el primer dia sin cobertura de pago.
        El lote trae `job_id`, el trabajo que arma su .apkg (DF3-36): si no tenia uno vigente se crea y se encola
        aqui. 409 `lote_no_armable` si sus oraciones o su mazo no sirven para armar el .apkg (no queda reservado nada)."""
        try:
            with _base_o_503():
                lote, motivo, vence = _pedir_lote(
                    connect, request.app.state.store, request.app.state.worker, codigo=codigo)
                if lote is None:
                    de_clase, _, _ = _pedir_lote(
                        connect, request.app.state.store, request.app.state.worker, codigo=codigo, clase=True)
                    if de_clase is not None:
                        lote, motivo = de_clase, None
        except repo.ClienteNoExiste as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except LoteNoArmable as exc:
            raise HTTPException(status_code=409, detail={"motivo": "lote_no_armable", "mensaje": str(exc)}) from exc
        return {
            "lote": _lote_a_json(lote) if lote is not None else None,
            "motivo": motivo,
            "vence_el": vence.isoformat() if vence is not None else None,
        }

    @router.post("/clientes")
    def registrar_cliente(cuerpo: ClienteNuevo) -> dict[str, Any]:
        """Registra a una persona NUEVA (P39 paso 2): plan unico y 14 dias de prueba (o sin prueba con `con_prueba: false`, para
        quien paga desde el primer dia: `prueba_hasta` queda null). El codigo sale del primer nombre salvo que se indique. 200 con `codigo`, `nombre`, `email`, `oraciones_por_lote`, `prueba_hasta` y `bienvenida`
        (el correo que n8n manda: `email`, `asunto`, `texto`, `soporte`). 409 con `detail.campo` si la cedula, el correo o el
        codigo ya los tiene otro cliente; 422 con `detail.campo` si algun dato no sirve; 503 sin CEDULA_HMAC_KEY.
        Ningun error repite la cedula ni el correo."""
        try:
            with _base_o_503(), connect() as conn:
                c = repo.registrar_cliente(
                    conn, cedula=cuerpo.cedula, email=cuerpo.email, nombre=cuerpo.nombre, lote=cuerpo.lote, codigo=cuerpo.codigo,
                    con_prueba=cuerpo.con_prueba)
        except repo.RegistroError as exc:
            raise HTTPException(status_code=409 if exc.duplicado else 422, detail={
                "motivo": "dato_repetido" if exc.duplicado else "dato_no_valido", "campo": exc.campo, "mensaje": str(exc)}) from exc
        return {
            "cliente_id": c.cliente_id, "codigo": c.codigo, "nombre": c.nombre, "email": c.email,
            "oraciones_por_lote": c.oraciones_por_lote,
            "prueba_hasta": c.prueba_hasta.isoformat() if c.prueba_hasta is not None else None,
            "bienvenida": _bienvenida_a_json(c.bienvenida),
        }

    @router.post("/clientes/por-correo")
    def cliente_por_correo(cuerpo: CorreoABuscar) -> dict[str, Any]:
        """Busca al cliente que tiene ese correo (DF3-59), para que el aviso del correo de soporte diga su nombre REAL y su codigo.
        Siempre 200: `encontrado` (true o false) y, si lo hay, `codigo`, `nombre` y `precio_mensual` (el monto de su pago normal).
        Solo lectura; nunca devuelve la cedula."""
        with _base_o_503(), connect() as conn:
            hallado = repo.cliente_por_correo(conn, cuerpo.correo)
        if hallado is None:
            return {"encontrado": False}
        codigo, nombre, precio = hallado
        return {"encontrado": True, "codigo": codigo, "nombre": nombre, "precio_mensual": str(precio)}

    @router.post("/clientes/cambios")
    def cambiar_cliente(cuerpo: ClienteCambios) -> dict[str, Any]:
        """Cambia el correo, el lote o el nombre de un cliente (P39): `cliente` = codigo o cedula y solo se da lo que cambia.
        200 con `codigo`, `nombre`, `por_cedula` (n8n borra el mensaje si fue por cedula), `cambios` (campo -> `antes` y
        `despues`; vacio si ya tenia esos datos) y `bienvenida` (solo si cambio el correo: n8n la manda al correo nuevo).
        404 si no existe el cliente; 409 `dato_repetido` (el correo ya es de otro); 422 `dato_no_valido`.
        Ningun error repite la cedula ni el correo."""
        try:
            with _base_o_503(), connect() as conn:
                c = repo.cambiar_cliente(conn, cuerpo.cliente, correo=cuerpo.correo, lote=cuerpo.lote, nombre=cuerpo.nombre)
        except repo.ClienteNoExiste as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except repo.RegistroError as exc:
            raise HTTPException(status_code=409 if exc.duplicado else 422, detail={
                "motivo": "dato_repetido" if exc.duplicado else "dato_no_valido", "campo": exc.campo, "mensaje": str(exc)}) from exc
        return {
            "codigo": c.codigo, "nombre": c.nombre, "por_cedula": c.por_cedula, "cambios": c.cambios,
            "bienvenida": _bienvenida_a_json(c.bienvenida) if c.bienvenida is not None else None,
        }

    def _cambiar_estado(accion: Callable[[psycopg.Connection, str], repo.CambioDeEstado], codigo: str) -> repo.CambioDeEstado:
        try:
            with _base_o_503(), connect() as conn:
                return accion(conn, codigo)
        except repo.ClienteNoExiste as exc:
            raise HTTPException(status_code=404, detail={
                "motivo": "cliente_no_existe",
                "mensaje": f"No encontré ningún cliente con el código {codigo.lower()}. No cambié nada."}) from exc
        except repo.ClienteBloqueado as exc:
            raise HTTPException(status_code=409, detail={
                "motivo": "cliente_bloqueado", "mensaje": f"{exc} No cambié nada."}) from exc

    @router.post("/clientes/{codigo}/baja")
    def baja(codigo: CodigoCliente, request: Request) -> dict[str, Any]:
        """`baja <codigo>` (DF3-82): responde `codigo`, `cambio` y `mensaje` (el texto para el operador).
        404 no existe; 409 `cliente_bloqueado`."""
        c = _cambiar_estado(repo.dar_de_baja, codigo)
        for trabajo in c.trabajos:
            request.app.state.store.borrar_audio(trabajo)
        quien = f"{c.nombre} ({c.codigo})"
        mensaje = (f"✅ Di de baja a {quien}. No recibirá más tarjetas ni avisos, y no se le escribe nada.\n"
                   f"Peticiones sin procesar descartadas: {c.descartadas}.\n"
                   f"Oraciones guardadas sin enviar: {c.guardadas}.\n"
                   f"Para deshacer, escribe: reactivar {c.codigo}") if c.cambio else \
            f"{quien} ya estaba de baja. No cambié nada."
        return {"codigo": c.codigo, "cambio": c.cambio, "mensaje": mensaje}

    @router.post("/clientes/{codigo}/reactivar")
    def reactivar(codigo: CodigoCliente) -> dict[str, Any]:
        """`reactivar <codigo>` (DF3-82): como `baja`, al reves."""
        c = _cambiar_estado(repo.reactivar, codigo)
        quien = f"{c.nombre} ({c.codigo})"
        if not c.cambio:
            mensaje = f"{quien} ya está activo. No cambié nada."
        else:
            periodo = (f"Su período cubre hasta el {(c.vence_el - timedelta(days=1)).isoformat()}." if c.cubierto
                       else "No tiene período vigente: no recibirá nada hasta que registres su pago.")
            mensaje = f"✅ Reactivé a {quien}. {periodo}\nLo que se descartó con la baja no vuelve."
        return {"codigo": c.codigo, "cambio": c.cambio, "mensaje": mensaje}

    @router.get("/clientes/{codigo}/bienvenida")
    def bienvenida(codigo: CodigoCliente) -> dict[str, Any]:
        """El correo de bienvenida de un cliente que ya existe (para reenviarlo), sin cambiar nada: `codigo`, `nombre`,
        `email`, `asunto`, `texto` y `soporte` (la version sin prueba si el cliente paga desde el primer dia). 404 si no existe."""
        try:
            with _base_o_503(), connect() as conn:
                b = repo.bienvenida_de(conn, codigo)
        except repo.ClienteNoExiste as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return _bienvenida_a_json(b)

    @router.post("/cargar")
    def cargar(cuerpo: CargaNueva, request: Request) -> dict[str, Any]:
        """`cargar <codigo>` o `cargar clase` (DF3-61): deja las oraciones del .txt en la cola, sin usar la GPU.
        200 con `mensaje` (lo que el bot le dice al operador) y las cifras de la carga. 404 cliente que no existe;
        409 `contenido_repetido`; 422 pie de foto u oraciones no validos. Ningun error guarda nada ni repite el pie."""
        pie = _PIE_CARGAR.fullmatch(cuerpo.pie)
        if pie is None:
            raise HTTPException(status_code=422, detail={"motivo": "pie_no_valido", "mensaje": _PIE_MAL})
        destino = pie.group(1).lower()
        codigo = None if destino == repo.CODIGO_DE_CLASE else destino
        numero = int(pie.group(2)) if pie.group(2) else None
        if numero is not None and codigo is None:
            raise HTTPException(status_code=422, detail={"motivo": "pie_no_valido", "mensaje": _PIE_MAL})
        try:
            mazo, _limpio, pares, avisos = pipeline.parse_deck_sentences(cuerpo.oraciones)
            nombre = pending.clean_name(cuerpo.archivo)
            titulo = os.path.splitext(nombre)[0].strip() if nombre else ""
            with _base_o_503(), connect() as conn:
                carga = repo.cargar_contenido(
                    conn, codigo=codigo, titulo=titulo or "oraciones", deck_alias=mazo,
                    pares=[(p.english, p.spanish) for p in pares], pedido=numero, fallido=request.app.state.store.fallo)
        except repo.PedidoNoExiste as exc:
            raise HTTPException(status_code=404, detail={"motivo": "pedido_no_existe", "mensaje": str(exc)}) from exc
        except repo.ClienteNoExiste as exc:
            raise HTTPException(status_code=404, detail={"motivo": "cliente_no_existe", "mensaje": str(exc)}) from exc
        except repo.ContenidoRepetido as exc:
            raise HTTPException(status_code=409, detail={"motivo": "contenido_repetido", "mensaje": str(exc)}) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail={"motivo": "oraciones_no_validas", "mensaje": str(exc)}) from exc

        # Ya esta confirmado en la base: la transcripcion de la que salio deja de estar pendiente (DF3-62).
        store: JobStore = request.app.state.store
        # Con numero se sabe exactamente cual es; sin numero se busca por el nombre del archivo.
        usada = carga.trabajo if carga.trabajo else pending.transcripcion_cargada(cuerpo.archivo, codigo, store.all_jobs())
        if usada is not None:
            try:
                store.update(usada, cargado=True)
                store.borrar_audio(usada)  # una fallida llenada a mano ya no necesita su audio
            except (OSError, KeyError):
                log.warning("no pude marcar la transcripcion como usada")
                usada = None
        datos = dataclasses.asdict(carga)
        datos.pop("contenido_id")  # id interno
        datos.pop("trabajo")
        return {**datos, "mazo": mazo, "repetidas": len(avisos), "transcripcion_usada": usada is not None,
                "mensaje": _mensaje_de_carga(carga, mazo, len(avisos))}

    @router.post("/pagos")
    def registrar_pago(cuerpo: PagoNuevo) -> dict[str, Any]:
        """Registra un pago (P39): `cliente` = codigo o cedula, `monto` en pesos y `fecha` opcional (por defecto hoy).
        200 con lo registrado: `pago_id`, `codigo`, `nombre`, `monto`, `fecha`, `por_cedula` (n8n borra el mensaje si
        fue por cedula), `estado_antes`/`estado_despues` (un cliente inactivo o cancelado se reactiva; un bloqueado no),
        `precio_mensual`, `meses` (0 si el pago no llega al precio), `cubre_mes`, `vence_el`, `cubierto_hasta` y `confirmacion` (el correo
        «Recibimos tu pago» que n8n manda al cliente: `email`, `asunto`, `texto`, `soporte`; null si el pago no cubre un mes o el cliente
        sigue bloqueado, DF3-60).
        404 si no existe el cliente; 409 `pago_duplicado` (mismo cliente, monto y dia); 422 monto o fecha no validos.
        Ningun error repite la cedula."""
        try:
            with _base_o_503(), connect() as conn:
                p = repo.registrar_pago(conn, cuerpo.cliente, cuerpo.monto, cuerpo.fecha)
        except repo.ClienteNoExiste as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except repo.PagoInvalido as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except repo.PagoDuplicado as exc:
            raise HTTPException(status_code=409, detail={
                "motivo": "pago_duplicado", "mensaje": str(exc), "pago_id": exc.pago_id, "codigo": exc.codigo,
                "nombre": exc.nombre, "monto": str(exc.monto), "fecha": exc.dia.isoformat()}) from exc
        return {
            "pago_id": p.pago_id, "codigo": p.codigo, "nombre": p.nombre, "monto": str(p.monto), "fecha": p.dia.isoformat(),
            "por_cedula": p.por_cedula, "estado_antes": p.estado_antes, "estado_despues": p.estado_despues,
            "precio_mensual": str(p.precio_mensual), "meses": p.meses, "cubre_mes": p.meses >= 1,
            "vence_el": p.vence_el.isoformat() if p.vence_el is not None else None,
            "cubierto_hasta": (p.vence_el - timedelta(days=1)).isoformat() if p.vence_el is not None else None,
            "confirmacion": dataclasses.asdict(p.confirmacion) if p.confirmacion is not None else None,
        }

    @router.post("/lotes/hoy")
    def lotes_de_hoy(request: Request) -> dict[str, Any]:
        """El reparto del dia (DF3-37, DF3-75): a cada cliente activo le genera, si toca, el contenido de clase cargado antes
        de hoy y su envio semanal (60 oraciones exactas de un mazo; como mucho uno por semana), y encola sus .apkg. Lo que
        siga sin enviar vuelve a salir (`ya_generado: true`). Cada envio va en su propia transaccion: si uno no se puede
        armar, los demas siguen. Domingo (hora del negocio): `dia_habil: false` y nada generado. Repetirlo es seguro.
        `lotes`: cada envio con su `vence_el` (un cliente puede salir dos veces: clase y semanal). `sin_lote`: los que no
        reciben nada hoy: `codigo`, `motivo` (`periodo_vencido`, `sin_contenido`, `faltan_oraciones`,
        `ya_tiene_el_de_esta_semana`, `lote_no_armable` con su `mensaje`) y `vence_el`."""
        lotes: list[dict[str, Any]] = []
        sin_lote: list[dict[str, Any]] = []
        with _base_o_503():
            with connect() as conn:
                dia = repo.hoy(conn)
                activos = repo.activos_con_codigo(conn)
            if dia.weekday() == DOMINGO:
                return {"fecha": dia.isoformat(), "dia_habil": False, "lotes": [], "sin_lote": []}
            for cliente_id, codigo in activos:
                propios: list[dict[str, Any]] = []
                sin: dict[str, Any] | None = None
                for clase in (True, False):
                    try:
                        lote, motivo, vence = _pedir_lote(
                            connect, request.app.state.store, request.app.state.worker,
                            cliente_id=cliente_id, hoy=dia, reparto=True, clase=clase)
                    except LoteNoArmable as exc:
                        sin = {"codigo": codigo, "motivo": "lote_no_armable", "mensaje": str(exc), "vence_el": None}
                        continue
                    vence_el = vence.isoformat() if vence is not None else None
                    if lote is not None:
                        propios.append({**_lote_a_json(lote), "vence_el": vence_el})
                    elif not clase:
                        sin = {"codigo": codigo, "motivo": motivo, "vence_el": vence_el}
                lotes += propios
                if sin is not None and (not propios or sin["motivo"] == "lote_no_armable"):
                    sin_lote.append(sin)
        return {"fecha": dia.isoformat(), "dia_habil": True, "lotes": lotes, "sin_lote": sin_lote}

    @router.get("/avisos/contenido")
    def avisos_de_contenido(request: Request) -> dict[str, Any]:
        """Viernes y sabado (DF3-75): a quien le falta contenido para su proximo envio. Solo lectura. Cada aviso trae
        `operador` (el texto para el operador) y, si al cliente hay que escribirle (no le quedan enlaces por procesar),
        `correo` con `email`, `asunto`, `texto` y `soporte`; si no, `correo: null`."""
        with _base_o_503(), connect() as conn:
            avisos = repo.avisos_de_contenido(conn, config.DECKS, fallido=request.app.state.store.fallo)
        return {"avisos": [{
            "codigo": a.codigo, "nombre": a.nombre, "semana": a.semana.isoformat(),
            "operador": f"{a.nombre} ({a.codigo}): " + "; ".join(a.detalle)
                        + ("" if a.email else ". Tiene enlaces por procesar: no le escribo."),
            "correo": {"email": a.email, "asunto": a.asunto, "texto": a.texto, "soporte": a.soporte} if a.email else None,
        } for a in avisos]}

    @router.post("/clientes/{codigo}/avisos/contenido/enviado")
    def aviso_de_contenido_enviado(codigo: CodigoCliente, cuerpo: AvisoContenidoEnviado) -> dict[str, Any]:
        """Anota que el aviso de esa semana ya se mando. 404 si no existe el cliente; 409 `aviso_ya_enviado`."""
        try:
            with _base_o_503(), connect() as conn:
                repo.marcar_aviso_contenido(conn, codigo, cuerpo.semana)
        except repo.ClienteNoExiste as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except repo.AvisoYaEnviado as exc:
            raise HTTPException(status_code=409, detail={"motivo": "aviso_ya_enviado", "mensaje": str(exc)}) from exc
        return {"codigo": codigo.lower(), "semana": cuerpo.semana.isoformat()}

    @router.post("/reparto/iniciar")
    def iniciar_reparto() -> dict[str, Any]:
        """Reclama el reparto del dia (DF3-40) para n8n. Responde `fecha` (hora del negocio), `dia_habil` y
        `primera_vez`: solo la PRIMERA llamada de un dia habil recibe `primera_vez: true`; esa llamada es la que hace
        el reparto (POST /lotes/hoy). El domingo `dia_habil` es false y no se anota nada. Esta llamada solo anota el
        dia: no genera lotes. Si el reparto falla despues de reclamarlo, se rehace a mano con el comando `hoy`."""
        with _base_o_503(), connect() as conn:
            dia = repo.hoy(conn)
            habil = dia.weekday() != DOMINGO
            primera_vez = habil and repo.marcar_reparto(conn, dia)
        return {"fecha": dia.isoformat(), "dia_habil": habil, "primera_vez": primera_vez}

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

    @router.get("/clientes/{codigo}/lotes/{numero_lote}/envio")
    def envio_del_lote(codigo: CodigoCliente, numero_lote: NumeroLote, request: Request) -> dict[str, Any]:
        """Datos del correo de un lote (DF3-38), sin cambiar nada: `email`, `nombre`, `asunto`, `texto`,
        `nombre_archivo` y `job_id` (el .apkg se baja de GET /jobs/{job_id}/result). n8n manda el correo y SOLO si
        salio llama a POST .../enviado. `soporte` es el correo de soporte (DF3-52, o null): ya va en la ultima linea del
        `texto` y n8n lo usa de Reply-To. 404: no existe el cliente o el lote. 409 con `detail.motivo`:
        `lote_ya_enviado`, `periodo_vencido` (con `vence_el`) o `apkg_no_listo` (con `estado`)."""
        try:
            with _base_o_503(), connect() as conn:
                datos = repo.preparar_envio(conn, codigo, numero_lote, nombres=config.DECKS)
                vence = repo.vence_el(conn, repo.id_por_codigo(conn, codigo))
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
        lote = datos.lote
        estado = _estado_apkg(request.app.state.store, lote.job_id)
        if estado != "listo":
            raise HTTPException(status_code=409, detail={
                "motivo": "apkg_no_listo", "estado": estado,
                "mensaje": "El .apkg de ese lote todavia no esta listo. Pidelo con POST /clientes/{codigo}/lote."})
        return {
            "codigo": lote.codigo, "nombre": lote.nombre, "email": datos.email, "numero_lote": lote.numero_lote,
            "asunto": datos.asunto, "texto": datos.texto, "job_id": lote.job_id,
            "nombre_archivo": f"{lote.codigo}_lote{lote.numero_lote}.apkg", "cierra_contenido": lote.cierra_contenido,
            "vence_el": vence.isoformat() if vence is not None else None, "soporte": datos.soporte,
        }

    @router.get("/avisos/vencimiento")
    def avisos_de_vencimiento() -> dict[str, Any]:
        """Avisos de vencimiento que toca mandar hoy (DF3-49), sin cambiar nada: cada uno trae `codigo`, `nombre`, `email`,
        `tipo` (`prueba` o `pago`), `vence_el` (primer dia sin cobertura), `cubierto_hasta`, `asunto` y `texto` ya con
        el nombre, la fecha y los datos de pago, mas `soporte` (DF3-52: correo de soporte o null; ya va al final del texto y
        n8n lo usa de Reply-To). n8n manda el correo y SOLO si salio llama a POST .../enviado."""
        with _base_o_503(), connect() as conn:
            dia = repo.hoy(conn)
            avisos = repo.avisos_de_vencimiento(conn, dia)
        return {
            "fecha": dia.isoformat(),
            "avisos": [
                {**dataclasses.asdict(a), "vence_el": a.vence_el.isoformat(), "cubierto_hasta": a.cubierto_hasta.isoformat()}
                for a in avisos
            ],
        }

    @router.post("/clientes/{codigo}/avisos/vencimiento/enviado")
    def aviso_enviado(codigo: CodigoCliente, cuerpo: AvisoEnviado) -> dict[str, Any]:
        """Registra que el aviso de vencimiento de ese periodo ya se mando (DF3-49). 404: no existe el cliente. 409 con
        `detail.motivo`: `aviso_ya_enviado` o `aviso_no_vigente` (no cambia nada)."""
        try:
            with _base_o_503(), connect() as conn:
                tipo = repo.marcar_aviso(conn, codigo, cuerpo.vence_el, repo.hoy(conn))
        except repo.ClienteNoExiste as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except repo.AvisoYaEnviado as exc:
            raise HTTPException(status_code=409, detail={"motivo": "aviso_ya_enviado", "mensaje": str(exc)}) from exc
        except repo.AvisoNoVigente as exc:
            raise HTTPException(status_code=409, detail={"motivo": "aviso_no_vigente", "mensaje": str(exc)}) from exc
        return {"codigo": codigo.strip().lower(), "tipo": tipo, "vence_el": cuerpo.vence_el.isoformat()}

    return router
