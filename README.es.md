# Anki Daily Cards

[English](README.md)

Servicio local, acelerado por GPU, que convierte audio, video o texto en inglés en mazos de Anki (`.apkg`): cada tarjeta lleva una oración en inglés, su traducción al español y audio con voz natural.

> **Estado: desarrollo temprano.** La Fase 1 es un servicio FastAPI local (`/health` funciona; los endpoints de procesamiento aún no existen). El README completo y la documentación técnica se publicarán más adelante.

## Inicio rápido de desarrollo

Windows, PowerShell, desde la raíz del proyecto (requiere Python 3.12 y [uv](https://docs.astral.sh/uv/)):

```powershell
uv sync
uv run pytest
uv run uvicorn service.main:app --host 127.0.0.1 --port 8000
```

Luego abre <http://127.0.0.1:8000/health>.

## Licencia

Copyright (c) 2026 Abiezer Peguero. **Todos los derechos reservados.** No se concede permiso para usar, copiar, modificar ni redistribuir este código. Ver [LICENSE](LICENSE) (en inglés).

Los componentes de terceros conservan sus propias licencias: ver [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
