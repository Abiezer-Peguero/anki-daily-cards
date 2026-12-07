"""Pruebas del puente con el pipeline: validacion de oraciones, comandos de las etapas y runner (sin GPU)."""
import sys

import pytest

from service import pipeline, settings
from service.jobs import JobStore
from service.worker import JobError

GOOD = "I would like a loan. | Quisiera un préstamo.\nWhat is the interest rate? | ¿Cuál es la tasa de interés?"


def test_prepare_sentences_ok_and_forces_the_deck_line():
    key, clean, n = pipeline.prepare_sentences("@deck: blogs\n" + GOOD, "aula")
    assert key == "aula" and n == 2
    assert clean.splitlines()[0] == "@deck: aula"
    assert "blogs" not in clean  # la linea @deck del usuario se descarta


def test_prepare_sentences_rejects_unknown_deck():
    with pytest.raises(ValueError, match="Mazo desconocido"):
        pipeline.prepare_sentences(GOOD, "no_existe")


def test_prepare_sentences_rejects_bad_lines_and_empty_input():
    with pytest.raises(ValueError, match="falta el separador"):
        pipeline.prepare_sentences("sin separador", "aula")
    with pytest.raises(ValueError, match="ninguna oraci"):
        pipeline.prepare_sentences("# solo un comentario", "aula")


def test_prepare_sentences_rejects_too_many_lines():
    many = "\n".join(f"Sentence number {i}. | Oración número {i}." for i in range(settings.MAX_LINES + 1))
    with pytest.raises(ValueError, match="Demasiadas lineas"):
        pipeline.prepare_sentences(many, "aula")


def test_stage_commands_run_each_stage_as_its_own_script(tmp_path):
    cmds = pipeline.stage_commands(tmp_path / "oraciones.txt", "aula", tmp_path / "mazo.apkg")
    assert [name for name, _ in cmds] == ["audios", "mazo"]
    audios, mazo = cmds[0][1], cmds[1][1]
    assert audios[0] == sys.executable and audios[1].endswith("02_tts.py")
    assert mazo[1].endswith("03_build_deck.py")
    assert mazo[mazo.index("--out") + 1].endswith("mazo.apkg")
    assert audios[audios.index("--deck") + 1] == "aula" == mazo[mazo.index("--deck") + 1]


def make_job(tmp_path):
    store = JobStore(tmp_path)
    return store, store.create("armar", deck="aula", n_sentences=2)


def test_armar_runner_success_runs_both_stages_in_order(tmp_path):
    store, job = make_job(tmp_path)
    calls = []

    def fake_stage(cmd, log_path, timeout_s):
        calls.append(cmd[1].rsplit("/", 1)[-1].rsplit("\\", 1)[-1])
        if cmd[1].endswith("03_build_deck.py"):
            (store.job_dir(job.job_id) / "mazo.apkg").write_bytes(b"x")
        return 0

    assert pipeline.armar_runner(job, store, stage_runner=fake_stage) == "mazo.apkg"
    assert calls == ["02_tts.py", "03_build_deck.py"]


def test_armar_runner_stops_at_the_first_failing_stage(tmp_path):
    store, job = make_job(tmp_path)
    calls = []

    def fake_stage(cmd, log_path, timeout_s):
        calls.append(cmd[1])
        return 1

    with pytest.raises(JobError, match="'audios' fallo"):
        pipeline.armar_runner(job, store, stage_runner=fake_stage)
    assert len(calls) == 1  # no se intenta armar el mazo si fallaron los audios


def test_armar_runner_fails_if_apkg_is_missing(tmp_path):
    store, job = make_job(tmp_path)
    with pytest.raises(JobError, match="sin generar el .apkg"):
        pipeline.armar_runner(job, store, stage_runner=lambda cmd, log, t: 0)


def test_run_stage_writes_log_and_returns_exit_code(tmp_path):
    log = tmp_path / "log.txt"
    code = pipeline.run_stage([sys.executable, "-c", "print('hola desde la etapa')"], log, 30)
    assert code == 0
    assert "hola desde la etapa" in log.read_text(encoding="utf-8")
    assert pipeline.run_stage([sys.executable, "-c", "raise SystemExit(3)"], log, 30) == 3


def test_run_stage_kills_a_stage_that_exceeds_the_timeout(tmp_path):
    log = tmp_path / "log.txt"
    code = pipeline.run_stage([sys.executable, "-c", "import time; time.sleep(30)"], log, 1)
    assert code == pipeline.TIMEOUT_CODE
    assert "TIMEOUT" in log.read_text(encoding="utf-8")


