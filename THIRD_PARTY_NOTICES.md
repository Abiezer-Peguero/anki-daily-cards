# Third-party notices

This project uses the components below. They keep their own licenses and are not covered by this project's `LICENSE`. Nothing listed here is copied into this repository except the spaCy model wheel in `vendor/`; everything else is installed from package indexes (`uv sync`) or downloaded at run time.

Licenses were read from each package's installed metadata or from the official model page on 2026-12-03.

| Component | Use | License |
| --- | --- | --- |
| Kokoro (`kokoro`, `misaki`) | Text-to-speech library | Apache-2.0 |
| Kokoro-82M weights | TTS model | Apache-2.0 |
| faster-whisper, CTranslate2 | Transcription engine | MIT |
| Whisper large-v3 (Systran conversion) | Transcription model | MIT |
| spaCy | Used by Kokoro's G2P | MIT |
| `en_core_web_sm` 3.8.0 (wheel in `vendor/`) | spaCy English model | MIT |
| genanki | `.apkg` builder | MIT |
| yt-dlp | Media download | Unlicense |
| FastAPI | Local API | MIT |
| uvicorn | ASGI server | BSD-3-Clause |
| httpx | HTTP client | BSD-3-Clause |
| python-multipart | Parses file uploads for the API | Apache-2.0 |
| psycopg | PostgreSQL client | LGPL-3.0-only |
| PyTorch | Deep learning runtime | Apache-2.0, BSD and MIT components |
| soundfile, python-dotenv | Audio I/O, `.env` loading | BSD-3-Clause |
| imageio-ffmpeg (wrapper) | Provides ffmpeg | BSD-2-Clause |

## Items to note

- **ffmpeg binary.** The binary bundled by `imageio-ffmpeg` is a build configured with `--enable-gpl --enable-version3` (GPL v3). This repository does not distribute it; it is installed on the user's machine by `uv sync`.
- **psycopg** is LGPL-3.0 and is installed from PyPI, not copied here.
