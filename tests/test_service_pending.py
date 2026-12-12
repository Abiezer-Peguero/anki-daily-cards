"""Pruebas de las transcripciones pendientes y del emparejamiento del .txt de oraciones (D5-1, D5-2). Sin red ni disco."""
import json

import pytest

from service import pending
from service.jobs import FAILED, QUEUED, RUNNING, SUCCEEDED, Job, JobStore

_n = 0


def tr(name, client="a014", status=SUCCEEDED, when="2026-12-01T10:00:00+00:00", source_name="__same__"):
    """Una transcripcion de prueba. source_name='__same__' usa 'name'; None simula un trabajo viejo sin nombre."""
    global _n
    _n += 1
    return Job(job_id=f"job_{_n:012x}", kind="transcribir", status=status, client_ref=client,
               source_name=name if source_name == "__same__" else source_name,
               created_at=when, finished_at=when)


def armed(source, status=SUCCEEDED):
    global _n
    _n += 1
    return Job(job_id=f"job_{_n:012x}", kind="armar", status=status, source_job=source.job_id)


# ------------------------------------------------------------------ nombres
@pytest.mark.parametrize("raw, key", [
    ("prueba01__bank-loan.mp3", "prueba01__bank-loan"),
    ("Prueba01__Bank-Loan.TXT", "prueba01__bank-loan"),
    ("C:\\Users\\yo\\a014__tema.txt", "a014__tema"),
    ("carpeta/a014__tema.txt", "a014__tema"),
    ("a014__v1.2.txt", "a014__v1.2"),
    ("", ""), (None, ""),
])
def test_name_key_ignores_extension_case_and_folders(raw, key):
    assert pending.name_key(raw) == key


def test_clean_name_keeps_only_the_file_name_and_caps_the_length():
    assert pending.clean_name("C:\\a\\b\\x.mp3") == "x.mp3"
    assert pending.clean_name("   ") is None and pending.clean_name(None) is None
    assert len(pending.clean_name("x" * 500 + ".mp3")) == pending.MAX_NAME_CHARS


# ------------------------------------------------------------------ list_pending (D5-1-def)
def test_only_finished_transcriptions_with_a_saved_name_are_pending():
    ok = tr("a.mp3")
    jobs = [ok, tr("b.mp3", status=FAILED), tr("c.mp3", status=RUNNING), tr("d.mp3", status=QUEUED),
            tr("viejo", source_name=None),  # trabajo anterior a 5a: no guarda el nombre del audio
            Job(job_id="job_" + "9" * 12, kind="armar", status=SUCCEEDED)]
    assert pending.list_pending(jobs) == [ok]


def test_a_pending_transcription_has_no_deadline():
    very_old = tr("a.mp3", when="2020-01-01T00:00:00+00:00")
    assert pending.list_pending([very_old]) == [very_old]


def test_a_successful_armar_consumes_only_its_own_transcription():
    one, two = tr("a014__uno.mp3"), tr("a014__dos.mp3")  # el MISMO cliente con dos audios
    assert pending.list_pending([one, two, armed(one)]) == [two]


@pytest.mark.parametrize("status, consumes", [(SUCCEEDED, True), (RUNNING, True), (QUEUED, True), (FAILED, False)])
def test_which_armar_states_consume_a_transcription(status, consumes):
    t = tr("a.mp3")
    assert (pending.list_pending([t, armed(t, status)]) == []) is consumes


def test_pending_come_newest_first():
    old = tr("viejo.mp3", when="2026-12-01T10:00:00+00:00")
    new = tr("nuevo.mp3", when="2026-12-05T10:00:00+00:00")
    assert pending.list_pending([old, new]) == [new, old]


# ------------------------------------------------------------------ D5-6: el mismo contenido transcrito varias veces
def test_using_one_transcription_also_uses_the_older_copies_of_the_same_audio_and_client():
    old = tr("a014__tema.mp3", when="2026-12-01T10:00:00+00:00")
    mid = tr("a014__tema.mp3", when="2026-12-01T10:01:00+00:00")
    new = tr("a014__tema.mp3", when="2026-12-01T10:02:00+00:00")
    assert pending.list_pending([old, mid, new, armed(new)]) == []


