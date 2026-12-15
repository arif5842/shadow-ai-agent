"""Section 20 Human-Like Execution Model unit tests."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from backend.ai.brain import (
    MAX_SILENT_RETRIES,
    PLAN_STEP_FAILED,
    PLAN_STEP_START,
    PLAN_STEP_VERIFIED,
    ShadowBrain,
)
from backend.ai.budget import BudgetManager
from backend.ai.prompts import BASE_SYSTEM_PROMPT, build_system_prompt
from backend.orchestrator.task_state_manager import TaskStateManager
from config.config_manager import SHADOW_ROOT, ConfigManager


def _make_brain(tmp_path: Path) -> ShadowBrain:
    cfg_file = tmp_path / "config.json"
    cfg_file.write_text("{}", encoding="utf-8")
    cfg = ConfigManager(config_path=cfg_file)
    budget = BudgetManager(db_path=tmp_path / "budget.db")
    return ShadowBrain(config_manager=cfg, budget_manager=budget, adapters={})


def test_section20_prompts_and_docs_mirror() -> None:
    prompt = build_system_prompt(language="hinglish", mode="ONLINE")
    assert "HUMAN-LIKE EXECUTION MODEL (SECTION 20" in BASE_SYSTEM_PROMPT
    assert "THINK -> PLAN -> ACT -> OBSERVE -> VERIFY -> REPORT" in prompt
    assert "SELF-CHECK BEFORE EVERY FINAL REPLY" in prompt

    sys_doc = (SHADOW_ROOT / "docs" / "SYSTEM_PROMPT.md").read_text(encoding="utf-8")
    assert "Human-Like Execution Model (Section 20)" in sys_doc
    assert "PLAN_STEP_START" in sys_doc
    assert "PLAN_STEP_VERIFIED" in sys_doc
    assert "PLAN_STEP_FAILED" in sys_doc


def test_plan_emitted_before_first_tool_call_and_step_gating(tmp_path: Path) -> None:
    brain = _make_brain(tmp_path)
    timeline: list[tuple[str, str]] = []
    ws_events: list[dict[str, Any]] = []

    def emit_plan(plan: list[str]) -> None:
        timeline.append(("PLAN", f"{len(plan)} steps"))

    async def ws_callback(event: dict[str, Any]) -> None:
        ws_events.append(event)
        timeline.append(("EVENT", f"{event['type']}:{event['step_id']}"))

    async def exec_step(step: dict[str, Any]) -> dict[str, Any]:
        sid = step["step_id"]
        timeline.append(("EXEC", sid))
        return {"ok": True, "step": sid}

    steps = [
        {"step_id": "s1", "title": "Launch Notepad"},
        {"step_id": "s2", "title": "Verify Window Focus"},
    ]
    res = asyncio.run(
        brain.execute_human_loop(
            plan_steps=steps,
            step_executor=exec_step,
            plan_emitter=emit_plan,
            step_callback=ws_callback,
        )
    )

    assert res.ok is True
    assert res.plan_emitted_before_act is True
    assert timeline[0][0] == "PLAN"
    # Step 1 must complete VERIFIED before Step 2 START/EXEC runs.
    idx_s1_verified = timeline.index(("EVENT", f"{PLAN_STEP_VERIFIED}:s1"))
    idx_s2_start = timeline.index(("EVENT", f"{PLAN_STEP_START}:s2"))
    idx_s2_exec = timeline.index(("EXEC", "s2"))
    assert idx_s1_verified < idx_s2_start < idx_s2_exec
    assert [e["type"] for e in ws_events] == [
        PLAN_STEP_START,
        PLAN_STEP_VERIFIED,
        PLAN_STEP_START,
        PLAN_STEP_VERIFIED,
    ]


def test_failure_honest_report_and_no_silent_retry_gt_2(tmp_path: Path) -> None:
    brain = _make_brain(tmp_path)
    attempts_per_step: dict[str, int] = {}
    ws_events: list[dict[str, Any]] = []

    async def failing_exec(step: dict[str, Any]) -> dict[str, Any]:
        sid = step["step_id"]
        attempts_per_step[sid] = attempts_per_step.get(sid, 0) + 1
        if sid == "s1":
            return {"ok": True}
        return {"ok": False, "error": "Element not found: Save button"}

    res = asyncio.run(
        brain.execute_human_loop(
            plan_steps=[
                {"step_id": "s1", "title": "Open target window"},
                {"step_id": "s2", "title": "Click Save button"},
                {"step_id": "s3", "title": "Confirm file written"},
            ],
            step_executor=failing_exec,
            step_callback=lambda ev: ws_events.append(ev),
            max_silent_retries=5,  # Must still be hard-capped to MAX_SILENT_RETRIES (2)
        )
    )

    assert MAX_SILENT_RETRIES == 2
    assert res.ok is False
    assert res.status == "Partial"
    assert res.retries_used == 2
    assert attempts_per_step["s2"] == 3  # 1 initial attempt + max 2 silent retries
    assert "s3" not in attempts_per_step  # Step 3 blocked because Step 2 failed
    assert res.stopped_on_step == "s2"
    assert "Element not found: Save button" in res.report_text
    assert "Status: Done" not in res.report_text
    assert any(
        ev["type"] == PLAN_STEP_FAILED and ev["step_id"] == "s2" for ev in ws_events
    )


def test_self_check_blocks_done_without_verification(tmp_path: Path) -> None:
    brain = _make_brain(tmp_path)
    blocked = brain.self_check_report(
        "Boss, sab kuch done and fixed!",
        [
            {"step_id": "s1", "status": "VERIFIED"},
            {"step_id": "s2", "status": "ATTEMPTED"},
        ],
    )
    assert blocked["ok"] is False
    assert blocked["blocked"] is True
    assert "s2" in blocked["unverified_steps"]
    assert "done" not in blocked["safe_reply"].lower()

    allowed = brain.self_check_report(
        "Status: Done\nWhat I did: Step 1 & Step 2 verified.",
        [
            {"step_id": "s1", "status": "VERIFIED"},
            {"step_id": "s2", "status": "VERIFIED"},
        ],
    )
    assert allowed["ok"] is True
    assert allowed["blocked"] is False


def test_task_state_crash_recovery_resumes_from_verified_not_attempted(
    tmp_path: Path,
) -> None:
    mgr = TaskStateManager(db_path=tmp_path / "shadow.db", tmp_root=tmp_path / ".tmp")
    steps = [
        {"step_id": "s1", "title": "Step 1"},
        {"step_id": "s2", "title": "Step 2"},
        {"step_id": "s3", "title": "Step 3"},
    ]
    tid = mgr.create_task("Human Loop Crash Test", pending_steps=steps)
    mgr.transition_state(tid, "RUNNING")

    initial_statuses = mgr.get_step_statuses(tid)
    assert initial_statuses["s1"]["status"] == "PENDING"
    assert initial_statuses["s2"]["status"] == "PENDING"

    mgr.set_step_status(tid, "s1", "ATTEMPTED", idempotency_key="k1")
    mgr.set_step_status(tid, "s1", "VERIFIED", idempotency_key="k1", result={"ok": True})
    mgr.set_step_status(tid, "s2", "ATTEMPTED", idempotency_key="k2")
    # Crash simulated right after s2 ATTEMPTED (before VERIFIED)

    assert mgr.get_last_verified_step(tid) == "s1"
    assert mgr.has_completed_idempotency_key(tid, "k1") is True
    assert mgr.has_completed_idempotency_key(tid, "k2") is False

    recoverable = mgr.get_recoverable_tasks()
    assert len(recoverable) == 1
    assert recoverable[0]["last_verified_step"] == "s1"
    assert [s["step_id"] for s in recoverable[0]["resume_steps"]] == ["s2", "s3"]


def test_completed_action_verification_retry_and_explicit_ok_signal(tmp_path: Path) -> None:
    brain = _make_brain(tmp_path)
    exec_calls = 0
    verify_calls = 0

    # Verification fails on 1st observation, passes on 2nd -> side-effecting step_executor MUST run only once
    def run_once(_step: dict[str, Any]) -> dict[str, Any]:
        nonlocal exec_calls
        exec_calls += 1
        return {"ok": True, "receipt": "submitted"}

    def verify_second(_step: dict[str, Any], _out: Any) -> bool:
        nonlocal verify_calls
        verify_calls += 1
        return verify_calls >= 2

    ok_res = asyncio.run(
        brain.execute_human_loop(
            plan_steps=[{"step_id": "submit", "title": "Submit form once"}],
            step_executor=run_once,
            verify_fn=verify_second,
        )
    )
    assert ok_res.ok is True
    assert exec_calls == 1
    assert verify_calls == 2

    # Dict without ok=True (e.g., {"error": "Save button not found"}) must NOT default to VERIFIED
    ambig_res = asyncio.run(
        brain.execute_human_loop(
            plan_steps=[{"step_id": "bad", "title": "Ambiguous dict output"}],
            step_executor=lambda _s: {"error": "Save button not found"},
            max_silent_retries=0,
        )
    )
    assert ambig_res.ok is False
    assert ambig_res.steps[0]["status"] == "FAILED"
