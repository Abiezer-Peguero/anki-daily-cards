"""Servicio local del negocio (FastAPI). n8n lo llama por HTTP.

Arrancar (desde la raiz del proyecto):
    uv run uvicorn service.main:app --host 127.0.0.1 --port 8000
Documentacion interactiva: http://127.0.0.1:8000/docs
Con BACKUP_PASSPHRASE en .env, ademas respalda la base sola cuando termina de procesar (ver service/respaldo.py).

Endpoints:
    GET  /health                 abierto, no toca la GPU
    GET  /db/health              (X-API-Key) comprueba que el servicio llega a Postgres: version y numero de tablas
    POST /clientes/{codigo}/lote (X-API-Key) genera el siguiente lote del cliente (ver service/negocio.py)
    POST /lotes/hoy              (X-API-Key) reparto diario: el lote del dia de cada cliente activo (ver service/negocio.py)
    POST /clientes/{codigo}/lotes/{numero_lote}/enviado (X-API-Key) marca el lote como enviado (ver service/negocio.py)
    GET  /clientes/{codigo}/lotes/{numero_lote}/envio (X-API-Key) lo que n8n necesita para mandar el correo del lote (ver service/negocio.py)
    POST /contenido/correo       (X-API-Key) que hacer con un correo de un cliente al buzon del negocio (ver service/contenido.py)
    POST /cargar                 (X-API-Key) pone en la cola las oraciones de un .txt con pie `cargar ...` (ver service/negocio.py)
    POST /clientes/{codigo}/baja y /reactivar (X-API-Key) da de baja o reactiva a un cliente (ver service/negocio.py)
    GET  /avisos/vencimiento     (X-API-Key) avisos de vencimiento que toca mandar hoy (ver service/negocio.py)
    POST /clientes/{codigo}/avisos/vencimiento/enviado (X-API-Key) registra que ese aviso ya se mando (ver service/negocio.py)
    POST /jobs/armar             (X-API-Key) oraciones -> audios -> mazo .apkg. Responde 202 + job_id
    POST /jobs/transcribir       (X-API-Key) sube un audio/video (multipart, campo 'file') -> transcripcion .txt
    POST /jobs/transcribir-inbox (X-API-Key) pide por NOMBRE un audio que ya esta en INBOX_DIR -> transcripcion .txt
    POST /jobs/descargar         (X-API-Key) descarga el audio de un enlace https y lo transcribe, en un solo trabajo
    GET  /jobs/{job_id}/prompt   (X-API-Key) el prompt de arranque listo (plantilla + mazo + cantidad + transcripcion) de una transcripcion
    POST /telegram/recibir       (X-API-Key) siguiente mensaje del operador por Telegram, de texto o un documento .txt
                                 (lo confirma al entregarlo; a un documento le agrega de quien es: `match`)
    GET  /jobs/pendientes        (X-API-Key) transcripciones terminadas que esperan su archivo de oraciones
    GET  /jobs/{job_id}          (X-API-Key) estado del trabajo
    GET  /jobs/{job_id}/result   (X-API-Key) descarga el resultado (.apkg o .txt) cuando el trabajo termino bien;
                                 el .apkg se llama <cliente>_<mazo>.apkg (o <mazo>.apkg sin cliente)
"""
from __future__ import annotations

import dataclasses
import logging
import re
import shutil
from contextlib import AbstractContextManager, asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

import psycopg
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field, field_validator
from starlette.datastructures import UploadFile

from anki_pipeline.decks import resolve_deck
from anki_pipeline.prompt import build_prompt
from service import (
    antivirus,
    contenido,
    db,
    inbox,
    links,
    negocio,
    pedidos,
    pending,
    pipeline,
    respaldo,
    settings,
    telegram,
)
from service.jobs import FAILED, QUEUED, RUNNING, SUCCEEDED, Job, JobStore
from service.security import require_api_key
from service.settings import ConfigError
from service.worker import Runner, Worker


