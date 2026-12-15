# SHADOW Performance Benchmarks (Measured on Target PC)

> **Important Honesty Note:** Targets listed below are design goals for tuning — **NOT** guaranteed runtime SLAs across all PCs or background workloads.

## Test Environment
- **Date:** 2026-12-14
- **Build ID:** `v1.0.0` (Phase 8 verification run)
- **Target OS:** Windows 11 (`10.0.26300`)
- **Total RAM:** `7.28 GiB` (~8 GB class target PC)
- **Free RAM at Start:** `1.56 GiB` (post-optimization run) / `0.69 GiB` (initial baseline run)

## Measured Results (`run_phase8_verify.py`)

| Benchmark | Target | Initial Baseline (Before Optimization) | Post-Optimization Measured | Status |
| :--- | :--- | :--- | :--- | :--- |
| **Startup (cold)** (`Start_Shadow.bat` -> `/health` 200) | `< 6 s` | `29.913 s` | **`12.319 s`** | **FAIL** *(improved 2.4x via lazy `pandas`/`openpyxl`, still > 6 s cold)* |
| **Startup (warm)** (second launch -> `/health` 200) | `< 2 s` | `19.8 s` (`import` alone) | **`4.003 s`** (`1.526 s` import + `~2.48 s` FastAPI/ledger init) | **FAIL** *(> 2 s target; see `CHANGELOG.md` Known Issues)* |
| **First token cloud** (`gemini-3.5-flash-lite` `/api/chat`) | `< 3 s` | `3.13 s` | **`2.471 s`** | **PASS** |
| **First token Ollama 1B** (`llama3.2:1b` `/api/chat` stream=true) | `< 5 s` | `8.638 s` (at `0.69 GiB` free RAM) | **`4.908 s`** (total `5.07 s`) | **PASS** |
| **Fast-path command** (`"Boss, PC stats dikhao"`) | `< 200 ms` | `96.69 ms` HTTP (`3.804 ms` matcher) | **`53.52 ms`** HTTP (`1.632 ms` matcher) | **PASS** |
| **First TTS sentence** (offline SAPI5 WAV `/api/voice/tts`) | `< 600 ms` | `1274.23 ms` (per-call COM recreate) | **`511.89 ms`** cold / **`53.03 ms`** warm | **PASS** |
| **Idle backend RAM** (`python.exe server.py` RSS) | `< 350 MB` | Not isolated (`Stop_Shadow.bat` bug fixed after run 1) | **`77.54 MB`** (`PID 24188`) | **PASS** |
| **Idle HUD tab RAM** (Edge headless renderer on `127.0.0.1:8765`) | `< 200 MB` | `179.69 MB` renderer (`31.57` helper) | **`129.81 MB`** main renderer (`31.57` sub; `662.76 MB` full browser tree) | **PASS** |

## Design Optimizations Applied & Verified
1. **Lazy Excel/DataFrame Imports (`backend/automation/office_tools.py`):** Moving `pandas` and `openpyxl` out of module top-level cut server import latency by **11.18 s** (`19.8 s -> 1.526 s` warm import) and kept idle backend RAM at **`77.54 MB`**.
2. **Cached Single-Thread COM STA SAPI5 Worker (`backend/voice/voice_engine.py`):** Caching SAPI5 voice enumeration and reusing `SAPI.SpVoice` / `SpFileStream` on a single STA executor thread cut first-sentence local TTS from **`1274.23 ms` -> `511.89 ms` cold / `53.03 ms` warm**.
3. **`Stop_Shadow.bat` Batch Parsing Fix:** Fixed escaped quote parsing (`Trim([char]34)`) so `Stop_Shadow.bat` completes clean shutdown with exit code `0` (`stop_shadow_rc: 0`) while still refusing mismatched decoy PIDs.
