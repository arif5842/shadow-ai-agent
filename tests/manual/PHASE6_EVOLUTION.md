# Phase 6 Manual Test — Staged Self-Evolution & Controlled Rollback

## Prerequisites
- Start SHADOW via `.\Start_Shadow.bat` (supports exit-code-42 reload loop up to 3 times) and open `http://127.0.0.1:8765`.
- Ensure **Security & Keys** shows `UNLOCKED`.

## Steps
1. **Stage & Verify Syntax/Test Gate**
   - Send: `Shadow, khud ko rebuild karo` -> HUD switches to **Evolution & System** tab.
   - Stage a deliberately broken syntax edit via `POST /api/evolution/stage` (`{"proposed_files": {"config/config_manager.py": "def broken(:"}}`).
   - **Expected:** Stage fails at `py_compile`, production `config/config_manager.py` is untouched, and `SELF_EVOLUTION_STAGE_FAILED` is logged.
2. **Staged Promotion + Exit Code 42 Reload + Health Check**
   - Stage a valid non-breaking comment change (or CSS tweak in `frontend/css/style.css`), inspect the unified diff in **Evolution & System**, and click **Approve & Promote (Level 3)**.
   - **Expected:**
     - `backups/<timestamp>/pre_promote/` created (retention max 5).
     - `Start_Shadow.bat` sees exit code `42` and restarts Uvicorn cleanly.
     - `GET /health` passes within 30s (`chain_valid: true`) and `database/evolution_state.json` clears.
3. **Injected Failure -> Controlled Rollback**
   - Stage a change that breaks `/health` on boot (e.g. a temporary runtime exception in `server.py` startup or mismatched baseline).
   - **Expected:** Post-reload 30s watchdog detects unhealthy `/health`, restores `pre_promote/` files + `database/meta.json`, logs `SELF_EVOLUTION_ROLLBACK`, and restarts via exit code `42` cleanly.
4. **Shutdown**
   - Run `.\Stop_Shadow.bat`.