_CLIENT_REF_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_LANGUAGE_RE = re.compile(r"^(auto|[a-z]{2,3})$")

# Que se descarga y con que nombre, segun el tipo de trabajo. El .apkg se nombra aparte (ver `_apkg_name`).
RESULT_INFO = {
    "armar": ("application/octet-stream", "mazo_{id}.apkg"),
    "transcribir": ("text/plain; charset=utf-8", "transcripcion_{id}.txt"),
    "descargar": ("text/plain; charset=utf-8", "transcripcion_{id}.txt"),
    "adjunto": ("text/plain; charset=utf-8", "transcripcion_{id}.txt"),
}

_UNSAFE_NAME_CHARS = re.compile(r"[^A-Za-z0-9_-]")


def _apkg_name(job: Job) -> str:
    """Nombre con el que se descarga el mazo (D5b-1): `<cliente>_<mazo>.apkg`, o `<mazo>.apkg` si no hay cliente.

    Sin mazo guardado (trabajos viejos) queda `mazo_<job_id>.apkg`. Se limpian los caracteres raros por si acaso.
    """
    deck = _UNSAFE_NAME_CHARS.sub("_", (job.deck or "").strip())
    if not deck:
        return f"mazo_{job.job_id}.apkg"
    client = _UNSAFE_NAME_CHARS.sub("_", (job.client_ref or "").strip())
    return f"{client}_{deck}.apkg" if client else f"{deck}.apkg"


class ArmarRequest(BaseModel):
    sentences: str = Field(min_length=1, max_length=settings.MAX_CHARS,
                           description="Una oracion por linea:  ingles | espanol")
    deck: str | None = Field(default=None, max_length=40,
                             description="Alias del mazo (ver config.DECKS). Si no llega se toma de la linea "
                                         "'@deck: alias' de las oraciones; si llegan los dos deben coincidir")
    client_ref: str | None = Field(default=None, max_length=64, pattern=r"^[A-Za-z0-9_-]+$",
                                   description="Referencia opcional (ej. id del alumno) que se devuelve tal cual")
    source_job: str | None = Field(default=None, pattern=r"^job_[0-9a-f]{12}$",
                                   description="Opcional: job_id de la transcripcion de la que salen estas oraciones "
                                               "(la que devolvio `match.source_job`). Con eso deja de estar pendiente")


_DECK_DESC = ("Opcional: alias del mazo para el que se van a preparar las oraciones (ver config.DECKS). Se valida al pedir el "
              f"trabajo y se usa en el prompt de arranque (por defecto '{settings.DEFAULT_DECK}')")
_COUNT_DESC = ("Opcional: cuantas oraciones pedir en el prompt de arranque (por defecto "
               f"{settings.CLIENT_SENTENCES} si el trabajo tiene cliente y {settings.DEFAULT_SENTENCES} si no)")


def _deck_alias(deck: str | None) -> str | None:
    """Alias del mazo en minusculas, o 422 con la lista de mazos validos (antes de gastar GPU en transcribir)."""
    if deck is None or not deck.strip():
        return None
    try:
        return resolve_deck(deck)[0]
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


class TranscribirInboxRequest(BaseModel):
    file_name: str = Field(min_length=1, max_length=settings.MAX_FILE_NAME_CHARS,
                           description="Nombre EXACTO del audio dentro de la carpeta de entrada (solo el nombre, sin ruta)")
    language: str = Field(default="en", description="en, es... o auto")
    client_ref: str | None = Field(default=None, max_length=64, pattern=r"^[A-Za-z0-9_-]+$",
                                   description="Referencia opcional (ej. id del alumno) que se devuelve tal cual")
    deck: str | None = Field(default=None, max_length=40, description=_DECK_DESC)
    n_sentences: int | None = Field(default=None, ge=1, le=settings.MAX_LINES, description=_COUNT_DESC)

    @field_validator("language")
    @classmethod
    def _check_language(cls, value: str) -> str:
        value = value.strip().lower()
        if not _LANGUAGE_RE.match(value):
            raise ValueError("language debe ser 'auto' o un codigo como 'en' o 'es'.")
        return value


