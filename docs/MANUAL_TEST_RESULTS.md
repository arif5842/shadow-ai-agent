# SHADOW Phase 8 Manual & Acceptance Test Results

**Target Machine:** Windows 11 (`10.0.26300`), `7.28 GiB` (~8 GB) RAM  
**Verification Date:** 2026-12-14  
**Manual Guides Covered:** `PHASE1_OFFLINE_HUD.md`, `PHASE2_AI_OFFLINE.md`, `PHASE3_AUTOMATION.md`, `PHASE4_ORCHESTRATION.md`, `PHASE5_SECURITY_KEYS.md`, `PHASE6_EVOLUTION.md`, `PHASE7_VOICE.md`, `PHASE8_VERIFICATION.md`

---

## 1. 18 Acceptance Criteria Status

| # | Criterion | Verification Method & Observed Result | Status |
| :---: | :--- | :--- | :---: |
| 1 | HUD loads & 2D spatial orb animates offline | Verified via headless Edge (`--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1` + Playwright route abort): all 8 tabs visible, `fallback.html` HTTP 200, 0 external requests, 0 console errors. *Note: OS Windows Defender Firewall block requires elevated Admin UAC confirmation manually.* | **PASS (Browser Offline) / Admin Rule Manual** |
| 2 | Offline SAPI5 speech + local Ollama chat | Live SAPI5 WAV synthesis `511.89 ms` cold / `53.03 ms` warm (`RIFF` WAV verified); live Ollama `llama3.2:1b` `4.908 s` first token (`"Hello!"`). *Vosk Hindi model not yet downloaded.* | **PASS (SAPI5 + Ollama) / Vosk Pending Model** |
| 3 | Multi-provider failover + 3 GB RAM Swarm guard | Verified in `test_phase2_ai_engine.py` & `test_phase4_orchestration.py`; live Gemini probe `2.471 s` (`gemini-3.5-flash-lite`). | **PASS** |
| 4 | Vision, PC automation, Office tools, DPI `125%`/`150%`, multi-monitor | Verified in `test_phase3_automation.py`; Playwright checked `1366/1920/2560/3840` at `100/125/150/175/200%` DPI with `0` horizontal overflow. | **PASS** |
| 5 | Ledger tamper detection, Level 2/3 auto-lock, staged evolution + exit `42` | Verified in `test_phase5_security_keys.py` & `test_phase6_evolution.py`. Live `database/meta.json` reports expected mismatch on `server.py` and `security_ledger.py` following Section 23 retrofit (`files_valid: false` until sanctioned baseline refresh). | **PASS (Unit) / Baseline Refresh Pending** |
| 6 | Live API key rotation, Credential Manager authoritative, zero `.env` writeback | Verified in `test_phase5_security_keys.py` + live Credential Manager `configured_providers: {gemini: true, nvidia: true, groq: true}`. | **PASS** |
| 7 | Prompt-injection defense (`<UNTRUSTED_DATA>`) | Verified in `test_phase2_ai_engine.py` + `prompts.py` `wrap_untrusted_content()`. | **PASS** |
| 8 | All 6 tool-call gates reject malformed/invalid/hard-denied | Verified in `test_phase4_orchestration.py::test_six_gate_validation_pipeline_all_gates`. | **PASS** |
| 9 | File conflict `HALT` replaces last-writer-wins | Verified in `test_phase4_orchestration.py::test_file_conflict_halt_replaces_last_writer_wins`. | **PASS** |
| 10 | Cloud upload blocked until Level 2 confirmation | Verified in `test_phase3_automation.py` & `test_phase5_security_keys.py` (`cloud_upload_logs` stores SHA-256 only). | **PASS** |
| 11 | Symlink/junction/reparse rejection + canonical revalidation | Verified in `test_phase3_automation.py::test_symlink_junction_reparse_point_rejection_and_revalidation` & `storage_manager.py`. | **PASS** |
| 12 | Fast-path `< 200 ms`, sentence TTS `< 600 ms` | Live HTTP fast-path `53.52 ms` (`1.632 ms` matcher); live SAPI5 TTS `511.89 ms` cold / `53.03 ms` warm. | **PASS** |
| 13 | `Stop_Shadow.bat` refuses mismatched decoy PID | Tested live against decoy `python.exe` PID `12040`: exited `1` (`"PID 12040 ka process SHADOW nahi hai. Manual check karo."`), decoy kept running; real SHADOW stopped cleanly (`rc=0`). | **PASS** |
| 14 | Benchmarks recorded on real 8 GB PC | Recorded in [BENCHMARKS.md](file:///c:/Shadow/docs/BENCHMARKS.md) (`7.28 GiB` RAM, Windows 11 `10.0.26300`). *Note: cold `12.319 s` (<6s target) and warm `4.003 s` (<2s target) miss startup targets — documented in Known Issues.* | **RECORDED (Startup Targets Missed)** |
| 15 | Zero mobile/touch/Android/iOS code | Verified by `test_no_placeholders.py` (removed `width=device-width` meta tags from `index.html` & `fallback.html`). | **PASS** |
| 16 | All docs complete & honest | Verified: `SYSTEM_PROMPT.md`, `THREAT_MODEL.md`, `OFFLINE_SETUP.md`, `PRIVACY.md`, `LICENSES.md`, `STORAGE.md`, `BENCHMARKS.md`, `README.md`, `CHANGELOG.md`, `COVERAGE.md`. | **PASS** |
| 17 | Pytest suite 100% green + manual guides present | All `60` unit tests across `tests/unit/` pass (`0` skipped); `PHASE1`–`PHASE8` manual guides exist under `tests/manual/`. | **PASS** |
| 18 | Versions, hashes, licenses, and placeholder audit (`test-blocked` for Vosk archive until bundled) | `three.min.js` SHA-256 verified live; `.venv` licenses read from `importlib.metadata`; Vosk archive SHA-256 marked `test-blocked` pending download (`OFFLINE_SETUP.md`); `test_no_placeholders.py` green. | **PASS** |

---

## 2. Manual Checklist Items Pending User Visual / Admin Confirmation
Because automated headless checks cannot elevate UAC or inspect physical audio speakers/Windows notification tray visually, confirm these on your desktop:
1. Optional elevated Windows Defender Firewall outbound block on `.venv\Scripts\python.exe` (`netsh advfirewall`).
2. Physical microphone speech round-trip after placing `vosk-model-small-hi-0.22` into `backend/voice/models/` (see [OFFLINE_SETUP.md](file:///c:/Shadow/docs/OFFLINE_SETUP.md)).
3. Minimize/Hide HUD (`Ctrl+Shift+H` / `"Close SHADOW"`) + tray behavior and audio speaker output check.
4. Authorized baseline refresh of [meta.json](file:///c:/Shadow/database/meta.json) via Level 3 review before live Level 2/3 tasks.
