# Anki Daily Cards

[Español](README.es.md)

Local, GPU-accelerated service that turns English audio, video or text into Anki decks (`.apkg`): each card has an English sentence, its Spanish translation and natural-voice audio.

> **Status: early development.** Phase 1 is a local FastAPI service (`/health` works; the processing endpoints are not built yet). A full README and technical documentation will be published later.

## Development quick start

Windows, PowerShell, from the project root (Python 3.12 and [uv](https://docs.astral.sh/uv/) required):

```powershell
uv sync
uv run pytest
uv run uvicorn service.main:app --host 127.0.0.1 --port 8000
```

Then open <http://127.0.0.1:8000/health>.

## License

Copyright (c) 2026 Abiezer Peguero. **All rights reserved.** No permission is granted to use, copy, modify or redistribute this code. See [LICENSE](LICENSE).

Third-party components keep their own licenses: see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