class DescargarRequest(BaseModel):
    url: str = Field(min_length=1, max_length=links.MAX_URL_CHARS,
                     description="UN enlace https publico (sin cuenta ni cookies). Se descarga el audio y se transcribe")
    language: str = Field(default="en", description="en, es... o auto")
    client_ref: str | None = Field(default=None, max_length=64, pattern=r"^[A-Za-z0-9_-]+$",
                                   description="Referencia opcional (ej. id del alumno) que se devuelve tal cual")
    deck: str | None = Field(default=None, max_length=40, description=_DECK_DESC)
    n_sentences: int | None = Field(default=None, ge=1, le=settings.MAX_LINES, description=_COUNT_DESC)

    @field_validator("language")
    @classmethod
    def _check_language(cls, value: str) -> str:
        value = value.strip().lower()
        if not _LANGUAGE_RE.match(value):
            raise ValueError("language debe ser 'auto' o un codigo como 'en' o 'es'.")
        return value


class MatchInfo(BaseModel):
    """De quien es un archivo de oraciones (D5-2). `status`: name, caption, single, ambiguous, bad_caption o none."""
    status: str
    client_ref: str | None = None
    source_job: str | None = None
    already_armed: bool = False
    candidates: list[str] = []


class TelegramMessage(BaseModel):
    update_id: int
    chat_id: int
    kind: str = "text"  # text | document
    text: str = ""      # el texto del mensaje; en un documento, el contenido del .txt (vacio si hay `problem`)
    date: int | None = None
    message_id: int | None = None  # id del mensaje en el chat: n8n lo usa para borrar uno que lleva una cedula (P39)
    file_name: str | None = None
    caption: str | None = None
    problem: str | None = None  # el documento no se pudo usar (no es .txt, pesa mucho, no es UTF-8...): explicarselo al operador
    match: MatchInfo | None = None  # solo en documentos sin problema


class PendingItem(BaseModel):
    job_id: str
    source_name: str
    client_ref: str | None = None
    language: str | None = None
    finished_at: str | None = None


class PendingList(BaseModel):
    count: int
    pending: list[PendingItem]


class TelegramInbox(BaseModel):
    chat_id: int  # chat del operador; llega siempre, aunque no haya mensajes (n8n lo usa para escribirle)
    messages: list[TelegramMessage]
    ignored: int


class JobAccepted(BaseModel):
    job_id: str
    status: str
    status_url: str


class JobStatus(BaseModel):
    job_id: str
    kind: str
    status: str
    deck: str | None = None
    n_sentences: int | None = None
    client_ref: str | None = None
    language: str | None = None
    source_name: str | None = None
    source_job: str | None = None
    created_at: str
    started_at: str | None = None
    finished_at: str | None = None
    error: str | None = None
    log_tail: str | None = None
    result_url: str | None = None


def _public(job: Job, store: JobStore) -> dict:
    data = {k: getattr(job, k) for k in JobStatus.model_fields if hasattr(job, k)}
    if job.status == SUCCEEDED:
        data["result_url"] = f"/jobs/{job.job_id}/result"
    if job.status == FAILED:
        data["log_tail"] = pipeline.log_tail(store.job_dir(job.job_id) / "log.txt") or None
    return data


def _start_backups(store: JobStore,
                   connect: Callable[[], AbstractContextManager[psycopg.Connection]]) -> respaldo.Vigilante | None:
    """Arranca el vigilante de respaldos. Sin BACKUP_PASSPHRASE el servicio funciona igual, pero lo avisa."""
    try:
        cfg = respaldo.leer_config()
    except ConfigError as exc:
        logging.getLogger("anki.service").warning("respaldo: apagado. %s", exc)
        return None
    vigilante = respaldo.Vigilante(
        cfg, ocupado=lambda: any(job.status in (QUEUED, RUNNING) for job in store.all_jobs()), conectar=connect)
    vigilante.iniciar()
    return vigilante


