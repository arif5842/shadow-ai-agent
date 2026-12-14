# Phase 2 Manual Test — Offline Ollama Chat & Fast-Path Latency

## Prerequisites
- Start SHADOW via `.\Start_Shadow.bat`.
- Open `http://127.0.0.1:8765` in Chrome 120+ or Edge 120+.
- Ensure execution mode is `OFFLINE` (or disconnect internet).

## Steps
1. **Fast-Path Command (<200 ms without LLM)**
   - In the command bar, send: `Boss, PC stats dikhao`
   - **Expected:**
     - Reply displays live CPU%, RAM%, C: free space without calling any LLM.
     - Browser DevTools Network response for `/api/chat` shows `"fast_path": true`, `"provider": "fast-path-local"`, and `"matched_ms" < 200`.
2. **Offline Text-Only Graceful Mode (if Ollama is NOT installed)**
   - In the command bar, send a non-fast-path question: `Python GIL kya hota hai?`
   - **Expected:**
     - HUD responds cleanly without crashing: `"Boss, Ollama available nahi hai — text-only mode..."`.
3. **Offline Ollama Chat (ONLY if you voluntarily installed Ollama & pulled a <=3B model)**
   - Optional manual install (only if desired): `winget install Ollama.Ollama` and `ollama pull llama3.2:1b`.
   - Start Ollama service and send: `Python list aur tuple mein kya difference hai?`
   - **Expected:**
     - `llama3.2:1b` answers in Hinglish addressing you as `"Boss"`.
     - After 5 minutes idle or unload, RAM is freed via `keep_alive=0`.
4. **Shutdown**
   - Run `.\Stop_Shadow.bat` from another PowerShell window.
