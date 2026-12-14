# SHADOW Changelog

## [0.1.0-phase1] - 2026-12-12
### Added (Phase 1 — Foundation)
- Project directory structure for Windows 11 (primary) and Windows 10 22H2 (legacy).
- Hash-verified `requirements.txt` compiled against PyPI for Python 3.15.3.
- Configuration subsystem (`config/config.json`, `config/apps.json`, `config/packages.json`, `config/config_manager.py`).
- Single SQLite WAL connection factory (`backend/memory/database.py`) enforcing `PRAGMA journal_mode=WAL` and `PRAGMA busy_timeout=5000`.
- Rotating secret-safe logger (`backend/recovery/logger.py`) with mandatory regex redaction including tracebacks.
- Localhost-authenticated FastAPI/Uvicorn server (`server.py`, `backend/api/routes.py`, `backend/api/websocket.py`) with exit-code-42 reload and OS profile detection.
- First-run bootstrap (`setup.py`) and identity-verified process lifecycle scripts (`Start_Shadow.bat`, `Stop_Shadow.bat`).
- Zero-CDN offline desktop HUD (`frontend/`) with locally bundled Three.js `0.160.1` and static `fallback.html`.
- `docs/MASTER_PROMPT.md` and Phase 1 unit + manual test suites.
