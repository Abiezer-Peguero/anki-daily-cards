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
from anki_pipeline.download import build_ytdlp_command
from anki_pipeline.sentences import parse_sentences_file
from service import antivirus, links, settings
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


def parse_deck_sentences(text: str, deck: str | None = None,
                         max_lines: int | None = None) -> tuple[str, str, list, list[str]]:
    """Valida el texto de oraciones. Devuelve (alias_del_mazo, texto_limpio, oraciones, avisos).

    Las reglas del mazo son las de prepare_sentences. `max_lines=None` no limita las lineas: es para `cargar`
    (DF3-61), que guarda en la cola y despues se reparte en lotes.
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
    if max_lines is not None and len(body) > max_lines:
        raise ValueError(f"Demasiadas lineas ({len(body)}); el maximo es {max_lines}.")
    clean = f"@deck: {deck_key}\n" + "\n".join(body) + "\n"
    with tempfile.TemporaryDirectory() as tmp:
        probe = Path(tmp) / "oraciones.txt"
        probe.write_text(clean, encoding="utf-8")
        pairs, warnings = parse_sentences_file(probe)  # lanza ValueError si es invalido
    return deck_key, clean, pairs, warnings


def prepare_sentences(text: str, deck: str | None = None) -> tuple[str, str, int]:
    """Valida el texto de oraciones y arma el archivo final. Devuelve (alias_del_mazo, texto_limpio, n).

    El alias sale del parametro `deck` o de la linea '@deck: alias' del texto. Si llegan los dos deben coincidir
    (sin distinguir mayusculas). Lanza ValueError con un mensaje claro si falta el mazo, no coincide, no existe
    o las oraciones son invalidas. El archivo final lleva una sola linea '@deck' con el alias ya normalizado.
    """
    deck_key, clean, pairs, _warnings = parse_deck_sentences(text, deck, max_lines=settings.MAX_LINES)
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
    # El Deno empaquetado (lo usa yt-dlp para YouTube) vive junto al python del entorno: que lo encuentre
    # aunque el servicio no se haya arrancado con el entorno activado.
    env["PATH"] = str(Path(sys.executable).parent) + os.pathsep + env.get("PATH", "")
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


def transcribir_runner(job: Job, store: JobStore, stage_runner: StageRunner = run_stage,
                       conservar_si_falla: bool = False) -> str:
    """Transcribe el audio subido. Devuelve el nombre del .txt dentro de la carpeta del trabajo.

    El audio original se borra al terminar (bien o mal): es privado y ya no hace falta. Con `conservar_si_falla`
    (audios adjuntos, DF3-89) se guarda si la transcripcion falla, para poder reintentarla.
    """
    folder = store.job_dir(job.job_id)
    log = folder / "log.txt"
    if not job.input_file:
        raise JobError("El trabajo no tiene archivo de entrada.")
    audio = folder / job.input_file
    bien = False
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
        bien = True
        return result.name
    finally:
        if bien or not conservar_si_falla:
            audio.unlink(missing_ok=True)


DOWNLOAD_AUDIO_NAME = "entrada.mp3"  # nombre fijo del audio descargado (yt-dlp convierte a mp3)
LINK_FILE = "enlace.txt"             # el enlace del trabajo; se borra al terminar
_PATH_LOG, _TITLE_LOG = "ruta.txt", "titulo.txt"


def _ffmpeg_exe() -> str:
    import imageio_ffmpeg

    return imageio_ffmpeg.get_ffmpeg_exe()


def download_command(url: str, folder: Path, path_log: Path, title_log: Path, max_bytes: int) -> list[str]:
    """yt-dlp como proceso aparte, SIN cuenta ni cookies (D25-3) y sin leer ninguna configuracion de usuario."""
    extra = ["--ignore-config",
             "--max-filesize", f"{max(max_bytes // (1024 * 1024), 1)}M",
             "--socket-timeout", "30",
             "--print-to-file", "after_move:%(title)s", str(title_log)]
    return build_ytdlp_command(url, folder, _ffmpeg_exe(), path_log, sys.executable,
                               output_template="entrada.%(ext)s", extra_args=extra)


def descargar_runner(job: Job, store: JobStore, stage_runner: StageRunner = run_stage,
                     scanner: Callable[[Path], str] = antivirus.scan_file) -> str:
    """Descarga el audio del enlace, lo analiza (si el interruptor lo pide) y lo transcribe, todo en UN trabajo (D25-1).

    Devuelve el nombre del .txt, igual que `transcribir_runner`. El audio y el enlace se borran siempre al terminar.
    """
    folder = store.job_dir(job.job_id)
    log = folder / "log.txt"
    link_file, path_log, title_log = folder / LINK_FILE, folder / _PATH_LOG, folder / _TITLE_LOG
    try:
        if job.input_file != DOWNLOAD_AUDIO_NAME or not link_file.is_file():
            raise JobError("El trabajo no tiene enlace que descargar.")
        try:
            url = links.validate_url(link_file.read_text(encoding="utf-8"), resolve=False)
        except links.LinkError as exc:
            raise JobError(str(exc)) from exc
        limit = settings.max_upload_bytes()

        code = stage_runner(download_command(url, folder, path_log, title_log, limit), log, settings.stage_timeout_s())
        if code != 0:
            raise JobError(f"La descarga fallo (codigo {code}). Causas comunes: enlace privado o borrado, "
                           "YouTube pide iniciar sesion, o yt-dlp desactualizado. Mira el log.")
        if not path_log.is_file():
            raise JobError("La descarga no entrego ningun audio (¿pasa del tamano maximo, o el enlace no es un video?).")
        lines = path_log.read_text(encoding="utf-8").strip().splitlines()
        audio = folder / DOWNLOAD_AUDIO_NAME
        if not lines or Path(lines[-1]).resolve() != audio.resolve() or not audio.is_file():
            raise JobError("La descarga termino sin dejar el audio esperado.")
        if audio.stat().st_size > limit:
            raise JobError(f"El audio descargado supera el maximo de {limit // (1024 * 1024)} MB.")

        title = title_log.read_text(encoding="utf-8", errors="replace").strip().splitlines() if title_log.is_file() else []
        store.update(job.job_id, source_name=links.build_source_name(title[0] if title else None, job.client_ref))

        try:
            provider = scanner(audio)
        except antivirus.AntivirusError as exc:
            raise JobError(f"Antivirus: {exc}") from exc
        with open(log, "a", encoding="utf-8") as fh:
            fh.write(f"\n[antivirus] proveedor: {provider}" + (" (sin analisis)" if provider == antivirus.OFF else "") + "\n")

        return transcribir_runner(job, store, stage_runner)  # transcribe y borra el audio
    finally:
        for leftover in (link_file, path_log, title_log, *folder.glob("entrada.*")):
            leftover.unlink(missing_ok=True)


def adjunto_runner(job: Job, store: JobStore, stage_runner: StageRunner = run_stage,
                   scanner: Callable[[Path], str] = antivirus.scan_file) -> str:
    """Audio que un cliente adjunto en un correo (DF3-86): lo analiza (si el interruptor lo pide) y lo transcribe.

    El audio se borra al terminar bien, o si el antivirus lo rechaza; si falla la transcripcion se guarda (DF3-89).
    """
    folder = store.job_dir(job.job_id)
    audio = folder / (job.input_file or "")
    if not job.input_file or not audio.is_file():
        raise JobError("El trabajo no tiene archivo de entrada.")
    try:
        provider = scanner(audio)
    except antivirus.AntivirusError as exc:
        audio.unlink(missing_ok=True)
        raise JobError(f"Antivirus: {exc}") from exc
    with open(folder / "log.txt", "a", encoding="utf-8") as fh:
        fh.write(f"[antivirus] proveedor: {provider}" + (" (sin analisis)" if provider == antivirus.OFF else "") + "\n")
    return transcribir_runner(job, store, stage_runner, conservar_si_falla=True)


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
