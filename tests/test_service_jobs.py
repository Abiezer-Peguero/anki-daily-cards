"""Pruebas del store de trabajos y del worker (sin GPU: se usan runners falsos)."""
import threading
import time

import pytest

from service.jobs import FAILED, QUEUED, RUNNING, SUCCEEDED, JobStore, is_valid_job_id
from service.worker import JobError, Worker


def wait_status(store, job_id, wanted, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        job = store.get(job_id)
        if job.status in wanted:
            return job
        time.sleep(0.01)
    raise AssertionError(f"el trabajo {job_id} no llego a {wanted}; estado: {store.get(job_id).status}")


def test_create_persists_job_json_and_folder(tmp_path):
    store = JobStore(tmp_path)
    job = store.create("armar", deck="aula", n_sentences=3, client_ref="alumno_1")
    assert is_valid_job_id(job.job_id)
    assert job.status == QUEUED
    assert (tmp_path / job.job_id / "job.json").is_file()
    assert store.get(job.job_id).client_ref == "alumno_1"


def test_each_job_gets_its_own_folder(tmp_path):
    store = JobStore(tmp_path)
    a, b = store.create("armar"), store.create("armar")
    assert a.job_id != b.job_id
    assert store.job_dir(a.job_id) != store.job_dir(b.job_id)


def test_invalid_ids_are_rejected(tmp_path):
    store = JobStore(tmp_path)
    for bad in ("../x", "job_123", "job_" + "g" * 12, "", "job_abcdefabcdef/.."):
        assert store.get(bad) is None
        with pytest.raises(ValueError):
            store.job_dir(bad)


def test_reload_keeps_finished_and_fails_interrupted_jobs(tmp_path):
    store = JobStore(tmp_path)
    done = store.create("armar")
    store.update(done.job_id, status=SUCCEEDED, result_file="mazo.apkg")
    interrupted = store.create("armar")
    store.update(interrupted.job_id, status=RUNNING)
    queued = store.create("armar")

    again = JobStore(tmp_path)
    assert again.get(done.job_id).status == SUCCEEDED
    for job_id in (interrupted.job_id, queued.job_id):
        job = again.get(job_id)
        assert job.status == FAILED
        assert "reinicio" in job.error
        assert job.finished_at is not None


def test_worker_success_sets_result_and_times(tmp_path):
    store = JobStore(tmp_path)
    worker = Worker(store, {"armar": lambda job, st: "mazo.apkg"})
    worker.start()
    try:
        job = store.create("armar")
        worker.submit(job.job_id)
        done = wait_status(store, job.job_id, {SUCCEEDED, FAILED})
    finally:
        worker.stop()
    assert done.status == SUCCEEDED
    assert done.result_file == "mazo.apkg"
    assert done.started_at and done.finished_at


def test_worker_jobError_and_unexpected_errors_mark_failed_and_worker_survives(tmp_path):
    store = JobStore(tmp_path)

    def runner(job, st):
        if job.client_ref == "controlado":
            raise JobError("fallo controlado")
        if job.client_ref == "raro":
            raise RuntimeError("boom")
        return "mazo.apkg"

    worker = Worker(store, {"armar": runner})
    worker.start()
    try:
        ids = {}
        for ref in ("controlado", "raro", "bueno"):
            ids[ref] = store.create("armar", client_ref=ref).job_id
            worker.submit(ids[ref])
        wait_status(store, ids["bueno"], {SUCCEEDED, FAILED})
    finally:
        worker.stop()
    assert store.get(ids["controlado"]).status == FAILED
    assert store.get(ids["controlado"]).error == "fallo controlado"
    assert store.get(ids["raro"]).status == FAILED
    assert "RuntimeError: boom" in store.get(ids["raro"]).error
    assert store.get(ids["bueno"]).status == SUCCEEDED  # el worker siguio vivo


def test_unknown_kind_fails_cleanly(tmp_path):
    store = JobStore(tmp_path)
    worker = Worker(store, {})
    worker.start()
    try:
        job = store.create("desconocido")
        worker.submit(job.job_id)
        done = wait_status(store, job.job_id, {SUCCEEDED, FAILED})
    finally:
        worker.stop()
    assert done.status == FAILED and "runner" in done.error


def test_only_one_job_runs_at_a_time_and_in_order(tmp_path):
    store = JobStore(tmp_path)
    lock = threading.Lock()
    state = {"now": 0, "max": 0, "order": []}

    def runner(job, st):
        with lock:
            state["now"] += 1
            state["max"] = max(state["max"], state["now"])
            state["order"].append(job.job_id)
        time.sleep(0.05)
        with lock:
            state["now"] -= 1
        return "mazo.apkg"

    worker = Worker(store, {"armar": runner})
    worker.start()
    try:
        ids = [store.create("armar").job_id for _ in range(4)]
        for job_id in ids:
            worker.submit(job_id)
        wait_status(store, ids[-1], {SUCCEEDED, FAILED})
    finally:
        worker.stop()
    assert state["max"] == 1
    assert state["order"] == ids


def test_discard_removes_job_from_memory_and_disk(tmp_path):
    store = JobStore(tmp_path)
    job = store.create("transcribir", input_file="entrada.mp3")
    (store.job_dir(job.job_id) / "entrada.mp3").write_bytes(b"x")
    store.discard(job.job_id)
    assert store.get(job.job_id) is None
    assert not store.job_dir(job.job_id).exists()
    assert not any(tmp_path.iterdir())


def test_reload_deletes_the_uploaded_audio_of_interrupted_jobs(tmp_path):
    store = JobStore(tmp_path)
    job = store.create("transcribir", language="en", input_file="entrada.mp3")
    audio = store.job_dir(job.job_id) / "entrada.mp3"
    audio.write_bytes(b"audio privado")
    store.update(job.job_id, status=RUNNING)

    again = JobStore(tmp_path)
    assert again.get(job.job_id).status == FAILED
    assert not audio.exists()  # no queda audio huerfano


def test_job_json_from_older_versions_still_loads(tmp_path):
    import json

    store = JobStore(tmp_path)
    job = store.create("armar", deck="aula")
    meta = store.job_dir(job.job_id) / "job.json"
    data = json.loads(meta.read_text(encoding="utf-8"))
    data.pop("language"), data.pop("input_file")  # como lo escribio el hito 1
    meta.write_text(json.dumps(data), encoding="utf-8")
    assert JobStore(tmp_path).get(job.job_id).language is None
