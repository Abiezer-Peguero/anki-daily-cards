"""Servicio local del negocio. Fase 1: solo /health (comprobar que arranca y que n8n lo alcanza).

Arrancar (desde la raiz del proyecto):
    uv run uvicorn service.main:app --host 127.0.0.1 --port 8000
Documentacion interactiva: http://127.0.0.1:8000/docs
"""
from datetime import datetime, timezone

from fastapi import FastAPI

app = FastAPI(title="Anki Pipeline Service", version="0.1.0")


@app.get("/health")
def health() -> dict:
    """Responde 'ok' si el servicio esta vivo. No toca la GPU ni carga modelos."""
    return {
        "status": "ok",
        "service": "anki-pipeline",
        "time_utc": datetime.now(timezone.utc).isoformat(),
    }
