"""Pruebas de POST /jobs/descargar y de descargar_runner (yt-dlp y Whisper falsos: sin red ni GPU)."""
import socket
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from service import antivirus, links, pipeline
from service.jobs import JobStore
from service.main import create_app
from service.worker import JobError

KEY = "clave-de-prueba"
HEADERS = {"X-API-Key": KEY}
URL = "/jobs/descargar"
LINK = "https://youtu.be/sLaoFiVnJJc"
MIB = 1024 * 1024


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setenv("SERVICE_API_KEY", KEY)
    monkeypatch.delenv("ANTIVIRUS_PROVIDER", raising=False)
    monkeypatch.delenv("MAX_UPLOAD_MB", raising=False)
    monkeypatch.setattr(pipeline, "_ffmpeg_exe", lambda: "ffmpeg-falso")
    # sin DNS real: cualquier dominio "resuelve" a una IP publica
    monkeypatch.setattr(links.socket, "getaddrinfo",
                        lambda host, port, type=0: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("142.250.80.46", port))])


def value_after(cmd, flag):
    return cmd[cmd.index(flag) + 1]


class FakeStages:
    """Imita las dos etapas: yt-dlp (deja entrada.mp3 y los dos registros) y Whisper (deja entrada.txt)."""

    def __init__(self, title="Bank Loan Basics", audio_size=1000, download_code=0, leave_path_log=True, transcript="Hello there.\n"):
        self.title, self.audio_size, self.download_code = title, audio_size, download_code
        self.leave_path_log, self.transcript = leave_path_log, transcript
        self.commands: list[list[str]] = []

    def __call__(self, cmd, log_path, timeout_s):
        self.commands.append(cmd)
        folder = Path(log_path).parent
        if "yt_dlp" in cmd:
            if self.download_code == 0:
                (folder / "entrada.mp3").write_bytes(b"A" * self.audio_size)
                if self.leave_path_log:
                    for i, part in enumerate(cmd):
                        if part == "--print-to-file":  # cada uso: PLANTILLA y ARCHIVO
                            template, file = cmd[i + 1], Path(cmd[i + 2])
                            file.write_text(str(folder / "entrada.mp3") if template.endswith("filepath")
                                            else self.title + "\n", encoding="utf-8")
            return self.download_code
        audio = Path(cmd[2])
        (folder / f"{audio.stem}.txt").write_text(self.transcript, encoding="utf-8")
        return 0


def make_job(tmp_path, client_ref=None, link=LINK):
    store = JobStore(tmp_path / "jobs")
    job = store.create("descargar", client_ref=client_ref, language="en", input_file=pipeline.DOWNLOAD_AUDIO_NAME)
    if link is not None:
        (store.job_dir(job.job_id) / pipeline.LINK_FILE).write_text(link, encoding="utf-8")
    return store, job


# ---------------- el runner ----------------

def test_runner_downloads_scans_transcribes_and_cleans_up(tmp_path):
    store, job = make_job(tmp_path, client_ref="a014")
    stages = FakeStages()
    scanned = []
    result = pipeline.descargar_runner(job, store, stages, lambda p: scanned.append(p.name) or "off")

    folder = store.job_dir(job.job_id)
    assert result == "transcripcion.txt" and (folder / result).read_text() == "Hello there.\n"
    assert scanned == ["entrada.mp3"]  # el analisis ve el archivo ANTES de transcribir
    assert store.get(job.job_id).source_name == "a014__Bank_Loan_Basics.mp3"
    assert sorted(p.name for p in folder.iterdir()) == ["job.json", "log.txt", "transcripcion.txt"]  # sin audio ni enlace
    assert "[antivirus] proveedor: off (sin analisis)" in (folder / "log.txt").read_text()
    download, transcribe = stages.commands
    assert "yt_dlp" in download and download[-1] == LINK
    assert transcribe[1].endswith("01_transcribe.py") and Path(transcribe[2]).name == "entrada.mp3"


def test_download_is_anonymous_and_limited(tmp_path, monkeypatch):
    monkeypatch.setenv("MAX_UPLOAD_MB", "50")
    store, job = make_job(tmp_path)
    stages = FakeStages()
    pipeline.descargar_runner(job, store, stages, lambda p: "off")
    cmd = stages.commands[0]
    assert "--ignore-config" in cmd and "--no-playlist" in cmd and "-x" in cmd
    assert not any("cookie" in part.lower() for part in cmd)  # D25-3: sin cuenta ni cookies
    assert value_after(cmd, "--max-filesize") == "50M"
    assert value_after(cmd, "-o").endswith("entrada.%(ext)s")  # nombre fijo, el titulo no toca el disco


