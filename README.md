# SHADOW — Offline-Capable Windows Desktop AI Assistant (`v1.0.0`)

SHADOW is a Windows 11 (primary) / Windows 10 22H2 (legacy) local-first AI desktop assistant running strictly on `127.0.0.1:8765` with a Spatial Intelligence Console HUD (2D Canvas particle sphere + terrain wireframe, zero external CDNs).

## Key Capabilities
- **Local Fast-Path (`< 200 ms`):** Instant local execution for PC telemetry, apps, volume/media, lock, and screenshots without hitting an LLM.
- **Multi-Provider AI & Offline Ollama (`<= 3B`):** Priority chain (`Gemini` -> `NVIDIA NIM` -> `Groq` -> `Ollama`) with backoff failover, daily SQLite token caps, and prompt-injection defense (`<UNTRUSTED_DATA>`).
- **6-Gate Validation & Windows Desktop Automation:** Path traversal & reparse-point/symlink blocking, canonical revalidation before writes, multi-monitor DPI-aware coordinates, and Level 1/2/3 security controls.
- **Human-Like Plan Verification, Skills & Storage Governance:** 10-check `PlanReviewer` (Sections 20–21), isolated `workspace/skills/` CLI capability packs (Section 22), and hard-capped `StorageManager` retention (Section 23).
- **Tamper-Evident Security & Staged Evolution:** HMAC-SHA256 ledger (`ledger_blocks`), Windows Credential Manager (DPAPI) API key storage (`KeyManager`), and staged self-evolution backups + rollback (exit code `42`).
- **Offline-Capable Voice:** `edge-tts` (`hi-IN-MadhurNeural`) with 2-fail Windows SAPI5 circuit breaker, `hinglish_dict.json`, sentence-by-sentence streaming, barge-in abort, and Vosk + `sounddevice` support.

## Quick Start
1. Ensure Python 3.15+ `.venv` exists (`python setup.py` for `.venv` & initial setup).
2. Add keys safely (see [PRIVACY.md](file:///c:/Shadow/docs/PRIVACY.md) and Windows Credential Manager via the Security tab — never commit `.env` or put real keys in `.env.example`).
3. Start & stop cleanly from `c:\Shadow`:
   ```powershell
   .\Start_Shadow.bat
   # Open http://127.0.0.1:8765/
   .\Stop_Shadow.bat
   ```

## Honest Known Limitations
- **Cold / Warm Startup vs Design Targets:** On `7.28 GiB` Windows 11 (`1.56 GiB` free RAM), measured cold startup is `12.319 s` (target `< 6 s`) and warm startup is `4.003 s` (target `< 2 s`) — see [BENCHMARKS.md](file:///c:/Shadow/docs/BENCHMARKS.md).
- **Offline Vosk Model Not Pre-Bundled:** `backend/voice/models/` is empty by default (`~42 MB` `vosk-model-small-hi-0.22` must be downloaded manually per [OFFLINE_SETUP.md](file:///c:/Shadow/docs/OFFLINE_SETUP.md)). Offline Urdu voice is not bundled; Urdu supports text input only.
- **Tamper-Evident, Not Tamper-Proof:** Same-user malware with DB + DPAPI access can still tamper; ledger detection alerts on mismatch (`THREAT_MODEL.md`).
- **Windows-Only Desktop Scope:** Windows 11 primary / Windows 10 22H2 legacy; no Android/iOS/mobile UI.
