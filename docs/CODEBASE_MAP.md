# SHADOW — Codebase Map

**Generated:** 2026-12-15 (P.1 of the agent plan)
**Baseline commit:** `1b7b8cd` (tag `pre-agent-v1.0.0`)
**Method:** static inspection + call-site counting + runtime probes. Every claim has `file:line`.
Claims that could not be verified are marked `UNVERIFIED` rather than guessed.

Re-verify with:

```powershell
cd C:\Shadow
.\.venv\Scripts\python.exe -m pytest tests/unit -q     # expect 62 passed
```

---

## 0. Totals

| Metric | Value |
|---|---:|
| Python modules (backend) | 38 |
| Backend Python lines | 12,484 |
| Frontend lines (js/html/css, no vendor) | 3,804 |
| Config lines (py + json) | 590 |
| `server.py` + `setup.py` | 600 |
| Tests lines (13 files) | 3,026 |
| Tests | 62 |
| Scripts | 556 |
| **Total source lines** | **21,060** |
| HTTP/WS endpoints | 39 |
| Registered agent tools | 12 |
| SQLite tables | 16 |

Baseline test run at map time: **62 passed in 18.19s**.

---

## 1. Module inventory

| Module | Lines | Role (verified from docstring + code) |
|---|---:|---|
| `backend/api/routes.py` | 1,621 | All HTTP endpoints, chat pipeline, vision, keys, evolution, skills, storage |
| `backend/api/websocket.py` | 503 | WS auth, streaming chat, per-sentence TTS, telemetry |
| `backend/orchestrator/skill_manager.py` | 874 | Skill manifest validation, install, subprocess run, affinity scoring |
| `backend/automation/pc_controller.py` | 727 | App/window/URL/media/file ops, DPI, symlink guards |
| `backend/ai/plan_reviewer.py` | 707 | 10-check plan validator (3 LLM + 7 deterministic) |
| `backend/voice/voice_engine.py` | 698 | edge-tts / SAPI5 TTS, Vosk STT, circuit breaker, barge-in |
| `backend/memory/storage_manager.py` | 699 | 5 GB cap, retention, cleanup/wipe, metrics |
| `backend/ai/adapters.py` | 687 | Gemini SDK + OpenAI-compatible httpx adapters |
| `backend/ai/brain.py` | 663 | Provider failover, budget, cache, ReAct fallback, human loop |
| `backend/orchestrator/task_manager.py` | 665 | Chain/Swarm DAG, 3 GB guard, conflict HALT |
| `backend/orchestrator/task_state_manager.py` | 494 | Checkpoints, idempotency, recovery, diffs, cancel |
| `backend/recovery/self_evolution_manager.py` | 477 | Stage → diff → promote → reload → rollback |
| `backend/orchestrator/tool_registry.py` | 398 | 6-gate pipeline, tool allowlist, audit hooks |
| `backend/security/security_ledger.py` | 357 | HMAC hash chain, protected-file baseline |
| `backend/ai/tool_schema.py` | 349 | JSON schemas, strict parse, Gate 1/2, ReAct XML |
| `backend/ai/budget.py` | 273 | Daily caps, 24h cache, image downscale |
| `backend/automation/screen_vision.py` | 265 | Local capture (L1) + confirmed cloud upload (L2) |
| `backend/orchestrator/fast_path.py` | 264 | Regex/keyword local intents |
| `backend/ai/ollama_manager.py` | 229 | Local model lifecycle (out of scope per D7) |
| `backend/security/security_manager.py` | 198 | L1/L2/L3 classifier, HARD_DENY, URL validation |
| `backend/security/key_manager.py` | 193 | Credential Manager keys, live validation |
| `backend/memory/database.py` | 188 | Single SQLite factory + 16-table schema |
| `backend/memory/supabase_sync.py` | 181 | Undocumented cloud sync (see §9) |
| `backend/memory/memory_manager.py` | 175 | Turns, summaries, prefs, purge |
| `backend/ai/prompts.py` | 160 | System prompt, untrusted wrapper, injection regex |
| `backend/recovery/recovery_manager.py` | 128 | Retry/reconnect helpers (mostly unused — §4) |
| `backend/recovery/logger.py` | 67 | Rotating logger + secret redaction |
| `backend/automation/office_tools.py` | 100 | CSV/Excel/report helpers |
| `backend/voice/text_normalizer.py` | 86 | Text normalization before TTS |
| `backend/recovery/self_evolution_manager.py` | 477 | (see above) |
| `backend/automation/mock_controller.py` | 50 | Test double |
| `config/config_manager.py` | 159 | JSON config loader, `get/update` |
| `server.py` | ~420 | App factory, lifespan, auth, PID, exit-code-42 loop |
| `frontend/js/app.js` | 2,428 | HUD: chat, TTS queue, tasks, settings, 8 tabs |
| `frontend/index.html` | 392 | HUD shell |
| `frontend/css/style.css` | 794 | HUD styles |