def test_a_newer_transcription_of_the_same_audio_stays_pending():
    used = tr("a014__tema.mp3", when="2026-12-01T10:00:00+00:00")
    later = tr("a014__tema.mp3", when="2026-12-05T10:00:00+00:00")
    assert pending.list_pending([used, later, armed(used)]) == [later]


def test_the_same_audio_name_of_another_client_or_another_audio_is_not_touched():
    mine = tr("a014__tema.mp3", client="a014", when="2026-12-02T10:00:00+00:00")
    other_client = tr("a014__tema.mp3", client="b002", when="2026-12-01T10:00:00+00:00")
    other_audio = tr("a014__otro.mp3", client="a014", when="2026-12-01T10:00:00+00:00")
    assert sorted(j.job_id for j in pending.list_pending([mine, other_client, other_audio, armed(mine)])) == \
        sorted([other_client.job_id, other_audio.job_id])


def test_a_failed_armar_frees_every_copy():
    old, new = tr("a014__tema.mp3", when="2026-12-01T10:00:00+00:00"), tr("a014__tema.mp3", when="2026-12-02T10:00:00+00:00")
    assert len(pending.list_pending([old, new, armed(new, FAILED)])) == 2


def test_the_name_still_finds_the_newest_copy_after_they_were_all_used():
    old, new = tr("a014__tema.mp3", when="2026-12-01T10:00:00+00:00"), tr("a014__tema.mp3", when="2026-12-02T10:00:00+00:00")
    m = pending.match_document("a014__tema.txt", None, [old, new, armed(new)])
    assert (m.status, m.source_job, m.already_armed) == ("name", new.job_id, True)


# ------------------------------------------------------------------ match_document (D5-2)
def test_match_by_file_name_gives_the_client_and_the_job():
    t, other = tr("prueba01__bank-loan.mp3", client="prueba01"), tr("a014__otro.mp3", client="a014")
    m = pending.match_document("prueba01__bank-loan.txt", None, [other, t])
    assert (m.status, m.client_ref, m.source_job, m.already_armed) == ("name", "prueba01", t.job_id, False)


def test_name_wins_over_the_caption():
    t, other = tr("a014__tema.mp3", client="a014"), tr("b002__tema2.mp3", client="b002")
    m = pending.match_document("a014__tema.txt", "b002", [t, other])
    assert m.status == "name" and m.client_ref == "a014"


def test_same_name_twice_points_to_the_newest():
    old = tr("a014__tema.mp3", when="2026-12-01T10:00:00+00:00")
    new = tr("a014__tema.mp3", when="2026-12-02T10:00:00+00:00")
    assert pending.match_document("a014__tema.txt", None, [old, new]).source_job == new.job_id


def test_a_name_whose_transcription_was_already_used_keeps_the_same_client():
    """El operador reenvia el archivo corregido: sigue siendo de a014 aunque haya OTRA pendiente de b002."""
    used, other = tr("a014__tema.mp3", client="a014"), tr("b002__otro.mp3", client="b002")
    m = pending.match_document("a014__tema.txt", None, [used, other, armed(used)])
    assert (m.status, m.client_ref, m.source_job, m.already_armed) == ("name", "a014", used.job_id, True)


def test_a_pending_one_is_preferred_to_a_used_one_with_the_same_name():
    used = tr("a014__tema.mp3", when="2026-12-01T10:00:00+00:00")
    fresh = tr("a014__tema.mp3", when="2026-12-03T10:00:00+00:00")
    m = pending.match_document("a014__tema.txt", None, [used, fresh, armed(used)])
    assert m.source_job == fresh.job_id and m.already_armed is False


def test_caption_is_the_client_when_the_name_does_not_match():
    t, other = tr("a014__tema.mp3", client="a014"), tr("b002__x.mp3", client="b002")
    m = pending.match_document("oraciones.txt", "B002", [t, other])
    assert (m.status, m.client_ref, m.source_job) == ("caption", "b002", other.job_id)


