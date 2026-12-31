"""Transcripciones pendientes y emparejamiento del archivo de oraciones (decisiones D5-1 y D5-2, etapa 5).

Una transcripcion esta PENDIENTE cuando Whisper ya la entrego y todavia ningun trabajo 'armar' la ha usado:
es como un deposito recibido que aun no se aplico a ninguna cuenta. NO tiene fecha limite (D5-1-def): si
caducara, el .txt de oraciones ya no encontraria a su cliente.

El .txt de oraciones conserva el nombre del audio con otra extension (prueba01__bank-loan.mp3 ->
prueba01__bank-loan.txt). Orden para saber de quien es (D5-2-respaldo):
  1. el nombre del archivo (sin extension, sin distinguir mayusculas) coincide con el de una transcripcion;
  2. el pie del archivo (caption) se toma como cliente;
  3. hay UNA sola pendiente;
  4. hay varias pendientes y ninguna pista: el bot pide reenviar con nombre o pie;
  5. no hay ninguna pendiente: se arma sin cliente.

Este modulo es puro: no toca disco ni red, solo recibe la lista de trabajos.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Iterable

from service.jobs import QUEUED, RUNNING, SUCCEEDED, Job

MAX_NAME_CHARS = 200
TRANSCRIPT_KINDS = ("transcribir", "descargar", "adjunto")  # trabajos que producen una transcripcion
MAX_CANDIDATES = 10  # cuantos nombres se listan cuando hay varias pendientes sin pista
_CLIENT_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")  # mismo formato que client_ref


def clean_name(name: str | None) -> str | None:
    """Solo el nombre del archivo (sin carpetas, ni de Windows ni de Linux), recortado; None si queda vacio."""
    if not isinstance(name, str):
        return None
    base = re.split(r"[\\/]", name.strip())[-1].strip()
    return base[:MAX_NAME_CHARS] or None


def name_key(name: str | None) -> str:
    """Clave de comparacion: nombre sin extension, en minusculas ('Prueba01__Bank-Loan.TXT' -> 'prueba01__bank-loan')."""
    base = clean_name(name) or ""
    return os.path.splitext(base)[0].strip().lower()


def _when(job: Job) -> str:
    return job.finished_at or job.created_at  # ISO UTC: se ordena como texto


def transcriptions(jobs: Iterable[Job]) -> list[Job]:
    """Transcripciones terminadas que guardan el nombre de su audio, la mas reciente primero."""
    found = [j for j in jobs if j.kind in TRANSCRIPT_KINDS and j.status == SUCCEEDED and j.source_name]
    return sorted(found, key=_when, reverse=True)


def consumed_ids(jobs: Iterable[Job]) -> set[str]:
    """job_id de las transcripciones que ya usa un 'armar' en cola, corriendo o terminado. Uno fallido NO la consume.

    D5-6: al usar una transcripcion tambien quedan usadas las ANTERIORES (o iguales en hora) del mismo audio y del mismo
    cliente: el mismo contenido transcrito varias veces aparece una sola vez. Una transcripcion POSTERIOR del mismo
    audio sigue pendiente (es un contenido nuevo que aun no se ha armado).
    """
    jobs = list(jobs)
    by_id = {j.job_id: j for j in transcriptions(jobs)}
    used: set[str] = set()
    sources = [a.source_job for a in jobs
               if a.kind == "armar" and a.source_job and a.status in (QUEUED, RUNNING, SUCCEEDED)]
    sources += [j.job_id for j in by_id.values() if j.cargado]  # DF3-62: `cargar` tambien la usa
    for source_id in sources:
        used.add(source_id)
        source = by_id.get(source_id)
        if source is None:
            continue
        key = name_key(source.source_name)
        for other in by_id.values():
            if (name_key(other.source_name) == key and other.client_ref == source.client_ref
                    and _when(other) <= _when(source)):
                used.add(other.job_id)
    return used


def transcripcion_cargada(file_name: str | None, client_ref: str | None, jobs: Iterable[Job]) -> str | None:
    """job_id de la transcripcion pendiente de la que salieron las oraciones que se acaban de cargar (DF3-62).

    `client_ref` es el codigo del cliente, o None para contenido de clase. Vale la pendiente del mismo nombre (de ese
    cliente o sin cliente); si no hay, la UNICA pendiente de ese cliente. None si no se puede saber: no se marca nada.
    """
    pending = list_pending(jobs)
    who = (client_ref or "").lower()
    key = name_key(file_name)
    for job in pending:
        if key and name_key(job.source_name) == key and (job.client_ref or "").lower() in (who, ""):
            return job.job_id
    mine = [j for j in pending if who and (j.client_ref or "").lower() == who]
    return mine[0].job_id if len(mine) == 1 else None


def list_pending(jobs: Iterable[Job]) -> list[Job]:
    """Transcripciones pendientes (D5-1-def), la mas reciente primero. Sin fecha limite."""
    jobs = list(jobs)
    used = consumed_ids(jobs)
    return [j for j in transcriptions(jobs) if j.job_id not in used]


@dataclass(frozen=True)
class Match:
    # name | caption | single | ambiguous | bad_caption | none
    status: str
    client_ref: str | None = None
    source_job: str | None = None
    already_armed: bool = False  # el nombre coincide con una transcripcion que ya se uso (se rearma para el mismo cliente)
    candidates: list[str] = field(default_factory=list)  # nombres de audio pendientes, cuando es ambigua


def match_document(file_name: str | None, caption: str | None, jobs: Iterable[Job]) -> Match:
    """De quien es el archivo de oraciones que acaba de llegar (ver el orden en la cabecera del modulo)."""
    jobs = list(jobs)
    everything = transcriptions(jobs)
    used = consumed_ids(jobs)
    pending = [j for j in everything if j.job_id not in used]

    # 1) nombre. Primero entre las pendientes; si no, entre las ya usadas (el operador reenvia el archivo corregido
    #    y debe seguir siendo del mismo cliente, no del primero que haya pendiente).
    key = name_key(file_name)
    if key:
        for job in pending:
            if name_key(job.source_name) == key:
                return Match("name", job.client_ref, job.job_id)
        for job in everything:
            if name_key(job.source_name) == key:
                return Match("name", job.client_ref, job.job_id, already_armed=True)

    # 2) pie del archivo = cliente
    text = (caption or "").strip()
    if text:
        if not _CLIENT_RE.match(text):
            return Match("bad_caption")
        same_client = [j for j in pending if (j.client_ref or "").lower() == text.lower()]
        if len(same_client) == 1:
            return Match("caption", same_client[0].client_ref, same_client[0].job_id)
        if len(same_client) > 1:
            return Match("ambiguous", candidates=_names(same_client))
        return Match("caption", text)  # cliente sin transcripcion pendiente: se arma para ese cliente

    # 3) a 5) sin pista
    if len(pending) == 1:
        return Match("single", pending[0].client_ref, pending[0].job_id)
    if pending:
        return Match("ambiguous", candidates=_names(pending))
    return Match("none")


def _names(jobs: list[Job]) -> list[str]:
    return [j.source_name for j in jobs[:MAX_CANDIDATES] if j.source_name]