---

## 2. Entry points and call graph

### 2.1 HTTP surface (39 endpoints)

Verified by scanning `@router.<method>("...")` in `backend/api/routes.py` and `backend/api/websocket.py`.

| Group | Endpoints | Lines |
|---|---|---|
| Health/status | `GET /health`, `GET /api/status`, `POST /api/mode`, `GET /api/ai/status` | 372, 387, 418, 467 |
| Vision | `GET /api/vision/monitors`, `POST /api/vision/capture`, `POST /api/vision/cloud/prepare`, `POST /api/vision/cloud/authorize` | 688–735 |
| Security | `GET /api/security/status`, `POST /api/keys/rotate` | 797, 844 |
| **Tasks** | `GET /api/tasks/recoverable`, `GET /api/tasks/{id}`, `POST /api/tasks/{id}/cancel`, `POST /api/tasks/conflicts/{id}/resolve` | 876–901 |
| Evolution | status/stage/approve/reject/rollback | 935–1007 |
| Memory | `POST /api/memory/clear`, `GET/POST /api/memory/sync*` | 1016–1054 |
| Chat | `GET /api/chat/history`, `POST /api/chat` | 1390, 1399 |
| Voice | status/settings/tts/barge-in/stt | 1582–1647 |
| Lifecycle | `POST /api/shutdown` | 1661 |
| Skills | list/install/run/disable/uninstall | 1714–1772 |
| Storage | `GET /api/storage`, `POST /api/cleanup`, `POST /api/cleanup/wipe` | 1788–1832 |
| WS | `/ws` | websocket.py:165 |

**Critical absence:** there is **no `POST /api/tasks`**. Tasks can be read, cancelled, and conflicts resolved, but never *created*. Confirmed by full endpoint scan.

### 2.2 Chat path (the only live agent-ish loop)

```
POST /api/chat            routes.py:1399
  → FastPathMatcher.match          fast_path.py (regex, ~2 ms)
      hit  → tool registry execute  ← Level 1 only in practice
      miss → ShadowBrain.generate  brain.py:522
              → BudgetManager.check_budget   brain.py:595
              → adapter.chat(...)           adapters.py
              → BudgetManager.record_usage  brain.py:634
  → _run_brain_with_tools          routes.py:1219
      → execute_validated_pipeline(tool, args, confirmed=False)   routes.py:1287
          → Gate 1/2 parse+schema   tool_schema.py
          → Gate 3 allowlist        tool_registry.py:334-346
          → Gate 4 permission       tool_registry.py:386-406
          → Gate 5 audit            tool_registry.py:409
          → Gate 6 execute          tool_registry.py:415-420
```

### 2.3 Task path (defined, unreachable)

```
TaskManager.execute_task      task_manager.py:347
  → should_use_swarm          task_manager.py:156   (3 GB guard, task_manager.py:21)
  → PlanReviewer.review_and_iterate  plan_reviewer.py:712
  → execute_validated_pipeline(task_manager.py:683)
  ← CALLERS IN PRODUCTION: NONE
```

Proven in §4.

### 2.4 Tool registry (12 tools)

`tool_registry.py:235-306`:

| Tool | Line | Level |
|---|---|---|
| `open_app` | 239 | L1 |
| `close_app` | 240 | L1 |
| `window_action` | 242 | L1 |
| `open_url` | 247 | L1 |
| `media_control` | 249 | L1 |
| `get_pc_stats` | 254 | L1 |
| `file_op` | 256 | L2 |
| `capture_screen` | 269 | L1 |
| `analyze_screen_cloud` | 282 | L2 |
| `office_report` | 292 | L1 |
| `run_safe_check` | 302 | L3 |
| `skill__<name>` | dynamic | per manifest |

