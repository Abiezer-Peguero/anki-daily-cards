"""Servicio local del negocio (FastAPI). n8n lo llama por HTTP.

Arrancar (desde la raiz del proyecto):
    uv run uvicorn service.main:app --host 127.0.0.1 --port 8000
Documentacion interactiva: http://127.0.0.1:8000/docs

Endpoints:
    GET  /health                 abierto, no toca la GPU
    POST /jobs/armar             (X-API-Key) oraciones -> audios -> mazo .apkg. Responde 202 + job_id
    GET  /jobs/{job_id}          (X-API-Key) estado del trabajo
    GET  /jobs/{job_id}/result   (X-API-Key) descarga el .apkg cuando el trabajo termino bien
"""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from datetime import datetime, timezone

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from service import pipeline, settings
from service.jobs import FAILED, SUCCEEDED, Job, JobStore
from service.security import require_api_key
from service.worker import Runner, Worker


class ArmarRequest(BaseModel):
    sentences: str = Field(min_length=1, max_length=settings.MAX_CHARS,
                           description="Una oracion por linea:  ingles | espanol")
    deck: str = Field(default="aula", max_length=40, description="Alias del mazo (ver config.DECKS)")
    client_ref: str | None = Field(default=None, max_length=64, pattern=r"^[A-Za-z0-9_-]+$",
                                   description="Referencia opcional (ej. id del alumno) que se devuelve tal cual")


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


def create_app(store: JobStore | None = None, runners: dict[str, Runner] | None = None,
               start_worker: bool = True) -> FastAPI:
    """Fabrica de la app. Los argumentos existen para poder probarla con un store y un runner falsos."""

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.store = store or JobStore(settings.jobs_dir())
        app.state.worker = Worker(app.state.store, runners or {"armar": pipeline.armar_runner})
        if start_worker:
            app.state.worker.start()
        yield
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

    @app.post("/jobs/armar", status_code=202, response_model=JobAccepted, dependencies=[Depends(require_api_key)])
    def submit_armar(body: ArmarRequest, request: Request, response: Response) -> dict:
        try:
            deck_key, clean_text, n = pipeline.prepare_sentences(body.sentences, body.deck)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        st: JobStore = request.app.state.store
        job = st.create("armar", deck=deck_key, n_sentences=n, client_ref=body.client_ref)
        (st.job_dir(job.job_id) / "oraciones.txt").write_text(clean_text, encoding="utf-8")
        request.app.state.worker.submit(job.job_id)
        url = f"/jobs/{job.job_id}"
        response.headers["Location"] = url
        return {"job_id": job.job_id, "status": job.status, "status_url": url}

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
        return FileResponse(path, media_type="application/octet-stream", filename=f"mazo_{job_id}.apkg")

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
app = create_app()