def test_runner_without_a_client_names_the_audio_by_title_only(tmp_path):
    store, job = make_job(tmp_path)
    pipeline.descargar_runner(job, store, FakeStages(title="¡Cómo pedir un préstamo!"), lambda p: "off")
    assert store.get(job.job_id).source_name == "Como_pedir_un_prestamo.mp3"


@pytest.mark.parametrize("stages, message", [
    (FakeStages(download_code=1), "La descarga fallo"),
    (FakeStages(download_code=pipeline.TIMEOUT_CODE), "La descarga fallo"),
    (FakeStages(leave_path_log=False), "no entrego ningun audio"),
    (FakeStages(audio_size=2 * MIB + 1), "supera el maximo de 2 MB"),
])
def test_runner_failures_leave_no_audio_behind(tmp_path, monkeypatch, stages, message):
    monkeypatch.setenv("MAX_UPLOAD_MB", "2")
    store, job = make_job(tmp_path)
    with pytest.raises(JobError, match=message):
        pipeline.descargar_runner(job, store, stages, lambda p: "off")
    names = {p.name for p in store.job_dir(job.job_id).iterdir()}
    assert names <= {"job.json", "log.txt"}, names  # ni audio, ni enlace, ni registros


def test_a_failed_download_never_reaches_whisper_or_the_scanner(tmp_path):
    store, job = make_job(tmp_path)
    stages = FakeStages(download_code=1)

    def scanner(path):
        raise AssertionError("no debe analizar")

    with pytest.raises(JobError):
        pipeline.descargar_runner(job, store, stages, scanner)
    assert len(stages.commands) == 1


def test_antivirus_rejection_stops_before_transcription_and_deletes_the_audio(tmp_path):
    store, job = make_job(tmp_path)
    stages = FakeStages()

    def infected(path):
        raise antivirus.AntivirusError("archivo sospechoso")

    with pytest.raises(JobError, match="Antivirus: archivo sospechoso"):
        pipeline.descargar_runner(job, store, stages, infected)
    assert len(stages.commands) == 1  # Whisper nunca corrio
    assert not (store.job_dir(job.job_id) / "entrada.mp3").exists()


def test_runner_needs_a_link(tmp_path):
    store, job = make_job(tmp_path, link=None)
    with pytest.raises(JobError, match="no tiene enlace"):
        pipeline.descargar_runner(job, store, FakeStages(), lambda p: "off")


@pytest.mark.parametrize("bad", ["http://youtu.be/x", "https://127.0.0.1/a", "https://a.com/x https://b.com/y"])
def test_runner_revalidates_the_link_it_reads_from_disk(tmp_path, bad):
    store, job = make_job(tmp_path, link=bad)
    stages = FakeStages()
    with pytest.raises(JobError):
        pipeline.descargar_runner(job, store, stages, lambda p: "off")
    assert stages.commands == []