**No code-execution tool exists.** There is no `run_command`, `run_tests`, `read_file`, `search`, or `git` tool. `run_safe_check` is a whitelisted diagnostic, not a shell.

---

## 3. Data layer (16 tables)

Schema: `backend/memory/database.py:14-188`. Writer/reader = SQL statement sites in `backend/`.

| Table | Line | Writers | Readers | Notes |
|---|---:|---:|---:|---|
| `conversations` | 14 | 5 | 7 | Core chat memory |
| `summaries` | 23 | 2 | 5 | Written by `maybe_summarize`; **read only in tests** (§4) |
| `user_prefs` | 32 | 2 | 2 | Written by `set_pref` (memory_manager.py:152); **never read in prod** (§4) |
| `project_context` | 38 | 1 | 2 | Written only in tests |
| `cost_ledger` | 44 | 1 | 1 | `budget.py:217` |
| `response_cache` | 57 | 3 | 4 | 24h cache |
| `tasks` | 65 | 6 | 8 | Plan/checkpoints; only writable via dead `execute_task` |
| `task_file_diffs` | 79 | 3 | 2 | `record_file_diff` is test-only (§4) |
| `ledger_blocks` | 89 | 2 | 4 | Hash chain |
| `cloud_upload_logs` | 99 | 2 | 1 | Hash-only audit of uploads |
| `plan_reviews` | 108 | 2 | 5 | Written by dead PlanReviewer path |
| `skills_registry` | 122 | 6 | 3 | Live (skills endpoints work) |
| `skill_usage_log` | 139 | 2 | 1 | Live |
| `skill_affinity` | 154 | 2 | 1 | Live; real learning primitive (`skill_manager.py:914`) |
| `storage_metrics` | 161 | 1 | 0 | **Write-only** — never read |
| `cleanup_log` | 171 | 1 | 1 | Live |

**Missing for the agent plan:** `api_keys`, `key_usage`, `provider_health`, `pending_confirmations`,
`task_events`, `task_intents`, `undo_manifests`, `episodes`, `procedure_cards`.

---

## 4. Dead code (call-site proven)

Method: counted every `name(` occurrence in production files (`backend/`, `server.py`, `setup.py`,
`scripts/`) vs test files. A definition line counts as one. Anything with production count ≤ 1 and
zero bare references is dead.

**Caveat found during this scan:** callbacks passed *by reference* (no parentheses) are invisible to
this method. `verify_post_reload_health` looked dead but is wired at `server.py:281`
(`evo_mgr.verify_post_reload_health,`). Each entry below was manually re-checked for bare references.

### 4.1 Fully dead — zero references anywhere

| Symbol | Definition | Kind |
|---|---|---|
| `check_skill_size_within_cap` | `storage_manager.py:349` | storage guard never enforced |
| `get_file_diffs` | `task_state_manager.py:531` | diff read path missing |
| `record_ws_drop` | `recovery_manager.py:88` | — |
| `recover_db_connection` | `recovery_manager.py:82` | — |
| `reject_proposal` | `recovery_manager.py:142` | — |
| `update_skill` | `skill_manager.py:651` | skills can't be updated |
| `get_pref` | `memory_manager.py:164` | preferences never read |
| `get_project_context` | `memory_manager.py:183` | project context never read |
| `get_summaries` | `memory_manager.py:80` | summaries never read back |
| `is_write_allowed` | `storage_manager.py:334` | see note below |

Note on `is_write_allowed`: the storage cap *is* enforced elsewhere (quota queries in
`storage_manager.py`), so this is an unused helper rather than a missing feature. Flagged, not fixed.

### 4.2 Test-only — exercised by tests, never by production

| Symbol | Definition | Prod | Test |
|---|---|---:|---:|
| **`execute_task`** | `task_manager.py:347` | 1 | 8 |
| `record_file_diff` | `task_state_manager.py:487` | 1 | 1 |
| `get_step_statuses` | `task_state_manager.py:353` | 1 | 1 |
| `match_tier1_fast_path` | `skill_manager.py:721` | 1 | 1 |
| `match_tier2_schema` | `skill_manager.py:741` | 1 | 1 |
| `get_tier3_tool_specs` | `skill_manager.py:783` | 1 | 1 |
| `retry_with_backoff` | `recovery_manager.py:50` | 1 | 1 |
| `set_pref` | `memory_manager.py:152` | 1 | 3 |
| `set_project_context` | `memory_manager.py:171` | 1 | 2 |

