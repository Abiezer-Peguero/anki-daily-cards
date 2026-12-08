"""Puente entre el servicio y las etapas del pipeline: cada etapa corre como PROCESO APARTE.

Asi, al terminar cada etapa, Windows libera toda su VRAM (la misma idea que scripts/run.py).
El servicio no importa torch ni carga modelos: solo lanza los scripts de scripts/.
"""
from __future__ import annotations

import os
import re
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


_DECK_LINE = re.compile(r"^@deck\s*:\s*(.+?)\s*$", re.IGNORECASE)


def _deck_from_text(lines: list[str]) -> str | None:
    """Alias (en minusculas) de las lineas '@deck: alias' del texto, o None si no hay ninguna.

    Lanza ValueError si una linea '@deck' esta mal escrita o si hay varias con alias distintos.
    """
    found: list[str] = []
    for line in lines:
        if not line.lower().startswith("@deck"):
            continue
        match = _DECK_LINE.match(line)
        if not match:
            raise ValueError(f"Linea '@deck' mal escrita: '{line[:60]}'. El formato es '@deck: alias'.")
        found.append(match.group(1).strip().lower())
    distinct = sorted(set(found))
    if len(distinct) > 1:
        raise ValueError("El texto trae varias lineas '@deck' con alias distintos: " + ", ".join(distinct) + ".")
    return distinct[0] if distinct else None


def prepare_sentences(text: str, deck: str | None = None) -> tuple[str, str, int]:
    """Valida el texto de oraciones y arma el archivo final. Devuelve (alias_del_mazo, texto_limpio, n).

    El alias sale del parametro `deck` o de la linea '@deck: alias' del texto. Si llegan los dos deben coincidir
    (sin distinguir mayusculas). Lanza ValueError con un mensaje claro si falta el mazo, no coincide, no existe
    o las oraciones son invalidas. El archivo final lleva una sola linea '@deck' con el alias ya normalizado.
    """
    lines = [ln.strip() for ln in text.splitlines()]
    lines = [ln for ln in lines if ln]
    from_text = _deck_from_text(lines)
    from_param = deck.strip().lower() if deck and deck.strip() else None
    if from_text and from_param and from_text != from_param:
        raise ValueError(f"El mazo no coincide: el parametro deck dice '{from_param}' y la linea '@deck' dice "
                         f"'{from_text}'. Manda solo uno de los dos o que sean iguales.")
    alias = from_text or from_param
    if not alias:
        raise ValueError("No se indico el mazo. Manda el parametro 'deck' o una linea '@deck: alias' en las "
                         "oraciones. Mazos validos: " + ", ".join(sorted(config.DECKS)))
    deck_key, _deck_name = resolve_deck(alias)
    body = [ln for ln in lines if not ln.lower().startswith("@deck")]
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

TRANSCRIPT_NAME = "transcripcion.txt"


def transcribe_command(audio: Path, out_dir: Path, language: str) -> list[str]:
    """La etapa de transcripcion, como proceso aparte (carga Whisper, transcribe y libera la VRAM al salir)."""
    return [sys.executable, str(SCRIPTS / "01_transcribe.py"), str(audio), "--out-dir", str(out_dir),
            "--language", language]


def transcribir_runner(job: Job, store: JobStore, stage_runner: StageRunner = run_stage) -> str:
    """Transcribe el audio subido. Devuelve el nombre del .txt dentro de la carpeta del trabajo.

    El audio original se borra siempre al terminar (bien o mal): es privado y ya no hace falta.
    """
    folder = store.job_dir(job.job_id)
    log = folder / "log.txt"
    if not job.input_file:
        raise JobError("El trabajo no tiene archivo de entrada.")
    audio = folder / job.input_file
    try:
        if not audio.is_file():
            raise JobError("El archivo de entrada ya no existe.")
        code = stage_runner(transcribe_command(audio, folder, job.language or config.WHISPER_LANGUAGE or "auto"),
                            log, settings.stage_timeout_s())
        if code != 0:
            raise JobError(f"La etapa 'transcribir' fallo (codigo {code}).")
        produced = folder / f"{audio.stem}.txt"
        if not produced.is_file():
            raise JobError("La etapa 'transcribir' termino sin generar la transcripcion.")
        text = produced.read_text(encoding="utf-8")  # al leer, \r\n pasa a \n
        if not text.strip():
            raise JobError("No se detecto voz en el audio: la transcripcion quedo vacia.")
        result = folder / TRANSCRIPT_NAME
        result.write_text(text, encoding="utf-8", newline="\n")  # siempre \n, tambien en Windows
        produced.unlink()
        return result.name
    finally:
        audio.unlink(missing_ok=True)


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
