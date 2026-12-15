# SHADOW Skill System (Section 22)

Skills are self-contained CLI/Python capability packs stored under [`workspace/skills/`](file:///c:/Shadow/workspace/skills) and managed by [`SkillManager`](file:///c:/Shadow/backend/orchestrator/skill_manager.py).

## Package Format

```text
workspace/skills/<skill_name>/
  skill.json     # Validated against SKILL_MANIFEST_SCHEMA
  main.py        # Python entrypoint (or main.ps1 / main.js)
  assets/        # Optional bundled assets (zero symlinks/CDN)
  README.md      # Human-readable usage + ```json sample block for smoke test
  LICENSE        # Non-empty SPDX license file
```

Required `skill.json` fields: `name`, `version`, `description`, `author`, `license`, `entrypoint`, `runtime`, `permissions`, `requires_packages`, `trigger_keywords`, `input_schema`, `output_schema`, `min_ram_mb`, `offline_capable`, `level`.

## Installation Flow (Explicit Command + Level 3 Confirmation)

1. Verify explicit confirmation (`confirmed=True` / `level3_approved=True`) — SHADOW **never** auto-installs skills.
2. Inspect source directory via Section 5C path safety (reject any symlink/reparse point or traversal).
3. Validate `skill.json` strictly against `SKILL_MANIFEST_SCHEMA` and verify `LICENSE` against approved SPDX allowlist (`MIT`, `APACHE-2.0`, `BSD-2-CLAUSE`, `BSD-3-CLAUSE`, `ISC`, `MPL-2.0`, `PSF-2.0`, `UNLICENSE`, `CC0-1.0`).
4. Verify all `requires_packages` exist in [`config/packages.json`](file:///c:/Shadow/config/packages.json) with SHA-256 hashes.
5. Safely copy files to `workspace/skills/<name>/`.
6. Install Python dependencies into the project-local `.venv` (never system-wide).
7. Execute isolated smoke test; rollback on failure.
8. Register metadata in SQLite (`skills_registry`, `skill_usage_log`, `skill_affinity`) and auto-register `"skill__<name>"` into [`ToolRegistry`](file:///c:/Shadow/backend/orchestrator/tool_registry.py).
9. Record `SKILL_INSTALLED` block in [`SecurityLedger`](file:///c:/Shadow/backend/security/security_ledger.py) (hashes/permissions only — never script contents).

## 3-Tier Matching & Isolated Execution

- **Tier 1:** Fast-path keyword match (`level == 1`, enabled, not soft-disabled) -> auto-run with `"⚡ fast-path via skill: <name>"`.
- **Tier 2:** Schema + `skill_affinity` overlap match -> ranked `"recommendation"` proposals to LLM.
- **Tier 3:** Registered `"skill__<name>"` tools validated by Gates 1–6 and listed in [`prompts.py`](file:///c:/Shadow/backend/ai/prompts.py).

Every run executes as a subprocess with `cwd=workspace/skills/<name>/`, timeout `60s` default (clamped `<= 300s`), `workspace/.tmp/<task_id>/skill_input.json`, and sanitized environment (**all API keys, tokens, and secrets stripped**). Level 2/3 skills require explicit confirmation before execution.

## Reference Sample

See [`workspace/skills/example_echo/`](file:///c:/Shadow/workspace/skills/example_echo/skill.json).