**Consequence:** `TaskManager`, `PlanReviewer`, `should_use_swarm`, `File Conflict HALT`,
`TaskStateManager` checkpoints/diffs, and skill tier-1/2 matching are all **unreachable in the running
product**. Their tests pass because they call the classes directly.

### 4.3 Reachable but hollow

| Feature | Evidence |
|---|---|
| Summary generation | `maybe_summarize` called at `routes.py:1385` (costs LLM tokens) but `get_summaries` never called → data written, never used |
| Preferences | `user_prefs` table + `set_pref`/`get_pref` exist; neither is called in production |
| Project context | Same as preferences |
| `storage_metrics` | Written (`storage_manager.py:262`), never read |

---

## 5. Config layer

`config/config.json` (72 lines) + `config/config_manager.py` (`get` / `update`, no `.set`).

| Key | Read by | Notes |
|---|---|---|
| `mode` | routes.py:423 (patch), brain | `ONLINE` default |
| `language` | routes.py:423 | `hinglish` |
| `ai.provider_priority` | `brain.py:469` | **hardcoded list lives here** |
| `ai.budgets` | `brain.py:99` | per-provider daily caps |
| `ai.cache_ttl_hours` | `brain.py:100` | 24 |
| `ai.models.*` | `brain.py:116-128` | model IDs (see §8.3) |
| `ai.ollama.*` | `ollama_manager` | out of scope (D7) |
| `app.port` / `app.version` | routes, ws | — |
| `automation.target_monitor` / `blur_taskbar_notifications` / `telemetry_poll_seconds` | routes/ws | live |
| `voice.*` | routes.py:180-182, 1595-1599 | live |
| `memory.supabase_url` | `supabase_sync` | not present in config.json → uses default |

**Decorative config (defined and validated, never used by behaviour):**

| Key | Evidence |
|---|---|
| `security.require_cloud_upload_confirmation` | only `config.json:69` + `config_manager.py:60` (default injection). Enforcement is hardcoded in `screen_vision.py`, not driven by this flag |
| `automation.approved_user_dirs` | only `config.json:62` + `config_manager.py:57`. No path jail reads it |
| `storage.*` | no `storage` block in `config.json`; `storage_manager.py:28-34` uses hardcoded defaults |

**Implication for Phase 0:** `config/providers.json` + `config/models.json` are new files. Do not
extend `config.json` — `brain.py` reads `ai.provider_priority` at `brain.py:469`, so that call site is
what must change, not the JSON shape.

---

## 6. Test inventory and coverage gaps

| File | Tests | Modules touched |
|---|---:|---|
| `test_human_loop.py` | 6 | ai, orchestrator |
| `test_no_placeholders.py` | 4 | — (source scan) |
| `test_phase1_foundation.py` | 5 | memory, recovery |
| `test_phase2_ai_engine.py` | 5 | ai, orchestrator |
| `test_phase3_automation.py` | 6 | automation |
| `test_phase4_orchestration.py` | 5 | automation, memory, orchestrator |
| `test_phase5_security_keys.py` | 4 | memory, security |
| `test_phase6_evolution.py` | 4 | memory, recovery, security |
| `test_phase7_voice.py` | 8 | ai, api, automation, memory, orchestrator, voice |
| `test_plan_reviewer.py` | 5 | ai, automation, memory, orchestrator, security |
| `test_skill_manager.py` | 4 | ai, memory, orchestrator, security |
| `test_storage_manager.py` | 5 | ai, memory, security |
| `test_supabase_sync.py` | 1 | memory |
| **Total** | **62** | |

### What the suite does NOT cover

1. **No HTTP-level test.** Nothing hits `POST /api/chat` or `/api/tasks/{id}`. This is why 62 green
   tests coexist with a dead task path and an unreachable confirmation flow.
2. **No `tests/integration/` directory exists.** The plan's `test_agent_e2e.py` has no home yet.
3. No test for tool Gate 3/4 wiring through a real request.
4. No test for `meta.json` deletion (the bypass in §7.1).
5. No test for `close_app` data-loss risk.

