# Phase 5 Manual Test — Tamper Alert & Live API Key Rotation

## Prerequisites
- Bootstrap (`c:\Shadow\.venv\Scripts\python.exe setup.py --non-interactive`) completed outside sandbox so Windows Credential Manager + `database/meta.json` baseline are initialized.
- Start SHADOW via `.\Start_Shadow.bat` and open `http://127.0.0.1:8765`.

## Steps
1. **Verify Initial Integrity**
   - Open the **Security & Keys** tab.
   - **Expected:** Shows `Tamper-Evident Ledger & Files: VERIFIED (not tamper-proof)`, `Level 2/3 Actions: UNLOCKED`, and SHA-256 baseline checksums.
2. **Deliberate File Tampering Test**
   - Back up `c:\Shadow\config\config_manager.py`, append `# tamper test` to the end of `config_manager.py`, then click **Verify Integrity Now** (or reload).
   - **Expected:** HUD displays red/amber alert `"Boss, tampering detect hui hai — config/config_manager.py. Level 2/3 actions lock hain. Restore backup?"`, `Level 2/3 Actions: LOCKED`, and key rotation returns HTTP `423`.
   - Restore the exact original `config_manager.py` and click **Verify Integrity Now** -> returns to `UNLOCKED`.
3. **Command-Only Live API Key Rotation**
   - Send: `Shadow, apni gemini API key change karo`
   - **Expected:** HUD opens **Security & Keys** tab, shows `"Boss, is window ka screen recording band kar do."`, and focuses the masked `type="password"` input.
   - Enter an invalid test key (`AIzaInvalidTestKey000000000000000000000`) -> **Expected:** Rejected cleanly, old key preserved.
   - Enter a valid key (if testing live) -> **Expected:** Stored in Windows Credential Manager ONLY (`c:\Shadow\.env` remains blank for `GEMINI_API_KEY=`), adapter hot-reloaded, and `KEY_ROTATED` logged without key/hash.
4. **Shutdown**
   - Run `.\Stop_Shadow.bat`.
