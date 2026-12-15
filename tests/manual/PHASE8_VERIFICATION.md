# PHASE 8 — Final Acceptance & End-to-End Verification Guide

1. **Offline Firewall Isolation:** Block Python outbound internet via an elevated Windows Defender Firewall rule; verify `http://127.0.0.1:8765/` loads, 2D spatial orb animates, local fast-path and Ollama (`llama3.2:1b`) reply, and DevTools Network tab shows only `127.0.0.1` traffic.
2. **All 8 HUD Panels & DPI Scaling:** Open `Home`, `Chat`, `PC Monitor`, `AI Monitor`, `Security & Keys`, `Evolution & System`, `Skills`, and `Settings` at `1366x768`, `1920x1080`, `2560x1440`, `3840x2160` across `100%`, `125%`, `150%`, `175%`, `200%` DPI scaling; verify zero horizontal overflow and `fallback.html` rendering.
3. **Tray / Hide HUD Behavior:** Test `Ctrl+Shift+H` / `"Close SHADOW"` to hide HUD cleanly while backend tasks stay alive (`OPEN SHADOW` pill restores HUD); test `"Exit SHADOW"` / `Stop_Shadow.bat` shutdown.
4. **Security & Decoy PID Verification:** Confirm tampered protected-file checksums lock Level 2/3 actions, cloud screen upload prompts Level 2 confirmation, and `Stop_Shadow.bat` refuses a mismatched decoy PID.
5. **Storage & Retention Verification:** Run `"Shadow, storage dikhao"`, `"Shadow, cleanup karo"`, and verify `"CONFIRM WIPE"` protection in Settings.
