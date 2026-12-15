# SHADOW Privacy & Data Boundaries

## 1. Local-Only Data (Never Leaves Your Machine)
- **Credentials & API Secrets:** Stored exclusively in Windows Credential Manager (DPAPI) via [`KeyManager`](file:///c:/Shadow/backend/security/key_manager.py) (`SHADOW_API_KEYS` and `SHADOW_INTERNAL`). Never stored in SQLite, frontend storage, logs, or pushed back to `.env`.
- **Tamper-Evident Security Ledger:** `ledger_blocks` and protected baseline metadata (`database/meta.json`) remain local in SQLite (`database/shadow.db`).
- **Logs & Traces:** Rotating logs under `logs/shadow.log*` apply mandatory secret redaction across messages and exception tracebacks ([logger.py](file:///c:/Shadow/backend/recovery/logger.py)).
- **Local Telemetry & Captures:** `psutil` stats, local `mss` screenshots under `workspace/screenshots/`, task checkpoints, `task_file_diffs`, and installed skills stay strictly on local disk.

## 2. Cloud Uploads (Level 2 Explicit Confirmation Mandatory)
- **Screen Vision Cloud Analysis:** [`ScreenVisionEngine`](file:///c:/Shadow/backend/automation/screen_vision.py) NEVER uploads a captured screenshot until the user explicitly confirms the staged `request_id` (`Level 2`). When approved (after optional taskbar notification blur), only that downscaled image (`<= 1280px`) and user question are sent; SQLite `cloud_upload_logs` records only timestamp, provider, content type, decision, and **SHA-256 digest** — never raw pixels or base64 image data.
- **LLM Prompts & Chat Context:** Sent to an external AI provider ONLY when operating in `ONLINE` or `AUTOMATIC` mode and when the request is not handled by local fast-path (< 200 ms) or local Ollama (`OFFLINE` mode guarantees zero external LLM traffic).
- **Optional Supabase Memory Sync:** [`supabase_sync.py`](file:///c:/Shadow/backend/memory/supabase_sync.py) is opt-in and filters secrets before syncing summaries/preferences when configured; skipped cleanly offline.

## 3. Third-Party Provider Data Policies
External provider URLs and retention terms may change over time — **verify at install time** before configuring keys:

| Provider | What Data Is Sent | Policy Verification |
| :--- | :--- | :--- |
| **Google Gemini (`google-genai`)** | User prompt + approved history/screen image (Level 2) | Google Gemini API Terms / Privacy (verify at install time: `https://ai.google.dev/gemini-api/terms`) |
| **NVIDIA NIM** | Chat prompt + conversation turns (when Gemini fails over or prioritized) | NVIDIA API Terms / Privacy (verify at install time: `https://www.nvidia.com/en-us/about-nvidia/privacy-policy/`) |
| **Groq** | Chat prompt + conversation turns (failover) | Groq Privacy Policy (verify at install time: `https://groq.com/privacy-policy/`) |
| **Microsoft Edge Neural TTS (`edge-tts`)** | Sanitized sentence text (secrets redacted first) when `online_tts_enabled=true` | Microsoft Privacy Statement (verify at install time: `https://privacy.microsoft.com/`) |
| **Ollama (`127.0.0.1:11434`)** | Prompt stays 100% local on loopback | Local inference only — no cloud transmission |
