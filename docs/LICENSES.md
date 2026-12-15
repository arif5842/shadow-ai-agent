# SHADOW Third-Party Licenses Inventory

License metadata below was verified directly from installed distributions inside `c:\Shadow\.venv` via `importlib.metadata`, plus the bundled frontend asset manifest. Note: Packages whose wheel metadata reports `UNKNOWN` or copyleft terms are flagged explicitly.

## 1. Frontend Bundled Asset
- **Three.js (`0.160.1`)** — `frontend/vendor/three.min.js` — **MIT** (kept bundled for compatibility; primary HUD uses native 2D Canvas).

## 2. Python Runtime Dependencies (`.venv`, Python 3.15.3)

| Package | Version | Verified License (`importlib.metadata`) |
| :--- | :--- | :--- |
| `fastapi` | `0.168.0` | MIT |
| `starlette` | `1.10.0` | BSD-3-Clause |
| `uvicorn` | `0.56.0` | BSD-3-Clause |
| `pydantic` / `pydantic_core` | `2.14.4` / `2.50.5` | MIT / MIT |
| `httpx` / `httpcore` | `0.29.0` / `1.0.9` | BSD-3-Clause |
| `google-genai` | `3.9.0` | Apache-2.0 |
| `google-auth` | `2.63.5` | Apache 2.0 |
| `aiohttp` | `3.14.5` | Apache-2.0 AND MIT |
| `cryptography` | `51.0.1` | Apache-2.0 OR BSD-3-Clause |
| `keyring` | `25.7.0` | MIT |
| `psutil` | `7.2.2` | BSD-3-Clause |
| `mss` | `10.2.0` | MIT License |
| `pillow` | `13.0.0` | MIT-CMU |
| `PyAutoGUI` / `PyGetWindow` / `PyRect` | `0.9.54` / `0.0.9` / `0.2.0` | BSD / BSD / BSD |
| `PyScreeze` / `pytweening` / `pyperclip` | `1.0.1` / `1.2.0` / `1.11.0` | MIT / MIT / BSD |
| `MouseInfo` | `0.1.3` | GPLv3+ *(transitive via PyAutoGUI — verify redistribution terms if packaging binaries)* |
| `pynput` | `1.8.2` | LGPLv3 |
| `edge-tts` | `7.4.2` | LGPL-3.0-only AND MIT |
| `pyttsx3` | `2.99` | MPL-2.0 |
| `comtypes` / `sounddevice` | `1.5.0` / `0.5.6` | MIT / MIT |
| `vosk` | `0.3.45` | `UNKNOWN` in wheel metadata *(upstream Kaldi/Alphacephei repository uses Apache-2.0 — verify at install time)* |
| `pywin32` / `pypiwin32` | `312` / `223` | PSF / `UNKNOWN` in wheel metadata |
| `pywin32-ctypes` | `0.2.3` | BSD-3-Clause |
| `pandas` / `numpy` / `openpyxl` | `3.1.2` / `2.5.5` / `3.1.5` | BSD-3-Clause / BSD-3-Clause & MIT & Zlib & 0BSD & CC0-1.0 / MIT |
| `jsonschema` / `referencing` | `4.26.0` / `0.37.0` | MIT / MIT |
| `python-dotenv` / `python-multipart` | `1.2.4` / `0.0.34` | BSD-3-Clause / Apache-2.0 |
| `requests` / `urllib3` / `certifi` | `2.34.2` / `2.8.0` / `2026.11.20` | Apache-2.0 / MIT / MPL-2.0 |
| `pytest` / `pluggy` / `anyio` | `9.2.0` / `1.7.0` / `4.16.0` | MIT / MIT / MIT |
| `websockets` / `h11` / `tenacity` / `click` | `17.4` / `0.16.0` / `9.1.4` / `8.5.1` | BSD-3-Clause / MIT / Apache 2.0 / BSD-3-Clause |
| `cffi` / `pycparser` | `2.1.1` / `3.12` | MIT-0 / BSD-3-Clause |