**Rule for Phase 0+:** any new feature needs at least one test that goes through an HTTP route or
WebSocket, not just a class.

---

## 7. Known broken (verified today)

### 7.1 Tamper baseline bypass — VERIFIED (reproduced at map time)

```
clean:                              (True, [])
after tamper:                       (False, ['server.py'])
after deleting meta.json:           (True, [])      ← bypass
after rebuild from tampered file:   (True, [])      ← permanent
```

Cause: `_read_meta()` (`security_ledger.py:231`) returns an empty baseline when the file is missing;
`verify_protected_files()` (`:339`) iterates it and returns `(True, [])`;
`init_protected_baseline_if_empty()` (`:242`) is called at startup (`server.py:219`) and re-hashes the
already-tampered files.

Related: `_is_authorized_evolution_caller()` (`security_ledger.py:260`) trusts `inspect.stack()`
filenames — spoofable. `default_hmac_key_provider()` (`:66`) stores the HMAC key in the same-user
Credential Manager.

### 7.2 Level 3 is currently UNLOCKED (plan assumption was wrong)

The plan's Phase 0.5 assumed baseline drift (`files_valid: false`) was blocking Level 3. **It is not.**

```
protected_files_ok: True
mismatched: []
chain_ok: True
```

`database/meta.json` was re-initialized at `2026-12-15T15:43:50Z` and currently matches all 10
protected files. **Phase 0.5 must be re-scoped: the bypass fix stays, the "Level 3 blocker" premise is
removed.**

### 7.3 Level 2/3 confirmation dead-end — VERIFIED

- `routes.py:1287` — `confirmed=False` on every LLM tool call
- `routes.py:774` — `ToolRegistry(...)` constructed **without** `confirmation_handler`
- `task_manager.py:353` — `confirmed: bool = False` default, passed through at `:683`
- Only `confirmed=True` in the codebase: `skill_manager.py:678` (internal smoke test)

No endpoint anywhere sets `confirmed=True` or resumes a rejected call. Gate 4
(`tool_registry.py:398-406`) therefore rejects every L2/L3 tool in the live product.

### 7.4 No task creation endpoint — VERIFIED

Endpoint scan (§2.1): `GET /api/tasks/{id}`, `POST /api/tasks/{id}/cancel`,
`POST /api/tasks/conflicts/{id}/resolve`, `GET /api/tasks/recoverable`. **No `POST /api/tasks`.**

### 7.5 No code execution capability — VERIFIED

Tool registry (§2.4) contains no shell/test/file-read tool. The agent cannot build or verify anything.

### 7.6 Offline voice model absent — VERIFIED

`backend/voice/models/` → **0 entries**. `OFFLINE_SETUP.md` documents a manual download.

### 7.7 Startup performance — UNCHANGED from docs

`docs/BENCHMARKS.md:16-17`: cold `12.319 s` vs target `<6 s` (FAIL); warm `4.003 s` vs `<2 s` (FAIL)
on 7.28 GiB RAM. Not re-measured in this session.

### 7.8 Cloud sync present in a public repo

`backend/memory/supabase_sync.py` ships a hardcoded project URL and uploads conversations, summaries,
prefs, and project context. Not in `docs/MASTER_PROMPT.md`. Needs the Part III B3 fix before any push.

---

## 8. Provider layer (Phase 0 ground truth)

### 8.1 Hardcoded provider lists (must change)

| # | Location | Content |
|---|---|---|
| 1 | `brain.py:38` | `CLOUD_PROVIDERS = ("gemini","nvidia","groq")` |
| 2 | `brain.py:116-128` | adapters dict built manually |
| 3 | `brain.py:469` | priority read from `ai.provider_priority` |
| 4 | `budget.py:16` | `DEFAULT_DAILY_CAPS` keyed by provider name |
| 5 | `key_manager.py:21` | `PROVIDER_ENV_MAP` — 3 providers only |
| 6 | `key_manager.py:28` | `KEY_ROTATE_CMD_RE` — 3 providers only |
| 7 | `key_manager.py:57` | `validate_provider_key_live` — 3 branches |
| 8 | `key_manager.py:109` | `_cred_user` raises for unknown provider |
| 9 | `routes.py:844` | `/api/keys/rotate` single-key shape |

