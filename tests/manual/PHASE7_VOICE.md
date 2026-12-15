# PHASE 7 — Voice Manual Test Guide

1. **Hindi / Hinglish Voice Round-Trip:**
   - Open `http://127.0.0.1:8765/` while online in `AUTOMATIC` mode.
   - Click `MIC`, speak `"PC stats dikhao"` (or submit text command), verify transcript and spoken response via `edge-tts` (`hi-IN-MadhurNeural`) or SAPI5.
2. **Offline SAPI5 Fallback & 2-Fail Circuit Breaker:**
   - Switch mode to `OFFLINE` (or disconnect internet so 2 `edge-tts` calls fail).
   - Confirm notice `"Boss, internet voice available nahi hai, abhi local voice use kar raha hoon."` and Windows SAPI5 spoken audio plays locally.
3. **Barge-In & First-Sentence Latency:**
   - Send a multi-sentence reply, verify playback starts immediately on the first completed sentence (`< 600 ms` local SAPI5 target), and click `MIC` or `STOP VOICE` mid-sentence to verify immediate playback abort.
4. **Honest Urdu Scope:**
   - In **Settings**, choose `Urdu`, press `MIC`, and confirm `"Boss, Urdu voice ke liye model install nahi hai. Urdu text input use karo."` appears honestly.
5. **Missing Mic Handling:**
   - Disable/disconnect mic in Windows Settings and press `MIC`; verify `"Mic nahi mila — text input use karo."` renders cleanly while text input stays usable.