def create_app(store: JobStore | None = None, runners: dict[str, Runner] | None = None,
               start_worker: bool = True,
               telegram_client: Callable[[str], telegram.TelegramClient] | None = None,
               db_connect: Callable[[], AbstractContextManager[psycopg.Connection]] | None = None,
               backups: bool = False,
               avisar: Callable[[str], None] | None = None) -> FastAPI:
    """Fabrica de la app. Los argumentos existen para poder probarla con un store y un runner falsos.

    `db_connect` abre una conexion corta a Postgres (DF3-26); por defecto `service.db.connect`.
    `backups` enciende el respaldo automatico de la base (DF3-81): solo lo hace la app real, nunca las pruebas.
    `avisar` manda un mensaje al operador cuando falla una peticion (DF3-87): tambien solo en la app real.
    """
    connect = db_connect or db.connect

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.store = store or JobStore(settings.jobs_dir())
        app.state.worker = Worker(app.state.store, runners or {"armar": pipeline.armar_runner,
                                                              "transcribir": pipeline.transcribir_runner,
                                                              "descargar": pipeline.descargar_runner,
                                                              "adjunto": pipeline.adjunto_runner},
                                  al_fallar=(lambda job: pedidos.avisar_fallo(connect, avisar, job)) if avisar else None)
        if start_worker:
            app.state.worker.start()
        vigilante = _start_backups(app.state.store, connect) if backups else None
        yield
        if vigilante is not None:
            vigilante.detener()
        app.state.worker.stop()

    app = FastAPI(title="Anki Pipeline Service", version="0.2.0", lifespan=lifespan)

    @app.get("/health")
    def health() -> dict:
        """Responde 'ok' si el servicio esta vivo. No toca la GPU ni carga modelos."""
        return {
            "status": "ok",
            "service": "anki-pipeline",
            "time_utc": datetime.now(timezone.utc).isoformat(),
        }

    app.include_router(negocio.crear_router(connect))
    app.include_router(pedidos.crear_router(connect))
    app.include_router(contenido.crear_router(connect))

    @app.get("/db/health", dependencies=[Depends(require_api_key)])
    def db_health() -> dict:
        """Comprueba que el servicio llega a la base: devuelve la version de Postgres y cuantas tablas hay.

        503 si falta configuracion o la base no responde. El detalle del error va al registro del servicio,
        nunca en la respuesta (ni la contrasena ni el host).
        """
        try:
            with connect() as conn:
                version = conn.execute("SHOW server_version").fetchone()["server_version"]
                tablas = conn.execute(
                    "SELECT count(*) AS n FROM information_schema.tables "
                    "WHERE table_schema = 'public' AND table_type = 'BASE TABLE'"
                ).fetchone()["n"]
        except ConfigError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except psycopg.Error as exc:
            logging.getLogger("anki.service").warning("db/health: %s", type(exc).__name__)
            raise HTTPException(status_code=503, detail="La base de datos no responde.") from exc
        return {"status": "ok", "postgres": version, "tablas": tablas}

    @app.post("/jobs/armar", status_code=202, response_model=JobAccepted, dependencies=[Depends(require_api_key)])
    def submit_armar(body: ArmarRequest, request: Request, response: Response) -> dict:
        try:
            deck_key, clean_text, n = pipeline.prepare_sentences(body.sentences, body.deck)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        st: JobStore = request.app.state.store
        if body.source_job:
            source = st.get(body.source_job)
            if source is None or source.kind not in pending.TRANSCRIPT_KINDS:
                raise HTTPException(status_code=422, detail="source_job no existe o no es una transcripcion.")
        job = st.create("armar", deck=deck_key, n_sentences=n, client_ref=body.client_ref,
                        source_job=body.source_job)
        (st.job_dir(job.job_id) / "oraciones.txt").write_text(clean_text, encoding="utf-8")
        request.app.state.worker.submit(job.job_id)
        url = f"/jobs/{job.job_id}"
        response.headers["Location"] = url
        return {"job_id": job.job_id, "status": job.status, "status_url": url}

    @app.post("/jobs/transcribir", status_code=202, response_model=JobAccepted,
              dependencies=[Depends(require_api_key)],
              openapi_extra={"requestBody": {"required": True, "content": {"multipart/form-data": {"schema": {
                  "type": "object", "required": ["file"],
                  "properties": {
                      "file": {"type": "string", "format": "binary", "description": "Audio o video a transcribir"},
                      "language": {"type": "string", "default": "en", "description": "en, es... o auto"},
                      "client_ref": {"type": "string", "description": "Referencia opcional (A-Z a-z 0-9 _ -)"}}}}}}})
    async def submit_transcribir(request: Request, response: Response) -> dict:
        # El formulario se lee a mano, DESPUES de validar la API key (con un parametro File(...) FastAPI lo
        # leeria antes y cualquiera podria subir un archivo enorme sin clave).
        limit = settings.max_upload_bytes()
        declared = request.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > limit + settings.UPLOAD_OVERHEAD_BYTES:
            raise HTTPException(status_code=413, detail=f"El archivo supera el maximo de {limit // (1024 * 1024)} MB.")
        form = await request.form(max_files=1, max_fields=5)
        try:
            upload = form.get("file")
            if not isinstance(upload, UploadFile):
                raise HTTPException(status_code=422, detail="Falta el archivo en el campo 'file' (multipart/form-data).")
            ext = Path(upload.filename or "").suffix.lower()
            if ext not in settings.AUDIO_EXTENSIONS:
                raise HTTPException(status_code=422, detail=f"Extension no permitida ({ext or 'sin extension'}). "
                                    f"Permitidas: {', '.join(sorted(settings.AUDIO_EXTENSIONS))}.")
            language = str(form.get("language") or "en").lower()
            if not _LANGUAGE_RE.match(language):
                raise HTTPException(status_code=422, detail="language debe ser 'auto' o un codigo como 'en' o 'es'.")
            client_ref = form.get("client_ref")
            if client_ref is not None and not _CLIENT_REF_RE.match(str(client_ref)):
                raise HTTPException(status_code=422, detail="client_ref solo admite A-Z a-z 0-9 _ - (max. 64).")

            st: JobStore = request.app.state.store
            job = st.create("transcribir", client_ref=str(client_ref) if client_ref else None,
                            language=language, input_file=f"entrada{ext}",
                            source_name=pending.clean_name(upload.filename))
            size = 0
            try:
                with open(st.job_dir(job.job_id) / job.input_file, "wb") as out:
                    while chunk := await upload.read(1024 * 1024):
                        size += len(chunk)
                        if size > limit:
                            raise HTTPException(status_code=413,
                                                detail=f"El archivo supera el maximo de {limit // (1024 * 1024)} MB.")
                        out.write(chunk)
                if size == 0:
                    raise HTTPException(status_code=422, detail="El archivo esta vacio.")
            except BaseException:
                st.discard(job.job_id)  # una subida rechazada no deja ni trabajo ni archivo
                raise
        finally:
            await form.close()
        request.app.state.worker.submit(job.job_id)
        url = f"/jobs/{job.job_id}"
        response.headers["Location"] = url
        return {"job_id": job.job_id, "status": job.status, "status_url": url}

    @app.post("/jobs/transcribir-inbox", status_code=202, response_model=JobAccepted,
              dependencies=[Depends(require_api_key)])
    def submit_transcribir_inbox(body: TranscribirInboxRequest, request: Request, response: Response) -> dict:
        """Transcribe un audio que ya esta en la carpeta de entrada, pedido por su nombre exacto.

        Se COPIA a la carpeta del trabajo (el original se queda en la carpeta de entrada); la copia se borra
        al terminar el trabajo, igual que un audio subido (P24).
        """
        try:
            source = inbox.resolve_inbox_file(body.file_name, settings.inbox_dir(),
                                              allowed_extensions=settings.AUDIO_EXTENSIONS,
                                              max_bytes=settings.max_upload_bytes())
        except inbox.InboxError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
        deck = _deck_alias(body.deck)
        st: JobStore = request.app.state.store
        job = st.create("transcribir", client_ref=body.client_ref, language=body.language, deck=deck,
                        n_sentences=body.n_sentences, input_file=f"entrada{source.suffix.lower()}",
                        source_name=source.name)
        try:
            shutil.copyfile(source, st.job_dir(job.job_id) / job.input_file)
        except OSError as exc:  # por ejemplo, el archivo esta abierto o todavia se esta copiando
            st.discard(job.job_id)
            raise HTTPException(status_code=409, detail="No se pudo leer el archivo: ¿sigue copiandose "
                                                        "o esta abierto en otro programa?") from exc
        request.app.state.worker.submit(job.job_id)
        url = f"/jobs/{job.job_id}"
        response.headers["Location"] = url
        return {"job_id": job.job_id, "status": job.status, "status_url": url}

    @app.post("/jobs/descargar", status_code=202, response_model=JobAccepted, dependencies=[Depends(require_api_key)])
    def submit_descargar(body: DescargarRequest, request: Request, response: Response) -> dict:
        """Descarga el audio de un enlace y lo transcribe, en UN trabajo (D25-1). Sin cuenta ni cookies (D25-3).

        Si el antivirus configurado no se puede usar, se rechaza ANTES de descargar (503). El audio y el enlace se
        borran al terminar el trabajo (P24). El resultado es la transcripcion, igual que /jobs/transcribir.
        """
        try:
            url = links.validate_url(body.url)
            antivirus.ensure_ready()
        except links.LinkError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except antivirus.AntivirusError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        deck = _deck_alias(body.deck)
        st: JobStore = request.app.state.store
        job = st.create("descargar", client_ref=body.client_ref, language=body.language, deck=deck,
                        n_sentences=body.n_sentences, input_file=pipeline.DOWNLOAD_AUDIO_NAME)
        (st.job_dir(job.job_id) / pipeline.LINK_FILE).write_text(url, encoding="utf-8")
        request.app.state.worker.submit(job.job_id)
        location = f"/jobs/{job.job_id}"
        response.headers["Location"] = location
        return {"job_id": job.job_id, "status": job.status, "status_url": location}

    @app.post("/telegram/recibir", response_model=TelegramInbox, dependencies=[Depends(require_api_key)])
    def telegram_recibir(request: Request) -> dict:
        """Siguiente mensaje del operador (a lo sumo uno; texto o documento .txt) y cuantas actualizaciones ajenas se descartaron.

        El mensaje se confirma en Telegram antes de devolverlo: no vuelve a salir. Los siguientes quedan pendientes.
        Un documento se descarga ANTES de confirmarlo: si falla la red, 502 y se reintenta; si el archivo no sirve
        (no es .txt, pesa mas de 2 MB, no es UTF-8), llega con `problem` y n8n se lo explica al operador.
        A un documento sin problema se le agrega `match`: de que cliente y de que transcripcion es (D5-2).
        El token y el ID del chat del operador se leen de .env. El token nunca sale en la respuesta; el chat_id si.
        """
        try:
            token, operator_chat_id = settings.telegram_config()
        except settings.ConfigError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        client = (telegram_client or telegram.TelegramClient)(token)
        try:
            result = telegram.receive_next(client, operator_chat_id)
        except telegram.TelegramError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        finally:
            client.close()
        st: JobStore = request.app.state.store
        for message in result.messages:
            if message["kind"] == "document" and not message["problem"]:
                match = pending.match_document(message["file_name"], message["caption"], st.all_jobs())
                message["match"] = dataclasses.asdict(match)
        return {"chat_id": operator_chat_id, "messages": result.messages, "ignored": result.ignored}

    # OJO: va ANTES de /jobs/{job_id}, que si no capturaria 'pendientes' como si fuera un job_id.
    @app.get("/jobs/pendientes", response_model=PendingList, dependencies=[Depends(require_api_key)])
    def jobs_pendientes(request: Request) -> dict:
        """Transcripciones ya entregadas que esperan su archivo de oraciones, la mas reciente primero (D5-1).

        Sin fecha limite: una transcripcion deja de estar pendiente cuando un `armar` la usa (`source_job`).
        """
        st: JobStore = request.app.state.store
        items = [{"job_id": j.job_id, "source_name": j.source_name, "client_ref": j.client_ref,
                  "language": j.language, "finished_at": j.finished_at} for j in pending.list_pending(st.all_jobs())]
        return {"count": len(items), "pending": items}

    @app.get("/jobs/{job_id}", response_model=JobStatus, dependencies=[Depends(require_api_key)])
    def job_status(job_id: str, request: Request) -> dict:
        st: JobStore = request.app.state.store
        job = st.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="Trabajo no encontrado.")
        return _public(job, st)

    @app.get("/jobs/{job_id}/result", dependencies=[Depends(require_api_key)])
    def job_result(job_id: str, request: Request) -> FileResponse:
        st: JobStore = request.app.state.store
        job = st.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="Trabajo no encontrado.")
        if job.status != SUCCEEDED or not job.result_file:
            raise HTTPException(status_code=409, detail=f"El trabajo no tiene resultado (estado: {job.status}).")
        path = st.job_dir(job_id) / job.result_file
        if not path.is_file():
            raise HTTPException(status_code=404, detail="El archivo resultado ya no existe.")
        media_type, name = RESULT_INFO.get(job.kind, ("application/octet-stream", "resultado_{id}"))
        filename = _apkg_name(job) if job.kind == "armar" else name.format(id=job_id)
        return FileResponse(path, media_type=media_type, filename=filename)

    @app.get("/jobs/{job_id}/prompt", dependencies=[Depends(require_api_key)])
    def job_prompt(job_id: str, request: Request) -> Response:
        """El prompt de arranque listo para pegar en el modelo: la plantilla con el mazo, la cantidad y la transcripcion.

        Usa el mazo y la cantidad con que se pidio la transcripcion (por defecto aula; 100 con cliente y 10
        sin cliente). Solo para transcripciones
        terminadas (subidas, por nombre o por enlace).
        """
        st: JobStore = request.app.state.store
        job = st.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="Trabajo no encontrado.")
        if job.kind not in pending.TRANSCRIPT_KINDS:
            raise HTTPException(status_code=409, detail="El prompt de arranque solo existe para transcripciones.")
        if job.status != SUCCEEDED or not job.result_file:
            raise HTTPException(status_code=409, detail=f"El trabajo no tiene resultado (estado: {job.status}).")
        path = st.job_dir(job_id) / job.result_file
        if not path.is_file():
            raise HTTPException(status_code=404, detail="La transcripcion ya no existe.")
        por_defecto = settings.CLIENT_SENTENCES if job.client_ref else settings.DEFAULT_SENTENCES
        try:
            text = build_prompt(job.deck or settings.DEFAULT_DECK, job.n_sentences or por_defecto,
                                path.read_text(encoding="utf-8"))
        except (ValueError, OSError) as exc:
            raise HTTPException(status_code=500, detail=f"No se pudo armar el prompt de arranque: {exc}") from exc
        return Response(content=text, media_type="text/plain; charset=utf-8")

    return app


def _setup_logging() -> None:
    """Uvicorn solo configura sus propios loggers: sin esto, los INFO de 'anki.service' no se ven."""
    log = logging.getLogger("anki.service")
    if not log.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(levelname)s:     %(message)s"))
        log.addHandler(handler)
    log.setLevel(logging.INFO)
    log.propagate = False


_setup_logging()
settings.load_env()
app = create_app(backups=True, avisar=respaldo.avisar)