def test_caption_for_a_client_without_pending_arms_for_that_client_with_no_job():
    m = pending.match_document("oraciones.txt", "z999", [tr("a014__tema.mp3")])
    assert (m.status, m.client_ref, m.source_job) == ("caption", "z999", None)


def test_caption_with_several_pending_of_that_client_is_ambiguous():
    jobs = [tr("a014__uno.mp3"), tr("a014__dos.mp3")]
    m = pending.match_document("oraciones.txt", "a014", jobs)
    assert m.status == "ambiguous" and sorted(m.candidates) == ["a014__dos.mp3", "a014__uno.mp3"]


def test_a_caption_that_is_not_a_client_name_is_reported():
    assert pending.match_document("x.txt", "hola, esto es mio", [tr("a.mp3")]).status == "bad_caption"


def test_the_only_pending_one_is_used_without_any_hint():
    t = tr("a014__tema.mp3", client="a014")
    m = pending.match_document("oraciones.txt", None, [t])
    assert (m.status, m.client_ref, m.source_job) == ("single", "a014", t.job_id)


def test_several_pending_and_no_hint_is_ambiguous_and_lists_the_names_newest_first():
    jobs = [tr("viejo.mp3", when="2026-12-01T10:00:00+00:00"), tr("nuevo.mp3", when="2026-12-02T10:00:00+00:00")]
    m = pending.match_document("oraciones.txt", None, jobs)
    assert (m.status, m.client_ref, m.source_job, m.candidates) == ("ambiguous", None, None, ["nuevo.mp3", "viejo.mp3"])


def test_the_list_of_candidates_is_capped():
    jobs = [tr(f"a{i}.mp3", when=f"2026-12-01T10:{i:02d}:00+00:00") for i in range(25)]
    assert len(pending.match_document("x.txt", None, jobs).candidates) == pending.MAX_CANDIDATES


def test_nothing_pending_arms_without_client():
    m = pending.match_document("oraciones.txt", None, [])
    assert (m.status, m.client_ref, m.source_job) == ("none", None, None)


def test_an_empty_caption_is_the_same_as_no_caption():
    t = tr("a.mp3")
    assert pending.match_document("x.txt", "   ", [t]).status == "single"


def test_a_pending_without_client_matches_by_name_with_no_client():
    t = tr("sin-cliente.mp3", client=None)
    m = pending.match_document("sin-cliente.txt", None, [t])
    assert (m.status, m.client_ref, m.source_job) == ("name", None, t.job_id)


# ------------------------------------------------------------------ los campos nuevos en el store
def test_new_fields_are_saved_in_job_json_and_survive_a_reload(tmp_path):
    store = JobStore(tmp_path)
    t = store.create("transcribir", client_ref="a014", source_name="a014__tema.mp3")
    store.update(t.job_id, status=SUCCEEDED)
    a = store.create("armar", source_job=t.job_id)
    saved = json.loads((tmp_path / t.job_id / "job.json").read_text(encoding="utf-8"))
    assert saved["source_name"] == "a014__tema.mp3"
    again = JobStore(tmp_path)
    assert again.get(t.job_id).source_name == "a014__tema.mp3" and again.get(a.job_id).source_job == t.job_id


def test_a_job_json_from_before_5a_still_loads(tmp_path):
    store = JobStore(tmp_path)
    job = store.create("transcribir", client_ref="prueba01")
    path = tmp_path / job.job_id / "job.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    del data["source_name"], data["source_job"]  # asi eran los job.json anteriores
    data["status"] = SUCCEEDED
    path.write_text(json.dumps(data), encoding="utf-8")
    old = JobStore(tmp_path).get(job.job_id)
    assert old.source_name is None and old.source_job is None
    assert pending.list_pending(JobStore(tmp_path).all_jobs()) == []  # sin nombre guardado no cuenta como pendiente


def test_all_jobs_returns_copies(tmp_path):
    store = JobStore(tmp_path)
    store.create("armar")
    store.all_jobs()[0].status = "roto"
    assert store.all_jobs()[0].status == QUEUED
