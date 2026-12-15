"""Section 21 Multi-Brain Planning & 10-Check Self-Verification Pipeline."""

from __future__ import annotations

import asyncio
import difflib
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable

import psutil

from backend.ai.budget import BudgetManager
from backend.ai.prompts import format_plan_review_prompt
from backend.ai.tool_schema import TOOL_SCHEMAS
from backend.automation.pc_controller import is_reparse_or_symlink
from backend.memory.database import DEFAULT_DB_PATH, db_session, init_db
import backend.memory.storage_manager as _default_storage_manager
from backend.recovery.logger import get_logger
from backend.security.security_manager import _HARD_DENY_TEXT_RE, _HARD_DENY_TOOLS
from config.config_manager import PACKAGES_PATH, SHADOW_ROOT, ConfigManager

logger = get_logger("shadow.plan_reviewer")

MAX_REVIEW_ITERATIONS = 3
DEFAULT_MAX_TASK_DISK_MB = 500.0
DEFAULT_MAX_STEP_RETRIES = 3
VALID_CHECK_STATUSES = frozenset({"PASS", "WARN", "FAIL", "SKIP"})

_DESTRUCTIVE_VERBS = frozenset(
    {"delete", "remove", "overwrite", "replace", "drop", "truncate", "format", "wipe"}
)
_AUTOMATION_TOOLS = frozenset(
    {"open_app", "close_app", "window_action", "open_url", "mouse_click", "keyboard_type"}
)
_UNVERIFIED_MARKERS = ("tbd", "todo", "unverified", "guess", "placeholder", "fake-")
_CDN_PREFIXES = ("https://cdn.", "http://cdn.", "//cdn.")

LLMCallFn = Callable[[str, str, float], Awaitable[dict[str, Any] | str] | dict[str, Any] | str]
RewriterFn = Callable[[dict[str, Any], dict[str, Any]], Awaitable[dict[str, Any]] | dict[str, Any]]
AuditHook = Callable[[str, str, dict[str, Any]], None]


def _normalize_plan(plan: dict[str, Any] | list[dict[str, Any]]) -> dict[str, Any]:
    if isinstance(plan, list):
        return {"goal": "Execute steps", "steps": [dict(s) for s in plan]}
    norm = dict(plan or {})
    norm["steps"] = [dict(s) for s in norm.get("steps", [])]
    norm.setdefault("goal", str(norm.get("title") or "Execute task"))
    return norm


def _load_approved_packages(packages_path: Path | None = None) -> set[str]:
    target = Path(packages_path) if packages_path else PACKAGES_PATH
    if not target.exists():
        return set()
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        return {str(k).lower() for k in (data.get("approved_packages") or {}).keys()}
    except Exception:
        return set()


def _parse_llm_verdict(raw: dict[str, Any] | str) -> tuple[str, float, str, int]:
    if isinstance(raw, dict):
        if "status" not in raw:
            return "FAIL", 0.0, "Malformed LLM verdict: missing 'status' field.", max(
                0, int(raw.get("total_tokens", 0) or 0)
            )
        status = str(raw["status"]).upper().strip()
        if status not in {"PASS", "WARN", "FAIL"}:
            return "FAIL", 0.0, f"Invalid LLM verdict status: {status!r}.", max(
                0, int(raw.get("total_tokens", 0) or 0)
            )
        conf = float(raw.get("confidence", 0.85))
        reason = str(raw.get("reason") or raw.get("text") or "LLM review completed.")
        tokens = int(raw.get("total_tokens", 0) or 0)
        return status, max(0.0, min(1.0, conf)), reason, max(0, tokens)

    text = str(raw or "").strip()
    if not text:
        return "FAIL", 0.0, "Empty or missing LLM reviewer verdict.", 0
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return _parse_llm_verdict(parsed)
    except Exception:
        pass

    upper = text.upper()
    if re.search(r"\bFAIL\b", upper):
        return "FAIL", 0.35, text, 250
    if re.search(r"\bWARN\b", upper):
        return "WARN", 0.65, text, 250
    if re.search(r"\bPASS\b", upper):
        return "PASS", 0.85, text, 250
    return "FAIL", 0.0, f"Malformed reviewer verdict without PASS/WARN/FAIL: {text[:120]}", 250


