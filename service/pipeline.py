"""Puente entre el servicio y las etapas del pipeline: cada etapa corre como PROCESO APARTE.

Asi, al terminar cada etapa, Windows libera toda su VRAM (la misma idea que scripts/run.py).
El servicio no importa torch ni carga modelos: solo lanza los scripts de scripts/.
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from collections import deque
from pathlib import Path
from typing import Callable

from anki_pipeline import config
from anki_pipeline.decks import resolve_deck
from anki_pipeline.sentences import parse_sentences_file
from service import settings
from service.jobs import Job, JobStore
from service.worker import JobError

SCRIPTS = config.PROJECT_ROOT / "scripts"
TIMEOUT_CODE = -9  # codigo que usamos cuando una etapa se pasa del tiempo maximo


def prepare_sentences(text: str, deck: str) -> tuple[str, str, int]:
    """Valida el texto de oraciones y arma el archivo final. Devuelve (alias_del_mazo, texto_limpio, n).

    Lanza ValueError con un mensaje claro si el mazo no existe o las oraciones son invalidas.
    Las lineas '@deck' que traiga el texto se descartan: el mazo lo manda el parametro `deck`.
    """
    deck_key, _deck_name = resolve_deck(deck)
    body = [ln.strip() for ln in text.splitlines()]
    body = [ln for ln in body if ln and not ln.lower().startswith("@deck")]
    if len(body) > settings.MAX_LINES:
        raise ValueError(f"Demasiadas lineas ({len(body)}); el maximo es {settings.MAX_LINES}.")
    clean = f"@deck: {deck_key}\n" + "\n".join(body) + "\n"
    with tempfile.TemporaryDirectory() as tmp:
        probe = Path(tmp) / "oraciones.txt"
        probe.write_text(clean, encoding="utf-8")
        pairs, _warnings = parse_sentences_file(probe)  # lanza ValueError si es invalido
    return deck_key, clean, len(pairs)


def stage_commands(sentences_file: Path, deck: str, out_apkg: Path) -> list[tuple[str, list[str]]]:
    """Las dos etapas de 'armar mazo', en orden: (nombre, comando)."""
    py = sys.executable
    return [
        ("audios", [py, str(SCRIPTS / "02_tts.py"), str(sentences_file), "--deck", deck]),
        ("mazo", [py, str(SCRIPTS / "03_build_deck.py"), str(sentences_file), "--deck", deck, "--out", str(out_apkg)]),
    ]


def run_stage(cmd: list[str], log_path: Path, timeout_s: int) -> int:
    """Corre una etapa como proceso aparte, con su salida en log.txt. Devuelve su codigo de salida."""
    env = dict(os.environ, PYTHONUTF8="1")
    with open(log_path, "ab") as log:
        log.write(("\n$ " + " ".join(cmd) + "\n").encode("utf-8"))
        log.flush()
        try:
            proc = subprocess.run(cmd, stdout=log, stderr=subprocess.STDOUT, cwd=config.PROJECT_ROOT,
                                  env=env, timeout=timeout_s)
        except subprocess.TimeoutExpired:
            log.write(f"\n[TIMEOUT] La etapa pasó de {timeout_s} s y se cancelo.\n".encode("utf-8"))
            return TIMEOUT_CODE
    return proc.returncode


def log_tail(log_path: Path, lines: int = 15) -> str:
    """Las ultimas lineas del log (para mostrar por que fallo un trabajo)."""
    if not log_path.is_file():
        return ""
    with open(log_path, "r", encoding="utf-8", errors="replace") as fh:
        return "\n".join(deque((ln.rstrip() for ln in fh), maxlen=lines))


StageRunner = Callable[[list[str], Path, int], int]


def armar_runner(job: Job, store: JobStore, stage_runner: StageRunner = run_stage) -> str:
    """Genera los audios (Kokoro) y arma el .apkg. Devuelve el nombre del .apkg dentro de la carpeta del trabajo."""
    folder = store.job_dir(job.job_id)
    sentences, out, log = folder / "oraciones.txt", folder / "mazo.apkg", folder / "log.txt"
    for name, cmd in stage_commands(sentences, job.deck or "", out):
        code = stage_runner(cmd, log, settings.stage_timeout_s())
        if code != 0:
            raise JobError(f"La etapa '{name}' fallo (codigo {code}).")
    if not out.is_file():
        raise JobError("La etapa 'mazo' termino sin generar el .apkg.")
    return out.name
