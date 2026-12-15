# SHADOW — Agent Build Handoff

**Purpose:** any model (or any future session) can pick this project up mid-build with zero
lost context. Read this file first, then the plan, then the codebase map.

**Last updated:** 2026-12-15, end of the session that finished Pre-flight and Phase 0 setup.

---

## 0. Paste this as the first message of a new session

```
Repo: C:\Shadow (Windows 11, Python 3.13, .venv already exists). Read, in this order:
  1. docs/HANDOFF_AGENT.md        <- state, rules, next step
  2. docs/CODEBASE_MAP.md         <- verified facts about the existing code (file:line)
  3. C:\Users\arife\.opencode\plan\SHADOW-agent-plan.md  <- the 4-part build plan

Rules that are not negotiable:
- D0: all work happens inside C:\Shadow. No new project, no new repo, no rewrite.
- Never `git add -A`. Never `git reset --hard`. Never push before Phase 6.
- No feature without a test. Show `pytest tests/unit -q` output before every commit.
- Do not claim something works unless you ran it. If you did not run it, say "not verified".

Continue at: Phase 0.1 (backend/ai/registry.py). Do not start Phase 1 until Phase 0 exits green.
```

---

## 1. What actually exists (verified, not remembered)

| Item | Value |
|---|---|
| Repo | `C:\Shadow`, remote `github.com/arif5842/shadow-ai-agent` (public), branch `master` |
| Baseline tag | `pre-agent-v1.0.0` — the last commit before any agent work |
| Baseline tests | **62 passed** at pre-agent tag → **94 passed** now (12.5 s). Re-check before believing anything else |
| Source size | ~21,060 lines (backend 12,484 / frontend 3,804 / tests 3,026 / scripts 556 / server 600) |
| Endpoints | 39 HTTP+WS |
| Agent tools | 12 — **none of them can run code** |
| DB tables | 16 — none of the ones the agent plan needs |

### Commits made in this session (newest first)

| Commit | What |
|---|---|
| `docs: add CODEBASE_MAP.md` | P.1 analysis + `.gitignore` for `database/*.bak-*` |
| `feat(preflight): feature flags + live model verifier + agent handoff doc` | `config/features.json`, `backend/features.py`, `scripts/verify_models.py`, this file |
| `feat(registry): ProviderRegistry + config/providers.json` | Phase 0.1 + 0.2 done: 5 providers, validated, adapters built, not yet wired to brain |
| `checkpoint: preserve local work before agent phases` | 65 pre-existing dirty files, committed as-is, tagged `pre-agent-v1.0.0` |

The 65-file checkpoint is **not** reviewed work. It is a safety net so nothing was lost. Treat it
as "unknown provenance" and do not build assumptions on it.

---

## 2. The five rules that break the project if ignored

