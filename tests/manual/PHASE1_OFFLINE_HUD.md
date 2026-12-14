# Phase 1 Manual Test — Offline HUD Verification

## Prerequisites
- Bootstrap completed (`c:\Shadow\.venv\Scripts\python.exe setup.py --non-interactive`).
- Chrome 120+ or Microsoft Edge 120+ installed on Windows 11 (primary) or Windows 10 22H2 (legacy).

## Steps
1. **Block Internet / Outbound Python Traffic**
   - Disconnect Wi-Fi/Ethernet OR add an outbound Windows Defender Firewall block rule for `c:\Shadow\.venv\Scripts\python.exe`.
2. **Start SHADOW**
   - Double-click or run `Start_Shadow.bat` from `c:\Shadow\`.
   - Confirm server starts cleanly and binds only to `http://127.0.0.1:8765`.
3. **Verify Offline Holographic HUD**
   - Open `http://127.0.0.1:8765` in Chrome/Edge.
   - Open DevTools -> Network tab and reload (`Ctrl+Shift+R`).
   - **Expected:**
     - Zero failed CDN/external requests (`three.min.js`, `style.css`, `hinglish.js`, `app.js`, `favicon.svg` all load from `127.0.0.1:8765` with HTTP `200`).
     - Golden-orange 3D particle orb renders and animates smoothly.
     - Status pill shows `WS: Connected` and `Mode: OFFLINE`.
     - PC Monitor tab displays live CPU, RAM, and Disk telemetry.
     - If running on Windows 10 22H2, legacy warning banner is visible at the top.
     - Browser DevTools Console shows zero errors (only Three.js r160 deprecation info notice).
4. **Verify Static Fallback HUD**
   - Visit `http://127.0.0.1:8765/fallback.html`.
   - **Expected:** Static HUD loads with full tabs, WebSocket connection, and command input.
5. **Verify Identity-Verified Shutdown**
   - Run `Stop_Shadow.bat` from `c:\Shadow\`.
   - **Expected:** Server shuts down cleanly and `database\shadow.pid` is removed.
6. **Restore Internet / Remove Firewall Rule** when done.
