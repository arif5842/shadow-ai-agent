# Phase 3 Manual Test — Real PC Automation, File Ops & DPI Scaling

## Prerequisites
- Start SHADOW via `.\Start_Shadow.bat` and open `http://127.0.0.1:8765`.

## Steps
1. **Allowlisted App Launch & Close**
   - Send: `Notepad kholo` -> **Expected:** Notepad opens cleanly and HUD replies `"Boss, Notepad khol diya."`.
   - Send: `Notepad band karo` -> **Expected:** Only Notepad closes; no unrelated processes affected.
2. **Local Screenshot Capture (Level 1 — No Cloud Upload)**
   - Send: `screenshot lo` -> **Expected:** HUD confirms local RAM capture (`uploaded: false`) without sending pixels anywhere.
3. **Real File Ops & Symlink Protection**
   - Create a temporary test folder inside `c:\Shadow\workspace\manual_test\`, verify file creation/read/autosave backup on overwrite, and verify `.env` read is blocked.
4. **DPI Scaling Verification (125% and 150%)**
   - Set Windows Display Scale to `125%` (`120 DPI`), then `150%` (`144 DPI`).
   - Run `c:\Shadow\.venv\Scripts\python.exe -c "from backend.automation.pc_controller import PCController; print(PCController.get_dpi_for_foreground_window(), PCController.scale_coords(100, 100))"`
   - **Expected:** Reports `120 (125, 125)` at `125%` and `144 (150, 150)` at `150%`, and the HUD remains crisp with no clipped panels.
5. **Shutdown**
   - Run `.\Stop_Shadow.bat`.
