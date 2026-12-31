"""Trabajos del servicio: estado en memoria + un job.json dentro de la carpeta de cada trabajo.

Cada trabajo tiene su propia carpeta  <JOBS_DIR>/job_<12 hex>/  con sus archivos (oraciones, log, .apkg),
asi dos trabajos nunca pisan los archivos del otro. Al reiniciar el servicio, los trabajos que estaban
en cola o corriendo se marcan como fallidos (no se reanudan solos).
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import threading
import uuid
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path

QUEUED = "queued"
RUNNING = "running"
SUCCEEDED = "succeeded"
FAILED = "failed"

_ID_RE = re.compile(r"^job_[0-9a-f]{12}$")


log = logging.getLogger("anki.service")


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def is_valid_job_id(job_id: str) -> bool:
    return bool(_ID_RE.match(job_id))


@dataclass
class Job:
    job_id: str
    kind: str
    status: str = QUEUED
    deck: str | None = None
    n_sentences: int | None = None
    client_ref: str | None = None
    language: str | None = None
    input_file: str | None = None  # archivo subido, dentro de la carpeta del trabajo
    created_at: str = field(default_factory=utcnow_iso)
    started_at: str | None = None
    finished_at: str | None = None
    error: str | None = None
    result_file: str | None = None  # nombre del archivo resultado, dentro de la carpeta del trabajo
    # D5-1 / D5-2 (etapa 5): con estos dos campos se calculan las transcripciones pendientes.
    source_name: str | None = None  # transcribir: nombre del audio pedido o subido (ej. prueba01__bank-loan.mp3)
    source_job: str | None = None   # armar: job_id de la transcripcion de la que salieron las oraciones
    cargado: bool = False           # transcripcion cuyas oraciones ya se cargaron en una cola (`cargar`, DF3-61)


class JobStore:
    def __init__(self, root: str | Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._jobs: dict[str, Job] = {}
        self._load_existing()

    # ---- carpeta de cada trabajo ----
    def job_dir(self, job_id: str) -> Path:
        if not is_valid_job_id(job_id):
            raise ValueError(f"job_id invalido: {job_id!r}")
        return self.root / job_id

    # ---- altas, consultas y cambios ----
    def create(self, kind: str, *, deck: str | None = None, n_sentences: int | None = None,
               client_ref: str | None = None, language: str | None = None,
               input_file: str | None = None, source_name: str | None = None,
               source_job: str | None = None) -> Job:
        with self._lock:
            job = Job(job_id="job_" + uuid.uuid4().hex[:12], kind=kind, deck=deck,
                      n_sentences=n_sentences, client_ref=client_ref, language=language,
                      input_file=input_file, source_name=source_name, source_job=source_job)
            self.job_dir(job.job_id).mkdir(parents=True, exist_ok=False)
            self._jobs[job.job_id] = job
            self._write(job)
            return replace(job)

    def get(self, job_id: str) -> Job | None:
        if not is_valid_job_id(job_id):
            return None
        with self._lock:
            job = self._jobs.get(job_id)
            return replace(job) if job else None

    def fallo(self, job_id: str | None) -> bool:
        """Si ese trabajo fallo, o ya no esta."""
        job = self.get(job_id) if job_id else None
        return job is None or job.status == FAILED

    def borrar_audio(self, job_id: str | None) -> None:
        """Borra el audio que se guardo de un adjunto fallido para poder reintentarlo (DF3-89)."""
        job = self.get(job_id) if job_id else None
        if job is None or job.kind != "adjunto" or job.status != FAILED or not job.input_file:
            return
        try:
            (self.job_dir(job.job_id) / job.input_file).unlink(missing_ok=True)
        except OSError:
            log.warning("trabajo %s: no pude borrar el audio guardado", job.job_id)

    def all_jobs(self) -> list[Job]:
        """Copia de todos los trabajos conocidos (en cualquier estado), sin orden garantizado."""
        with self._lock:
            return [replace(job) for job in self._jobs.values()]

    def discard(self, job_id: str) -> None:
        """Borra un trabajo que nunca llego a la cola (por ejemplo, una subida rechazada): memoria y carpeta."""
        with self._lock:
            self._jobs.pop(job_id, None)
            shutil.rmtree(self.job_dir(job_id), ignore_errors=True)

    def update(self, job_id: str, **changes) -> Job:
        with self._lock:
            job = self._jobs[job_id]
            for key, value in changes.items():
                if not hasattr(job, key):
                    raise AttributeError(f"Job no tiene el campo {key!r}")
                setattr(job, key, value)
            self._write(job)
            return replace(job)

    # ---- persistencia ----
    def _write(self, job: Job) -> None:
        folder = self.job_dir(job.job_id)
        tmp = folder / "job.json.tmp"
        tmp.write_text(json.dumps(asdict(job), ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, folder / "job.json")

    def _load_existing(self) -> None:
        for child in sorted(self.root.iterdir()):
            meta = child / "job.json"
            if not (child.is_dir() and is_valid_job_id(child.name) and meta.is_file()):
                continue
            try:
                job = Job(**json.loads(meta.read_text(encoding="utf-8")))
            except (OSError, ValueError, TypeError):
                continue
            if job.status in (QUEUED, RUNNING):
                job.status = FAILED
                job.error = "Interrumpido: el servicio se reinicio antes de que el trabajo terminara."
                job.finished_at = utcnow_iso()
                # el audio subido es privado: no se deja huerfano. El de un adjunto se guarda para reintentar (DF3-89)
                if job.input_file and job.kind != "adjunto":
                    (child / job.input_file).unlink(missing_ok=True)
                self._write(job)
            self._jobs[job.job_id] = job