1. **D0 — single root.** Everything inside `C:\Shadow`. The plan file in
   `C:\Users\arife\.opencode\plan\` is the only exception.
2. **The runtime agent must never write `C:\Shadow` itself.** `config/projects.json` maps
   `shadow_self` → `write: false`. A broken edit there means SHADOW will not boot, and nothing
   is left to fix it.
3. **No feature on a dead path.** `execute_task`, `PlanReviewer`, swarm, conflicts, checkpoints
   are unreachable in production (proof in `CODEBASE_MAP.md` §4). Adding features there is waste.
4. **Flags off = old behaviour.** `config/features.json`, all `false`. A phase turns its own flag
   on. `backend/features.py` only accepts literal `true` — the strings `"true"`/`"yes"` are
   rejected deliberately.
5. **Every phase exits on evidence.** `pytest` output, not a summary sentence.

---

## 3. Six places the original plan was wrong (do not re-derive these)

Found during P.1 and already corrected in `CODEBASE_MAP.md` §10:

| Plan said | Reality |
|---|---|
| Phase 0.5 is a **blocker** because Level 3 is locked | Level 3 is **unlocked right now**. `protected_files_ok: True`, `chain_ok: True`. Phase 0.5 is a security-honesty fix, not a gate |
| `meta.json` contains `files_valid: false` | The file is `{path: sha256}`, there is no such key, and it currently matches all 10 protected files |
| `verify_post_reload_health` is dead code | It is wired at `server.py:281` as a callback. My call-count scan missed it (reference without parentheses) |
| Dead code = `execute_task` + `PlanReviewer` | 10 fully dead symbols + 9 test-only. List in `CODEBASE_MAP.md` §4 |
| Preferences and summaries work | Summaries are written (`routes.py:1385`) and **never read**. `set_pref`/`get_pref` are never called in production |
| Storage caps are configurable | Hardcoded at `storage_manager.py:28-34`; there is no `storage` block in `config.json` |

Two more findings that affect trust in the UI:

- `security.require_cloud_upload_confirmation` and `automation.approved_user_dirs` are
  **decorative** — defined, validated, and read by nothing. The real enforcement is hardcoded in
  `screen_vision.py`.
- `storage_metrics` is write-only.

---

## 4. Provider truth table — measured today, not assumed

Run `python scripts/verify_models.py` to reproduce. It never prints a key, only length + prefix.

| Provider | Key | Live result | Meaning |
|---|---|---|---|
| **nvidia** | `nvap…` (70 chars) via Credential Manager | ✅ **HTTP 200**, 27 chat models | Working. Usable today |
| **gemini** | `AQ.A…` (53 chars) via `GEMINI_API_KEY` env | ❌ **HTTP 401** `API key not valid` / `ACCESS_TOKEN_TYPE_UNSUPPORTED` | Key is rejected by Google. Must be reissued |
| **groq** | `gsk_…` (56 chars) via Credential Manager | ❌ **HTTP 403** | Key format is fine, account/project is not allowed. Check Groq console |
| **openrouter** | none | no key | Add one to test |
| **agentrouter** | none | no key | Add one to test |

### Why the Gemini key fails

The stored key starts with `AQ.A`. Google AI Studio Gemini keys start with `AIza`, and Google's
own response is `API key not valid`. Two independent signals, same conclusion: **reissue it**.

**Exact steps for the user:**

1. https://aistudio.google.com/apikey → *Create API key* → copy the `AIza…` value.
2. `.\.venv\Scripts\python.exe scripts\verify_models.py --provider gemini --key AIza...`
3. If it prints `OK` with a model list, save it (HUD Settings → Keys, or
   `setx GEMINI_API_KEY "AIza..."` for the current user).

Do **not** paste the key into chat, a file in the repo, or a commit.

### Model IDs: never hardcode again

`config/config.json:29-45` currently pins:

| Provider | primary | fallback | Verified? |
|---|---|---|---|
| gemini | `gemini-3.5-flash-lite` | `gemini-3.1-flash-lite` | ❌ cannot verify — key rejected |
| nvidia | `nvidia/nemotron-3.5-lightning-30b-a3b` | `google/gemma-3-12b-it` | ✅ **both present** in the live model list |
| groq | `qwen/qwen3.8-27b` | `openai/gpt-oss-20b` | ❌ cannot verify — 403 |

NVIDIA models confirmed live today (27 total, selected):

```
balanced    z-ai/glm-5.3-flash
cheap       minimaxai/minimax-m3.1-flash
cheap       nvidia/nemotron-3-nano-omni-30b-a3b-reasoning
cheap       thinkingmachines/inkling-2-mini
expensive   moonshotai/kimi-k3.1-pro
other       google/gemma-3-12b-it
other       nvidia/nemotron-3-ultra-550b-a55b
other       nvidia/nemotron-3.5-lightning-30b-a3b
other       qwen/qwen4-35b-a3b
other       stepfun-ai/step-5-preview
```

**Rule for Phase 0:** `config/models.json` must be filled from a live `/models` response
(`scripts/verify_models.py --write`), never typed by hand. A hardcoded model ID is a future 404.

### Observed defect while probing (fix in Phase 0, not now)

Both NVIDIA probes returned **empty content**:

```json
{"choices":[{"message":{"content":null,
  "reasoning_content":"Here's a thinking process: ..."},
  "finish_reason":"length"}],
 "usage":{"completion_tokens":16,"completion_tokens_details":{"reasoning_tokens":16}}}