### 8.2 Reusable pieces already present

- `OpenAICompatHttpxAdapter` (`adapters.py:404`) — OpenRouter and AgentRouter are config-only additions
- `extra_headers` hook needed at `adapters.py:435`
- `supports_tools()` + `is_react` fallback (`brain.py:558`) — already handles weak models
- `_serialize_context` (`brain.py:486`) — good insertion point for the context pack

### 8.3 Verified defects in the provider layer

| Defect | Evidence |
|---|---|
| `context_window()` defined 4× and **never called** | `adapters.py:119,146,429,620`; zero call sites repo-wide |
| Budget is per-provider, not per-key | `budget.py:90` takes `provider` only |
| `check_budget` runs before key selection | `brain.py:595` |
| Auth failures tracked per-provider, session-wide | `brain.py:665-672` |
| Streaming switch is unsafe after first token | no commit-point logic in `brain.py`/adapters |
| Model IDs inconsistent / not checked live | `config.json:31-46` uses `gemini-3.5-flash-lite`; elsewere `gemini-2.5-flash` is assumed. `UNVERIFIED` — no live key in this session |

---

## 9. Runtime/side-effect map

| Side effect | Location | Guarded by |
|---|---|---|
| SQLite writes | `database.updater` via `db_session` | WAL, single writer factory |
| Audit chain append | `security_ledger.py:148,188` | HMAC key (same-user readable) |
| File ops | `pc_controller.py` | L2 + reparse/symlink check |
| Subprocess (skills) | `skill_manager.py:428` | manifest permissions + sanitized env |
| Subprocess (safe check) | `pc_controller.run_safe_check` | L3 + whitelist |
| Cloud upload | `screen_vision.py` (265 lines) | two-step prepare/authorize |
| Supabase sync | `supabase_sync.py` | opt-in key + 5 regex redactions |
| Self-evolution promote | `self_evolution_manager.py:368` | stage tests + exit-42 reload + startup health callback (`server.py:281`) |
| Reload loop | `Start_Shadow.bat:31-42` | max 3 restarts on exit code 42 |

---

## 10. Impact on the plan (corrections from P.1)

| Plan assumption | Reality | Action |
|---|---|---|
| Phase 0.5 is "mandatory before Phase 1" because Level 3 is locked | **False.** Baseline is valid; Level 3 works | Keep 0.5 for the bypass fix, **demote from blocker to Tier-B**. Phase 1 can start without it |
| `meta.json` has `files_valid: false` | Format is `{path: sha256}`, no such key; currently valid | Fix the plan's description |
| `verify_post_reload_health` is never called | **False** — wired at `server.py:281` as a callback | Remove from dead-code list |
| Dead code = `execute_task` + PlanReviewer | Larger: 10 fully dead symbols, 9 test-only | Phase 2 must wire or delete; do not add features to dead paths |
| Preferences/summaries work | Summaries are written and never read; prefs never called | A16 project memory must be built fresh, not extended from `user_prefs` |
| Storage caps configurable | Hardcoded at `storage_manager.py:28-34`; no `storage` config block | A12 backup policy must use these constants |
| 62 tests = coverage | No HTTP-level tests at all | Every Phase 0+ feature needs a route-level test |

**Net effect on sequencing:** Phase 0 → Phase 1 can start immediately after P.2 flags. Phase 0.5
(security honesty fixes) moves to run **in parallel with Phase 1**, not before it.

---

## 11. UNVERIFIED (do not build on these)

| Claim | Why not checked |
|---|---|
| Live validity of `gemini-3.5-flash-lite`, `nvidia/nemotron-3.5-lightning-30b-a3b`, `qwen/qwen3.8-27b` | No API keys exercised in this session; names look non-standard |
| Actual Hinglish ASR accuracy | No Vosk model present |
| Tray/autostart implementation | No Win32 tray host found in `backend/`; HUD copy references it |
| Cold/warm startup right now | Benchmarks date from an earlier build |
| `frontend/vendor/three.min.js` usage | Present (670 KB); `app.js` renders 2D canvas — usage not traced |
| Whether `open_url` validates every scheme | Scheme + executable-extension block seen in `security_manager.py`; full matrix not exercised |