def _make_check(
    check_num: int,
    name: str,
    status: str,
    reason: str,
    *,
    llm_cost: int = 0,
    provider: str = "deterministic",
    confidence: float | None = None,
) -> dict[str, Any]:
    return {
        "check_num": check_num,
        "name": name,
        "status": status,
        "reason": reason,
        "llm_cost": int(llm_cost),
        "provider": provider,
        "confidence": confidence,
    }


def check_deterministic_sanity(
    plan: dict[str, Any] | list[dict[str, Any]],
    task_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Check 2 (deterministic): paths, tool registry, packages, signals, and RAM guard."""
    p = _normalize_plan(plan)
    ctx = dict(task_context or {})
    steps = p["steps"]
    if not steps:
        return _make_check(2, "DETERMINISTIC_SANITY", "FAIL", "Plan has zero steps.")

    allowed_tools = set(ctx.get("allowed_tools") or TOOL_SCHEMAS.keys())
    approved_pkgs = set(ctx.get("approved_packages") or _load_approved_packages())
    pkg_approved = bool(ctx.get("packages_user_approved", False))

    for idx, step in enumerate(steps, start=1):
        tool = str(step.get("tool_name") or "").strip()
        is_non_tool = bool(step.get("non_tool")) or str(step.get("step_type", "")).lower() == "manual"
        if not tool and not is_non_tool:
            return _make_check(
                2, "DETERMINISTIC_SANITY", "FAIL", f"Step {idx}: missing tool_name for executable step."
            )
        if tool and tool not in allowed_tools:
            return _make_check(
                2, "DETERMINISTIC_SANITY", "FAIL", f"Step {idx}: unknown tool '{tool}' not in tool_registry."
            )
        verify_sig = (
            step.get("verify_signal")
            or step.get("success_signal")
            or step.get("verify")
        )
        if not verify_sig:
            return _make_check(
                2, "DETERMINISTIC_SANITY", "FAIL", f"Step {idx}: missing verifiable success signal."
            )
        raw_path = step.get("file_path") or (step.get("arguments") or {}).get("path")
        if raw_path:
            fpath = Path(str(raw_path))
            if ".." in fpath.parts:
                return _make_check(
                    2, "DETERMINISTIC_SANITY", "FAIL", f"Step {idx}: path traversal rejected ({raw_path})."
                )
            if not fpath.exists() and not fpath.parent.exists() and not step.get("create_parents", True):
                return _make_check(
                    2, "DETERMINISTIC_SANITY", "FAIL", f"Step {idx}: parent directory missing for {raw_path}."
                )

    for pkg in p.get("packages", []):
        if str(pkg).lower() not in approved_pkgs and not pkg_approved:
            return _make_check(
                2, "DETERMINISTIC_SANITY", "FAIL", f"Package '{pkg}' is not in config/packages.json allowlist."
            )

    est_ram_gb = float(p.get("estimated_peak_ram_gb") or ctx.get("estimated_peak_ram_gb") or 0.5)
    avail_gb = ctx.get("available_ram_gb")
    if avail_gb is None:
        avail_gb = psutil.virtual_memory().available / (1024 ** 3)
    if est_ram_gb >= (float(avail_gb) - 1.0):
        return _make_check(
            2,
            "DETERMINISTIC_SANITY",
            "FAIL",
            f"RAM guard failed: estimated peak {est_ram_gb:.2f} GB >= available-1GB ({float(avail_gb) - 1.0:.2f} GB).",
        )

    return _make_check(2, "DETERMINISTIC_SANITY", "PASS", "Paths, tools, packages, signals, and RAM verified.")


def check_feasibility_vs_reality(
    plan: dict[str, Any] | list[dict[str, Any]],
    task_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Check 5 (deterministic): verified versions, permissions, HARD_DENY, and symlink safety."""
    p = _normalize_plan(plan)
    ctx = dict(task_context or {})

    if p.get("unverified_refs") or ctx.get("unverified_refs"):
        return _make_check(5, "FEASIBILITY_VS_REALITY", "FAIL", "Plan contains unverified API/model/version claims.")

    plan_blob = json.dumps(p, ensure_ascii=False).lower()
    if any(marker in plan_blob for marker in _UNVERIFIED_MARKERS):
        return _make_check(5, "FEASIBILITY_VS_REALITY", "FAIL", "Unverified version/hash placeholder detected.")

    if _HARD_DENY_TEXT_RE.search(plan_blob):
        return _make_check(5, "FEASIBILITY_VS_REALITY", "FAIL", "HARD_DENY command pattern detected in plan.")

    confirmed_l3 = bool(ctx.get("confirmed", False))
    for idx, step in enumerate(p["steps"], start=1):
        tool = str(step.get("tool_name") or "").lower().strip()
        if tool in _HARD_DENY_TOOLS:
            return _make_check(5, "FEASIBILITY_VS_REALITY", "FAIL", f"Step {idx}: HARD_DENY tool '{tool}' forbidden.")
        level = str(step.get("permission_level") or "LEVEL_1").upper()
        if level == "LEVEL_3" and not (confirmed_l3 or step.get("level3_approved")):
            return _make_check(
                5, "FEASIBILITY_VS_REALITY", "FAIL", f"Step {idx}: LEVEL_3 action requires explicit user confirmation."
            )
        raw_path = step.get("file_path") or (step.get("arguments") or {}).get("path")
        if raw_path:
            fp = Path(str(raw_path))
            if fp.exists() and is_reparse_or_symlink(fp):
                return _make_check(
                    5, "FEASIBILITY_VS_REALITY", "FAIL", f"Step {idx}: symlink/reparse point blocked ({raw_path})."
                )
        if step.get("symlink_risk"):
            return _make_check(5, "FEASIBILITY_VS_REALITY", "FAIL", f"Step {idx}: flagged symlink/reparse-point risk.")

    if p.get("requires_online_install") and not ctx.get("user_approved_install", False):
        return _make_check(5, "FEASIBILITY_VS_REALITY", "FAIL", "Unapproved online dependency install requested.")

    return _make_check(5, "FEASIBILITY_VS_REALITY", "PASS", "Versions verified, permissions valid, zero HARD_DENY/symlink issues.")


def check_offline_guarantee(
    plan: dict[str, Any] | list[dict[str, Any]],
    task_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Check 6 (deterministic): local asset bundling and cloud fallback verification."""
    p = _normalize_plan(plan)
    if p.get("assets_bundled_locally") is False or p.get("cdn_assets"):
        return _make_check(6, "OFFLINE_GUARANTEE", "FAIL", "External CDN or unbundled remote asset referenced.")

    plan_blob = json.dumps(p, ensure_ascii=False).lower()
    if any(prefix in plan_blob for prefix in _CDN_PREFIXES):
        return _make_check(6, "OFFLINE_GUARANTEE", "FAIL", "External CDN URL found — zero-CDN rule violated.")

    for idx, step in enumerate(p["steps"], start=1):
        if step.get("cloud_only"):
            level = str(step.get("permission_level") or "").upper()
            has_fallback = bool(step.get("local_fallback"))
            if level != "LEVEL_2" or not has_fallback:
                return _make_check(
                    6,
                    "OFFLINE_GUARANTEE",
                    "FAIL",
                    f"Step {idx}: cloud-only step must be labeled LEVEL_2 and declare local_fallback.",
                )

    return _make_check(6, "OFFLINE_GUARANTEE", "PASS", "All assets bundled locally and cloud steps properly guarded.")


def check_recovery_readiness(
    plan: dict[str, Any] | list[dict[str, Any]],
    task_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Check 7 (deterministic): backups for destructive ops, resumable checkpoints, file rollback."""
    p = _normalize_plan(plan)
    ctx = dict(task_context or {})

    if p.get("resumable_checkpoint") is False or ctx.get("resumable_checkpoint") is False:
        return _make_check(7, "RECOVERY_READINESS", "FAIL", "Task lacks resumable SQLite checkpoint.")

    for idx, step in enumerate(p["steps"], start=1):
        args = step.get("arguments") or {}
        op_name = str(args.get("operation") or step.get("operation") or "").lower().strip()
        action_text = f"{step.get('action', '')} {op_name} {step.get('tool_name', '')} {step.get('title', '')}".lower()
        is_read_only = op_name in {"read", "list", "search", "stat", "info"}
        is_destructive = (not is_read_only) and (
            bool(step.get("destructive")) or any(v in action_text for v in _DESTRUCTIVE_VERBS)
        )
        if is_destructive and not (step.get("backup") or step.get("checkpoint") or step.get("rollback_path")):
            return _make_check(
                7, "RECOVERY_READINESS", "FAIL", f"Step {idx}: destructive operation missing backup/checkpoint."
            )
        if step.get("modifies_files") and not (step.get("rollback_path") or step.get("staged_replace", False)):
            return _make_check(
                7, "RECOVERY_READINESS", "FAIL", f"Step {idx}: file modification missing rollback path."
            )

    return _make_check(7, "RECOVERY_READINESS", "PASS", "Backups, resumable checkpoints, and rollback paths present.")


def check_storage_impact(
    plan: dict[str, Any] | list[dict[str, Any]],
    task_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Check 8 (deterministic): validate estimated disk write against storage_manager caps and retries (<= 3).

    Wired directly to `backend.memory.storage_manager` (Section 23).
    Returns {"check_num": 8, "name": "STORAGE_IMPACT", "status": ..., "reason": ..., "llm_cost": 0}.
    """
    storage_manager = sys.modules.get("backend.memory.storage_manager", _default_storage_manager)

    p = _normalize_plan(plan)
    ctx = dict(task_context or {})

    cfg_mgr = ctx.get("config_manager")
    caps = (
        storage_manager.get_storage_caps(cfg_mgr)
        if cfg_mgr is not None
        else storage_manager.get_storage_caps()
    ) or {}
    cap_mb = float(
        ctx.get("config_max_task_disk_mb")
        or caps.get("max_task_disk_mb", getattr(storage_manager, "MAX_TASK_DISK_WRITE_MB", DEFAULT_MAX_TASK_DISK_MB))
    )
    cap_source = "storage_manager"

    mgr = ctx.get("storage_manager")
    if mgr is not None and hasattr(mgr, "enforce_caps"):
        cap_state = mgr.enforce_caps()
        if cap_state.get("blocked_non_essential") and bool(p.get("non_essential_write")):
            return _make_check(
                8,
                "STORAGE_IMPACT",
                "FAIL",
                "SHADOW storage >= 100% cap: non-essential disk writes blocked by storage_manager.",
            )

    for idx, step in enumerate(p["steps"], start=1):
        if step.get("unbounded_loop"):
            return _make_check(8, "STORAGE_IMPACT", "FAIL", f"Step {idx}: unbounded retry/loop rejected.")
        retries = int(step.get("max_retries", 2) or 0)
        if retries > DEFAULT_MAX_STEP_RETRIES:
            return _make_check(
                8,
                "STORAGE_IMPACT",
                "FAIL",
                f"Step {idx}: max_retries={retries} exceeds Section 20.6 cap ({DEFAULT_MAX_STEP_RETRIES}).",
            )

    est_disk_mb = float(p.get("estimated_disk_mb") or ctx.get("estimated_disk_mb") or 1.0)
    if est_disk_mb > cap_mb:
        return _make_check(
            8,
            "STORAGE_IMPACT",
            "WARN",
            f"Estimated disk write {est_disk_mb:.1f} MB > {cap_mb:.0f} MB cap ({cap_source}) — Boss note required.",
        )

    return _make_check(
        8,
        "STORAGE_IMPACT",
        "PASS",
        f"Estimated disk write {est_disk_mb:.1f} MB within {cap_mb:.0f} MB ({cap_source}); retries bounded.",
    )


def check_human_like_step_order(
    plan: dict[str, Any] | list[dict[str, Any]],
    task_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Check 9 (deterministic): automation steps require LAUNCH -> WAIT -> INTERACT -> VERIFY."""
    p = _normalize_plan(plan)
    for idx, step in enumerate(p["steps"], start=1):
        tool = str(step.get("tool_name") or "").lower().strip()
        is_auto = (str(step.get("category") or "").lower() == "automation") or (tool in _AUTOMATION_TOOLS)
        if not is_auto:
            continue
        phases = [str(ph).upper() for ph in (step.get("phases") or [])]
        has_wait = bool(step.get("wait_ready")) and (not phases or "WAIT" in phases)
        has_verify = bool(step.get("verify_signal") or step.get("verify")) and (not phases or "VERIFY" in phases)
        if phases:
            if not {"LAUNCH", "WAIT", "VERIFY"} <= set(phases):
                return _make_check(
                    9,
                    "HUMAN_LIKE_STEP_ORDER",
                    "FAIL",
                    f"Step {idx} ({tool or step.get('title', 'automation')}): phases must include LAUNCH, WAIT, and VERIFY.",
                )
            i_launch = phases.index("LAUNCH")
            i_wait = phases.index("WAIT")
            i_verify = phases.index("VERIFY")
            i_interact = phases.index("INTERACT") if "INTERACT" in phases else None
            order_ok = (i_launch < i_wait < i_verify) and (
                i_interact is None or (i_wait < i_interact < i_verify)
            )
            if not order_ok:
                return _make_check(
                    9,
                    "HUMAN_LIKE_STEP_ORDER",
                    "FAIL",
                    f"Step {idx}: invalid phase order {phases} (required LAUNCH -> WAIT -> INTERACT -> VERIFY).",
                )
        if not has_wait or not has_verify:
            return _make_check(
                9,
                "HUMAN_LIKE_STEP_ORDER",
                "FAIL",
                f"Step {idx} ({tool or step.get('title', 'automation')}): missing WAIT or VERIFY phase.",
            )

    return _make_check(9, "HUMAN_LIKE_STEP_ORDER", "PASS", "Automation steps enforce LAUNCH->WAIT->INTERACT->VERIFY.")


def check_final_composite_score(checks: list[dict[str, Any]]) -> dict[str, Any]:
    """Check 10 (deterministic): accept only if FAIL == 0 and WARN <= 2."""
    fail_count = sum(1 for c in checks if c["status"] == "FAIL")
    warn_count = sum(1 for c in checks if c["status"] == "WARN")
    confs = [float(c["confidence"]) for c in checks if c.get("confidence") is not None]
    avg_conf = round(sum(confs) / len(confs), 3) if confs else 1.0

    if fail_count > 0 or warn_count > 2:
        return _make_check(
            10,
            "FINAL_COMPOSITE_SCORE",
            "FAIL",
            f"REJECT: fail_count={fail_count}, warn_count={warn_count} (limit: 0 FAIL, <=2 WARN), avg_conf={avg_conf}.",
            confidence=avg_conf,
        )
    return _make_check(
        10,
        "FINAL_COMPOSITE_SCORE",
        "PASS",
        f"ACCEPT: 0 FAIL, {warn_count} WARN, avg_conf={avg_conf}.",
        confidence=avg_conf,
    )


class PlanReviewer:
    """Orchestrates Section 21 10-check verification, provider rotation, DB persistence, and iteration."""

    def __init__(
        self,
        *,
        config_manager: ConfigManager | None = None,
        budget_manager: BudgetManager | None = None,
        db_path: Path | None = None,
        llm_call_fn: LLMCallFn | None = None,
        audit_hook: AuditHook | None = None,
    ) -> None:
        self.config = config_manager or ConfigManager()
        self._db_path = Path(db_path) if db_path else DEFAULT_DB_PATH
        init_db(self._db_path)
        self.budget = budget_manager or BudgetManager(
            db_path=self._db_path,
            caps=self.config.get("ai.budgets", {}),
        )
        self.llm_call_fn = llm_call_fn
        self.audit_hook = audit_hook

    @staticmethod
    def should_review_task(
        prompt: str,
        *,
        permission_level: str = "LEVEL_1",
        file_count: int = 1,
        step_count: int = 1,
    ) -> bool:
        """Return True when Section 21.2 requires the 10-check review pipeline."""
        lower = (prompt or "").lower()
        if any(kw in lower for kw in ("properly", "plan banao", "soch ke karo", "shadow, plan verify karo")):
            return True
        if str(permission_level).upper() in {"LEVEL_2", "LEVEL_3"}:
            return True
        if file_count > 1 or step_count > 3:
            return True
        return False

    def _select_providers(self, available: list[str]) -> tuple[list[str], bool]:
        clean = [str(p).lower().strip() for p in available if p]
        if not clean:
            return ["gemini", "nvidia", "groq"], False
        if len(clean) == 1:
            return [clean[0], clean[0], clean[0]], True
        rotated = [clean[i % len(clean)] for i in range(3)]
        return rotated, len(set(rotated)) < 3

    async def _invoke_llm(self, provider: str, prompt_text: str, temperature: float) -> tuple[str, float, str, int]:
        if self.llm_call_fn is None:
            raise RuntimeError("No LLM reviewer configured for _invoke_llm.")
        out = self.llm_call_fn(provider, prompt_text, temperature)
        if asyncio.iscoroutine(out) or hasattr(out, "__await__"):
            out = await out
        status, conf, reason, tokens = _parse_llm_verdict(out)
        if provider in {"gemini", "nvidia", "groq"} and tokens > 0:
            self.budget.record_usage(provider=provider, total_tokens=tokens)
        return status, conf, reason, tokens

    def _next_version_for_task(self, task_id: str) -> int:
        with db_session(self._db_path) as conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(version), 0) AS max_ver FROM plan_reviews WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            return int(row["max_ver"]) + 1 if row else 1

    def _persist_review_rows(self, task_id: str, version: int, checks: list[dict[str, Any]]) -> None:
        ts = datetime.now(timezone.utc).isoformat()
        with db_session(self._db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            for chk in checks:
                conn.execute(
                    """
                    INSERT INTO plan_reviews (
                        task_id, version, check_num, status, reason, llm_cost, ts
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        task_id,
                        int(version),
                        int(chk["check_num"]),
                        str(chk["status"]),
                        str(chk["reason"]),
                        int(chk.get("llm_cost", 0)),
                        ts,
                    ),
                )

    @staticmethod
    def get_reviews_for_task(task_id: str, db_path: Path | None = None) -> list[dict[str, Any]]:
        """Query persisted plan_reviews rows ordered by version and check_num."""
        target = Path(db_path) if db_path else DEFAULT_DB_PATH
        init_db(target)
        with db_session(target) as conn:
            rows = conn.execute(
                """
                SELECT id, task_id, version, check_num, status, reason, llm_cost, ts
                FROM plan_reviews
                WHERE task_id = ?
                ORDER BY version ASC, check_num ASC, id ASC
                """,
                (task_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    async def run_checks(
        self,
        plan: dict[str, Any] | list[dict[str, Any]],
        task_context: dict[str, Any] | None = None,
        *,
        version: int | None = None,
        task_id: str | None = None,
    ) -> dict[str, Any]:
        """Run all 10 checks in order and return {checks[], verdict, iteration, ...}."""
        p = _normalize_plan(plan)
        ctx = dict(task_context or {})
        mode = str(ctx.get("mode") or self.config.get("mode", "OFFLINE")).upper()
        providers_avail = list(
            ctx.get("available_providers")
            or (["ollama"] if mode == "OFFLINE" else self.config.get("ai.provider_priority", ["gemini", "nvidia", "groq"]))
        )

        # Assess budget BEFORE selecting provider rotation so exhausted providers are excluded.
        budget_info = self.budget.assess_plan_review_budget(
            providers_avail,
            estimated_tokens_per_check=int(ctx.get("estimated_tokens_per_check", 1500)),
        )
        eligible_providers = [
            *budget_info.get("usable_providers", []),
            *budget_info.get("uncapped_providers", []),
        ]
        assigned_slots = list(budget_info.get("assigned_providers", []))
        if len(assigned_slots) == 3:
            rotated = assigned_slots
            single_provider_warn = len(set(rotated)) == 1
        elif eligible_providers:
            rotated, single_provider_warn = self._select_providers(eligible_providers)
        else:
            rotated, single_provider_warn = ["deterministic", "deterministic", "deterministic"], False

        has_llm_runner = self.llm_call_fn is not None
        deterministic_only = (
            (mode == "OFFLINE")
            or bool(budget_info["deterministic_only"])
            or (not has_llm_runner)
        )
        hud_warning = budget_info["hud_warning"]
        if mode == "OFFLINE":
            hud_label = "OFFLINE REVIEW — deterministic only"
            review_mode = "OFFLINE REVIEW"
        elif budget_info["deterministic_only"]:
            hud_label = "BUDGET FALLBACK — deterministic only"
            review_mode = "BUDGET FALLBACK"
        elif not has_llm_runner:
            hud_label = "DETERMINISTIC FALLBACK — no LLM reviewer configured"
            review_mode = "DETERMINISTIC FALLBACK"
        else:
            hud_label = "MULTI-BRAIN REVIEW"
            review_mode = "MULTI-BRAIN"

        resolved_version = (
            int(version)
            if version is not None
            else (self._next_version_for_task(task_id) if task_id else 1)
        )

        goal = str(p.get("goal") or "Execute task")
        plan_text = json.dumps(p["steps"], ensure_ascii=False, indent=2)
        checks: list[dict[str, Any]] = []

        # CHECK 1 — Self Review
        if deterministic_only:
            c1_status = "PASS" if p["steps"] else "FAIL"
            checks.append(
                _make_check(
                    1,
                    "SELF_REVIEW",
                    c1_status,
                    f"Deterministic self-check: {len(p['steps'])} ordered steps ({hud_label}).",
                    provider="deterministic",
                    confidence=0.8 if c1_status == "PASS" else 0.0,
                )
            )
        else:
            prompt1 = format_plan_review_prompt("self_review", goal, plan_text)
            st1, cf1, r1, tk1 = await self._invoke_llm(rotated[0], prompt1, 0.2)
            checks.append(_make_check(1, "SELF_REVIEW", st1, r1, llm_cost=tk1, provider=rotated[0], confidence=cf1))

        # CHECK 2 — Deterministic Sanity
        checks.append(check_deterministic_sanity(p, ctx))

        # CHECK 3 — Cross-Provider Review A
        if mode == "OFFLINE":
            checks.append(_make_check(3, "CROSS_PROVIDER_REVIEW", "SKIP", "Skipped in OFFLINE REVIEW mode."))
        elif deterministic_only:
            skip_reason = hud_warning or (
                "No LLM reviewer configured — deterministic fallback."
                if not has_llm_runner
                else "Budget near cap — skipped LLM Check 3."
            )
            checks.append(_make_check(3, "CROSS_PROVIDER_REVIEW", "SKIP", skip_reason))
        else:
            prompt3 = format_plan_review_prompt("cross_provider", goal, plan_text)
            st3, cf3, r3, tk3 = await self._invoke_llm(rotated[1], prompt3, 0.3)
            if single_provider_warn and st3 == "PASS":
                st3 = "WARN"
                r3 = f"Single provider mode ({rotated[1]}): {r3}"
            checks.append(
                _make_check(3, "CROSS_PROVIDER_REVIEW", st3, r3, llm_cost=tk3, provider=rotated[1], confidence=cf3)
            )

        # CHECK 4 — Adversarial Red Team
        if mode == "OFFLINE":
            checks.append(_make_check(4, "ADVERSARIAL_RED_TEAM", "SKIP", "Skipped in OFFLINE REVIEW mode."))
        elif deterministic_only:
            skip_reason4 = hud_warning or (
                "No LLM reviewer configured — deterministic fallback."
                if not has_llm_runner
                else "Budget near cap — skipped LLM Check 4."
            )
            checks.append(_make_check(4, "ADVERSARIAL_RED_TEAM", "SKIP", skip_reason4))
        else:
            prompt4 = format_plan_review_prompt("red_team", goal, plan_text)
            st4, cf4, r4, tk4 = await self._invoke_llm(rotated[2], prompt4, 0.5)
            checks.append(
                _make_check(4, "ADVERSARIAL_RED_TEAM", st4, r4, llm_cost=tk4, provider=rotated[2], confidence=cf4)
            )

        # CHECK 5..9 — Deterministic checks
        checks.append(check_feasibility_vs_reality(p, ctx))
        checks.append(check_offline_guarantee(p, ctx))
        checks.append(check_recovery_readiness(p, ctx))
        checks.append(check_storage_impact(p, ctx))
        checks.append(check_human_like_step_order(p, ctx))

        # CHECK 10 — Composite Score
        c10 = check_final_composite_score(checks)
        checks.append(c10)

        verdict = "ACCEPT" if c10["status"] == "PASS" else "REJECT"
        fail_count = sum(1 for c in checks if c["status"] == "FAIL")
        warn_count = sum(1 for c in checks if c["status"] == "WARN")
        passed_count = sum(1 for c in checks if c["status"] == "PASS")
        total_cost = sum(int(c.get("llm_cost", 0)) for c in checks)

        if task_id:
            self._persist_review_rows(task_id, resolved_version, checks)

        if self.audit_hook is not None:
            self.audit_hook(
                "PLAN_REVIEW",
                task_id or "plan_reviewer.py",
                {
                    "version": resolved_version,
                    "verdict": verdict,
                    "checks": [{"check_num": c["check_num"], "status": c["status"]} for c in checks],
                    "cost": total_cost,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                },
            )

        return {
            "task_id": task_id,
            "version": resolved_version,
            "iteration": resolved_version,
            "verdict": verdict,
            "review_mode": review_mode,
            "hud_label": hud_label,
            "hud_summary": f"Plan Review: {passed_count}/10 · {warn_count} warnings",
            "hud_warning": hud_warning,
            "checks": checks,
            "fail_count": fail_count,
            "warn_count": warn_count,
            "passed_count": passed_count,
            "total_llm_cost": total_cost,
            "avg_confidence": c10["confidence"],
        }

    async def review_and_iterate(
        self,
        plan: dict[str, Any] | list[dict[str, Any]],
        task_context: dict[str, Any] | None = None,
        *,
        rewriter_fn: RewriterFn | None = None,
        task_id: str | None = None,
        max_iterations: int = MAX_REVIEW_ITERATIONS,
    ) -> dict[str, Any]:
        """Review plan and rewrite on REJECT up to max 3 iterations; stop honestly if still rejected."""
        limit = min(max(1, int(max_iterations)), MAX_REVIEW_ITERATIONS)
        current_plan = _normalize_plan(plan)
        history: list[dict[str, Any]] = []
        last_diff = ""
        base_ver = (self._next_version_for_task(task_id) - 1) if task_id else 0

        for iteration in range(1, limit + 1):
            db_version = base_ver + iteration
            review = await self.run_checks(
                current_plan,
                task_context,
                version=db_version,
                task_id=task_id,
            )
            history.append(review)
            if review["verdict"] == "ACCEPT":
                return {
                    "accepted": True,
                    "verdict": "ACCEPT",
                    "iteration": iteration,
                    "plan": current_plan,
                    "review": review,
                    "history": history,
                    "diff": last_diff,
                    "message": review["hud_summary"],
                }

            if iteration >= limit or rewriter_fn is None:
                issues = "; ".join(
                    f"C{c['check_num']}({c['status']}): {c['reason']}"
                    for c in review["checks"]
                    if c["status"] in {"FAIL", "WARN"} and c["check_num"] != 10
                )
                return {
                    "accepted": False,
                    "verdict": "REJECT",
                    "iteration": iteration,
                    "stopped_honestly": True,
                    "plan": current_plan,
                    "review": review,
                    "history": history,
                    "diff": last_diff,
                    "issues": issues,
                    "message": f"Boss, plan {iteration} baar reject hua. Issues: {issues}. Aap decide karo.",
                }

            before_txt = json.dumps(current_plan, ensure_ascii=False, indent=2).splitlines(keepends=True)
            rewritten = rewriter_fn(current_plan, review)
            if asyncio.iscoroutine(rewritten) or hasattr(rewritten, "__await__"):
                rewritten = await rewritten
            current_plan = _normalize_plan(rewritten)
            after_txt = json.dumps(current_plan, ensure_ascii=False, indent=2).splitlines(keepends=True)
            last_diff = "".join(
                difflib.unified_diff(
                    before_txt,
                    after_txt,
                    fromfile=f"plan_v{iteration}.json",
                    tofile=f"plan_v{iteration + 1}.json",
                )
            )

        # Unreachable fallback
        return {
            "accepted": False,
            "verdict": "REJECT",
            "iteration": limit,
            "stopped_honestly": True,
            "plan": current_plan,
            "review": history[-1],
            "history": history,
            "diff": last_diff,
            "message": f"Boss, plan {limit} baar reject hua. Aap decide karo.",
        }
