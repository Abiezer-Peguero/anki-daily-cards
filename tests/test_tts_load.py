"""Pruebas del cargador de Kokoro (sin GPU ni kokoro: se usan clases falsas)."""
from huggingface_hub.errors import LocalEntryNotFoundError

from anki_pipeline.tts import (KOKORO_MODEL_FILE, KOKORO_REPO, kokoro_required_files, load_kokoro,
                               resolve_kokoro_files)

VOICE = "af_heart,af_bella"


class FakeDownload:
    """Sustituto de hf_hub_download: registra cada llamada y finge que ciertos archivos no estan en disco."""

    def __init__(self, missing=()):
        self.calls = []
        self.missing = set(missing)

    def __call__(self, repo_id, filename, **kwargs):
        self.calls.append({"repo_id": repo_id, "filename": filename, **kwargs})
        if kwargs.get("local_files_only") and filename in self.missing:
            raise LocalEntryNotFoundError("no esta en cache")
        return f"/cache/{filename}"


class FakeModel:
    instances = []

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.device = None
        self.evaluated = False
        FakeModel.instances.append(self)

    def to(self, device):
        self.device = device
        return self

    def eval(self):
        self.evaluated = True
        return self


class FakePipeline:
    instances = []

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.voices = {}
        FakePipeline.instances.append(self)


def setup_function():
    FakeModel.instances = []
    FakePipeline.instances = []


def load(download, voice=VOICE):
    return load_kokoro(FakePipeline, FakeModel, voice, "a", download=download,
                       load_pack=lambda path: f"pack:{path}", device="cpu")


def test_required_files_cover_config_model_and_every_voice():
    assert kokoro_required_files(VOICE) == [
        "config.json", KOKORO_MODEL_FILE, "voices/af_heart.pt", "voices/af_bella.pt"]
    assert kokoro_required_files("af_heart") == ["config.json", KOKORO_MODEL_FILE, "voices/af_heart.pt"]


def test_resolve_returns_none_when_any_file_is_missing():
    assert resolve_kokoro_files(VOICE, download=FakeDownload(missing={"voices/af_bella.pt"})) is None
    assert resolve_kokoro_files(VOICE, download=FakeDownload()) is not None


def test_loads_from_disk_only_when_everything_is_cached():
    dl = FakeDownload()
    pipe = load(dl)
    assert len(dl.calls) == 4 and all(c["local_files_only"] is True for c in dl.calls)  # nunca toca la red
    assert len(FakeModel.instances) == 1 and len(FakePipeline.instances) == 1
    model = FakeModel.instances[0]
    assert model.kwargs == {"repo_id": KOKORO_REPO, "config": "/cache/config.json",
                            "model": f"/cache/{KOKORO_MODEL_FILE}"}
    assert model.device == "cpu" and model.evaluated is True
    assert pipe.kwargs["model"] is model and pipe.kwargs["lang_code"] == "a"
    # las voces quedan precargadas con el nombre que kokoro busca en su cache, asi no descarga nada
    assert pipe.voices == {"af_heart": "pack:/cache/voices/af_heart.pt", "af_bella": "pack:/cache/voices/af_bella.pt"}


def test_falls_back_to_the_normal_download_path_if_a_file_is_missing(capsys):
    pipe = load(FakeDownload(missing={KOKORO_MODEL_FILE}))
    assert FakeModel.instances == []  # no se construyo el modelo a mano
    assert pipe.kwargs == {"lang_code": "a", "repo_id": KOKORO_REPO}  # kokoro baja lo que falte
    assert pipe.voices == {}
    assert "descargandolos" in capsys.readouterr().out


def test_single_voice_works():
    dl = FakeDownload()
    pipe = load(dl, voice="af_heart")
    assert len(dl.calls) == 3
    assert list(pipe.voices) == ["af_heart"]