def test_runner_with_the_default_scanner_honours_the_switch(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTIVIRUS_PROVIDER", "clamav")
    store, job = make_job(tmp_path)
    stages = FakeStages()
    with pytest.raises(JobError, match="etapa 25d"):
        pipeline.descargar_runner(job, store, stages)  # el scanner por defecto es el de verdad
    assert len(stages.commands) == 1


# ---------------- el endpoint ----------------

@pytest.fixture
def make_client(tmp_path):
    clients = []

    def factory(runner=None, start_worker=True):
        store = JobStore(tmp_path / "jobs")
        runners = {"descargar": runner or (lambda job, st: pipeline.descargar_runner(job, st, FakeStages(), lambda p: "off"))}
        client = TestClient(create_app(store=store, runners=runners, start_worker=start_worker))
        client.__enter__()
        clients.append(client)
        return client

    yield factory
    for client in clients:
        client.__exit__(None, None, None)


def wait_for(client, job_id, wanted, timeout=5.0):
    end = time.time() + timeout
    body = {}
    while time.time() < end:
        body = client.get(f"/jobs/{job_id}", headers=HEADERS).json()
        if body["status"] in wanted:
            return body
        time.sleep(0.02)
    raise AssertionError(f"no llego a {wanted}: {body}")


def test_requires_the_api_key(make_client, tmp_path):
    c = make_client()
    assert c.post(URL, json={"url": LINK}).status_code == 401
    assert c.post(URL, json={"url": LINK}, headers={"X-API-Key": "otra"}).status_code == 401
    assert list((tmp_path / "jobs").iterdir()) == []


def test_full_flow_link_to_transcript_and_pending(make_client):
    c = make_client()
    r = c.post(URL, json={"url": LINK, "client_ref": "a014", "language": "EN"}, headers=HEADERS)
    assert r.status_code == 202
    job_id = r.json()["job_id"]
    assert r.headers["location"] == f"/jobs/{job_id}"

    body = wait_for(c, job_id, {"succeeded", "failed"})
    assert body["status"] == "succeeded", body
    assert body["kind"] == "descargar" and body["client_ref"] == "a014" and body["language"] == "en"
    assert body["source_name"] == "a014__Bank_Loan_Basics.mp3"
    res = c.get(body["result_url"], headers=HEADERS)
    assert res.status_code == 200 and res.text == "Hello there.\n"
    assert f"transcripcion_{job_id}.txt" in res.headers["content-disposition"]

    pend = c.get("/jobs/pendientes", headers=HEADERS).json()  # igual que una transcripcion subida (D5-1)
    assert pend["count"] == 1 and pend["pending"][0]["source_name"] == "a014__Bank_Loan_Basics.mp3"


def test_the_job_folder_holds_only_the_link_while_queued(make_client, tmp_path):
    c = make_client(start_worker=False)
    job_id = c.post(URL, json={"url": LINK}, headers=HEADERS).json()["job_id"]
    folder = tmp_path / "jobs" / job_id
    assert sorted(p.name for p in folder.iterdir()) == ["enlace.txt", "job.json"]
    assert (folder / "enlace.txt").read_text() == LINK


def test_a_failed_download_is_reported_as_a_failed_job(make_client):
    def runner(job, store):
        return pipeline.descargar_runner(job, store, FakeStages(download_code=1), lambda p: "off")

    c = make_client(runner)
    job_id = c.post(URL, json={"url": LINK}, headers=HEADERS).json()["job_id"]
    body = wait_for(c, job_id, {"failed", "succeeded"})
    assert body["status"] == "failed" and "La descarga fallo" in body["error"]


@pytest.mark.parametrize("payload", [
    {},
    {"url": ""},
    {"url": "http://youtu.be/x"},
    {"url": "https://127.0.0.1/x"},
    {"url": "https://localhost/x"},
    {"url": "https://youtu.be/a https://youtu.be/b"},
    {"url": "no es un enlace"},
    {"url": LINK, "language": "ingles!"},
    {"url": LINK, "client_ref": "con espacios"},
    {"url": "https://x.com/" + "a" * 2100},
])
def test_bad_requests_are_422_and_create_nothing(make_client, tmp_path, payload):
    r = make_client().post(URL, json=payload, headers=HEADERS)
    assert r.status_code == 422, r.text
    assert list((tmp_path / "jobs").iterdir()) == []


def test_a_domain_pointing_to_a_private_network_is_422(make_client, monkeypatch, tmp_path):
    monkeypatch.setattr(links.socket, "getaddrinfo",
                        lambda host, port, type=0: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.1.5", port))])
    r = make_client().post(URL, json={"url": "https://parece-normal.com/a"}, headers=HEADERS)
    assert r.status_code == 422 and "privada" in r.json()["detail"]
    assert list((tmp_path / "jobs").iterdir()) == []


@pytest.mark.parametrize("name", ["virustotal", "clamav"])
def test_antivirus_not_implemented_is_503_before_downloading(make_client, monkeypatch, tmp_path, name):
    monkeypatch.setenv("ANTIVIRUS_PROVIDER", name)
    r = make_client().post(URL, json={"url": LINK}, headers=HEADERS)
    assert r.status_code == 503 and "todavia no esta implementado" in r.json()["detail"]
    assert list((tmp_path / "jobs").iterdir()) == []


def test_a_misspelled_antivirus_switch_is_503_not_a_silent_skip(make_client, monkeypatch):
    monkeypatch.setenv("ANTIVIRUS_PROVIDER", "virustota")
    r = make_client().post(URL, json={"url": LINK}, headers=HEADERS)
    assert r.status_code == 503 and "debe ser uno de" in r.json()["detail"]


def test_armar_accepts_a_downloaded_transcription_as_source_job(make_client):
    c = make_client()
    job_id = c.post(URL, json={"url": LINK, "client_ref": "a014"}, headers=HEADERS).json()["job_id"]
    wait_for(c, job_id, {"succeeded"})
    body = {"sentences": "@deck: aula\nHello there. | Hola.\n", "source_job": job_id, "client_ref": "a014"}
    r = c.post("/jobs/armar", json=body, headers=HEADERS)  # no hay runner de 'armar' aqui: solo importa que se acepte
    assert r.status_code == 202, r.text