def test_log_tail_returns_only_the_last_lines(tmp_path):
    log = tmp_path / "log.txt"
    log.write_text("\n".join(f"linea {i}" for i in range(40)), encoding="utf-8")
    tail = pipeline.log_tail(log, lines=5).splitlines()
    assert tail == [f"linea {i}" for i in range(35, 40)]
    assert pipeline.log_tail(tmp_path / "no_existe.txt") == ""


# ---------------- transcribir ----------------

def make_transcribe_job(tmp_path, language="en"):
    store = JobStore(tmp_path)
    job = store.create("transcribir", language=language, input_file="entrada.mp3")
    audio = store.job_dir(job.job_id) / "entrada.mp3"
    audio.write_bytes(b"audio de prueba")
    return store, job, audio


def test_transcribe_command_runs_the_whisper_script_as_its_own_process(tmp_path):
    cmd = pipeline.transcribe_command(tmp_path / "entrada.mp3", tmp_path, "es")
    assert cmd[0] == sys.executable and cmd[1].endswith("01_transcribe.py")
    assert cmd[cmd.index("--out-dir") + 1] == str(tmp_path)
    assert cmd[cmd.index("--language") + 1] == "es"


def test_transcribir_runner_success_renames_result_and_deletes_the_audio(tmp_path):
    store, job, audio = make_transcribe_job(tmp_path)
    folder = store.job_dir(job.job_id)
    seen = {}

    def fake_stage(cmd, log_path, timeout_s):
        seen["language"] = cmd[cmd.index("--language") + 1]
        assert audio.exists()  # durante la etapa el audio sigue ahi
        (folder / "entrada.txt").write_text("Hello there.\nHow are you?\n", encoding="utf-8")
        (folder / "entrada.timestamps.txt").write_text("[00:00] Hello there.\n", encoding="utf-8")
        return 0

    assert pipeline.transcribir_runner(job, store, stage_runner=fake_stage) == "transcripcion.txt"
    assert seen["language"] == "en"
    assert (folder / "transcripcion.txt").read_text(encoding="utf-8").startswith("Hello there.")
    assert not (folder / "entrada.txt").exists()
    assert not audio.exists()  # P24: el audio original se borra


def test_transcribir_runner_always_delivers_lf_line_endings(tmp_path):
    store, job, audio = make_transcribe_job(tmp_path)
    folder = store.job_dir(job.job_id)

    def windows_stage(cmd, log_path, timeout_s):
        (folder / "entrada.txt").write_bytes(b"Hello there.\r\nHow are you?\r\n")  # como lo escribe Windows
        return 0

    name = pipeline.transcribir_runner(job, store, stage_runner=windows_stage)
    assert (folder / name).read_bytes() == b"Hello there.\nHow are you?\n"


def test_transcribir_runner_deletes_the_audio_even_when_the_stage_fails(tmp_path):
    store, job, audio = make_transcribe_job(tmp_path)
    with pytest.raises(JobError, match="'transcribir' fallo"):
        pipeline.transcribir_runner(job, store, stage_runner=lambda cmd, log, t: 1)
    assert not audio.exists()


def test_transcribir_runner_rejects_an_empty_transcript(tmp_path):
    store, job, audio = make_transcribe_job(tmp_path)
    folder = store.job_dir(job.job_id)

    def silent_stage(cmd, log_path, timeout_s):
        (folder / "entrada.txt").write_text("\n", encoding="utf-8")  # audio sin voz
        return 0

    with pytest.raises(JobError, match="No se detecto voz"):
        pipeline.transcribir_runner(job, store, stage_runner=silent_stage)
    assert not audio.exists()


def test_transcribir_runner_fails_if_no_transcript_file_appears(tmp_path):
    store, job, audio = make_transcribe_job(tmp_path)
    with pytest.raises(JobError, match="sin generar la transcripcion"):
        pipeline.transcribir_runner(job, store, stage_runner=lambda cmd, log, t: 0)
    assert not audio.exists()


def test_transcribir_runner_needs_an_input_file(tmp_path):
    store = JobStore(tmp_path)
    job = store.create("transcribir")
    with pytest.raises(JobError, match="no tiene archivo de entrada"):
        pipeline.transcribir_runner(job, store, stage_runner=lambda cmd, log, t: 0)