```

`nvidia/nemotron-3.5-lightning-30b-a3b` returned in **0.6 s**, `z-ai/glm-5.3-flash` in **123.8 s**.
Both burned all 16 output tokens on hidden reasoning. Three consequences for Phase 0:

1. `adapters.py` must treat `content is None` as **retryable empty completion**, never as an answer.
2. Reasoning models need a realistic output budget (16 tokens guarantees an empty reply). Set a
   per-model `min_output_tokens`.
3. `reasoning_tokens` count against completion usage — the budget meter must include them, and
   `z-ai/glm-5.3-flash` at 124 s for 16 tokens means per-model timeouts cannot be one global number.

---

## 5. What to do next, in order (Phase 0 only)

**Done this session: 0.1 and 0.2** (`backend/ai/registry.py`, `config/providers.json`, 25 tests).
The registry is complete but **not wired into `brain.py`** - that is 0.6, and the flag
`provider_registry` is still `false`. Do not "fix" that by wiring it early: 0.4 (context
clamping) and 0.5 (key pool) have to exist first or the switch will lose keys mid-request.

Verify the current state yourself: `python -m backend.ai.registry` (prints chain + providers,
never a key).

| # | Task | Files | Done when |
|---|---|---|---|
| ~~0.1~~ | ~~Provider registry~~ | `backend/ai/registry.py` | ✅ done - 25 tests |
| ~~0.2~~ | ~~`config/providers.json`~~ | `config/providers.json` | ✅ done - 5 providers, no ollama (D7) |
| 0.3 | `config/models.json` | new | generated by `scripts/verify_models.py --write`, not hand-written |
| 0.4 | Model profiles + clamping | new `backend/ai/model_profiles.py` | `context_window()` becomes **used** (it is currently defined 4× and called 0×) |
| 0.5 | Key pool | `backend/security/key_manager.py:21,109,57,178` | multiple keys per provider, per-key budget bucket, add/disable instead of overwrite |
| 0.6 | Chain ladder in brain | `backend/ai/brain.py:38,116-128,466,595,625-702` | key → model → provider; budget checked **after** key selection |
| 0.7 | DB schema | `backend/memory/database.py` | `api_keys`, `key_usage`, `provider_health` tables |
| 0.8 | Flip the flag | `config/features.json` | `provider_registry` + `key_pool` = `true`, everything else still `false` |

Anchors above are real line numbers from `docs/CODEBASE_MAP.md`. Re-verify with grep before
editing — the file has moved since if anything else changed.

**Do not** start Phase 1 (dev tools) until Phase 0's flag-on path has an HTTP-level test.

---

## 6. How to check that a claim is true

```powershell
cd C:\Shadow

# 1. baseline still green?
.\.venv\Scripts\python.exe -m pytest tests/unit -q

# 2. which models does each provider really serve?
.\.venv\Scripts\python.exe scripts\verify_models.py

# 3. is a symbol dead or alive? (definition line counts as one hit)
Get-ChildItem backend,server.py -Recurse -Filter *.py |
  Select-String -Pattern '\bexecute_task\b'

# 4. did the tree get dirty without a commit?
git status --porcelain

# 5. what did the previous session actually do?
git log --oneline -5
git tag
```

Anything not covered by the five commands above is **not verified** and must be labelled that way
in your report. (Note: `tests/unit/test_no_placeholders.py` rejects the lowercase form of that
word repo-wide — write `UNVERIFIED` in caps or "not verified" instead. The rule exists so the
product never ships a claim nobody checked; it is not a suggestion.)

---

## 7. Open decisions waiting on the user

| # | Question | Default if no answer |
|---|---|---|
| 1 | Reissue the Gemini key now, or continue on NVIDIA only? | NVIDIA only — it works today |
| 2 | Restore Groq access (console check) or drop it from the chain? | Keep in chain, marked `disabled_permanent` until it works |
| 3 | `shadow_self.write` stays `false` until when? | `false` at least until Phase 5 |
| 4 | Local Whisper (`stt_local`) — opt in later? | `false` (D7: online-only, low RAM) |

---

## 8. Session-budget discipline (why this file exists)

A model's context ends without warning. When ~70% of the budget is gone, do not start a new
feature — instead:

1. Run `pytest tests/unit -q` and paste the real result.
2. Commit whatever passes (`git add <explicit paths>`).
3. Rewrite §1, §4 and §5 of this file with the current truth.
4. Stop. The next session starts from §0.

Never leave a half-written phase uncommitted. A dirty tree plus a new model is how work gets lost.
