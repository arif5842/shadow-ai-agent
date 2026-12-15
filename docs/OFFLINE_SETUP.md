# SHADOW Offline Setup & Bundled Assets Guide

SHADOW is offline-capable by design. All UI scripts, CSS, fonts fallback, and core local tools run from `127.0.0.1:8765` with zero CDN dependencies.

## 1. Bundled Browser Assets (`frontend/`)
- Primary renderer: Native 2D Canvas particle sphere + terrain wireframe in [app.js](file:///c:/Shadow/frontend/js/app.js) (`#03080d` / `#bff5ff` / `#66dbfa` / `#ffc27c`), plus static [fallback.html](file:///c:/Shadow/frontend/fallback.html).
- Bundled vendor script kept for compatibility: [three.min.js](file:///c:/Shadow/frontend/vendor/three.min.js) (`0.160.1`, `669,884` bytes).
  - **Verified SHA-256:** `170C6789F43217C96B3170F4B42FAFE135DE7F7CD48497A4218F9757EE1D49FA`
  - **Re-verify locally in PowerShell:**
    ```powershell
    (Get-FileHash c:\Shadow\frontend\vendor\three.min.js -Algorithm SHA256).Hash
    ```

## 2. Offline Speech-to-Text Model (Vosk)
- **Primary offline language scope:** Hindi and Hinglish (`vosk-model-small-hi-0.22`, ~42 MB).
- **Target directory:** `backend/voice/models/vosk-model-small-hi-0.22/`
- **Current repo status (test-blocked for offline Vosk mic round-trip):** `backend/voice/models/` is intentionally empty until you explicitly download & verify the archive (`vosk==0.3.45` and `sounddevice==0.5.6` are already installed in `.venv`).
- **Manual bundle steps (verify SHA-256 on your machine at install time):**
  1. Download `vosk-model-small-hi-0.22.zip` from official AlphaCephei model index (`https://alphacephei.com/vosk/models` — verify checksum at install time).
  2. Compute SHA-256 before extracting:
     ```powershell
     Get-FileHash .\vosk-model-small-hi-0.22.zip -Algorithm SHA256
     ```
  3. Extract into `c:\Shadow\backend\voice\models\vosk-model-small-hi-0.22\`.
- **Optional English / Urdu voice models:** Not bundled by default. Urdu in Settings enables Urdu **script text input** only unless a tested Urdu Vosk model is installed under `backend/voice/models/`.

## 3. Local LLM via Ollama (8 GB RAM Target — `<= 3B` Cap)
SHADOW never auto-installs Ollama or pulls models silently.
- **Install Ollama manually via winget:**
  ```powershell
  winget install Ollama.Ollama
  ```
- **Pull approved `<= 3B` models manually:**
  ```powershell
  ollama pull llama3.2:1b
  ollama pull qwen2.5-coder:1.5b
  # Optional 3B fallback only when free RAM >= 4 GB:
  ollama pull qwen2.5:3b
  ```
- **Observed on target PC (`10.0.26300`):** `llama3.2:1b` (`1.3 GB`) and `qwen2.5-coder:1.5b` (`986 MB`) present in Ollama local store.
- SHADOW unloads Ollama models (`keep_alive=0`) after idle `> 300s` or when free RAM drops below `1 GB`.

## 4. What Works Offline vs What Needs Internet

| Feature | Offline (`OFFLINE` Mode) | Needs Internet (`ONLINE` / `AUTOMATIC`) |
| :--- | :--- | :--- |
| Spatial HUD & 7+ panels | Yes (`127.0.0.1:8765`, zero CDN) | — |
| Fast-path PC commands (`< 200 ms`) | Yes (`psutil`, apps, files, media, lock, stats) | — |
| Local AI Chat & Coding | Yes (`Ollama` `llama3.2:1b` / `qwen2.5-coder:1.5b`) | Cloud providers (`Gemini`, `NVIDIA NIM`, `Groq`) |
| Voice Output (TTS) | Yes (Windows SAPI5 local fallback) | `edge-tts` (`hi-IN-MadhurNeural`, 2-fail breaker -> SAPI5) |
| Voice Input (STT) | Yes once `vosk-model-small-hi-0.22` is extracted + `sounddevice` | Chrome/Edge Web Speech API (`hi-IN` / `en-IN`) |
| Local Screenshot Capture | Yes (`mss`, saved to `workspace/screenshots/`) | Cloud screen analysis (`Level 2` confirmation mandatory) |
| Package Installation | Allowlisted cached wheels only (`config/packages.json`) | PyPI install with `--require-hashes` |
| Staged Self-Evolution & Ledger | Yes (fully local HMAC-SHA256 + `backups/`) | — |
