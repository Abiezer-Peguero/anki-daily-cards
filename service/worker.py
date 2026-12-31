"""Cola de un solo worker: procesa UN trabajo a la vez (asi la GPU nunca se usa en paralelo)."""
from __future__ import annotations

import logging
import queue
import threading
from typing import Callable

from service.jobs import FAILED, RUNNING, SUCCEEDED, Job, JobStore, utcnow_iso

log = logging.getLogger("anki.service")


class JobError(Exception):
    """Fallo esperado de un trabajo; su mensaje se guarda en job.error y lo ve quien consulta el estado."""


# Un runner recibe el trabajo y su store, hace el trabajo y devuelve el nombre del archivo resultado.
Runner = Callable[[Job, JobStore], str]

_STOP = object()


class Worker:
    def __init__(self, store: JobStore, runners: dict[str, Runner], al_fallar: Callable[[Job], None] | None = None):
        self.store = store
        self.runners = runners
        self.al_fallar = al_fallar
        self._queue: queue.Queue = queue.Queue()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._loop, name="job-worker", daemon=True)
            self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        if self._thread is not None:
            self._queue.put(_STOP)
            self._thread.join(timeout)
            self._thread = None

    def submit(self, job_id: str) -> None:
        self._queue.put(job_id)

    def _loop(self) -> None:
        while True:
            item = self._queue.get()
            if item is _STOP:
                break
            self._process(item)

    def _process(self, job_id: str) -> None:
        job = self.store.update(job_id, status=RUNNING, started_at=utcnow_iso())
        log.info("trabajo %s (%s): inicia", job_id, job.kind)
        try:
            runner = self.runners.get(job.kind)
            if runner is None:
                raise JobError(f"No hay un runner para el tipo de trabajo {job.kind!r}.")
            result = runner(job, self.store)
        except JobError as exc:
            fallido = self.store.update(job_id, status=FAILED, error=str(exc), finished_at=utcnow_iso())
            log.warning("trabajo %s: fallo: %s", job_id, exc)
            self._contar_fallo(fallido)
        except Exception as exc:  # noqa: BLE001  (el worker nunca debe morir por un trabajo)
            fallido = self.store.update(job_id, status=FAILED, finished_at=utcnow_iso(),
                                        error=f"Error inesperado: {type(exc).__name__}: {exc}")
            log.exception("trabajo %s: error inesperado", job_id)
            self._contar_fallo(fallido)
        else:
            self.store.update(job_id, status=SUCCEEDED, result_file=result, finished_at=utcnow_iso())
            log.info("trabajo %s: termino bien", job_id)

    def _contar_fallo(self, job: Job) -> None:
        if self.al_fallar is None:
            return
        try:
            self.al_fallar(job)
        except Exception:  # noqa: BLE001  (un aviso que no sale no detiene la cola)
            log.exception("trabajo %s: no se pudo avisar del fallo", job.job_id)
