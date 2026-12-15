"""Section 21 Multi-Brain Planning & 10-Check Self-Verification unit tests."""

from __future__ import annotations

import asyncio
import json
import sys
import types
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from backend.ai.budget import BudgetManager
from backend.ai.plan_reviewer import (
    PlanReviewer,
    check_deterministic_sanity,
    check_feasibility_vs_reality,
    check_final_composite_score,
    check_human_like_step_order,
    check_offline_guarantee,
    check_recovery_readiness,
    check_storage_impact,
)
from backend.ai.prompts import PLAN_REVIEW_PROMPTS
from backend.automation.mock_controller import MockPCController
from backend.automation.screen_vision import ScreenVisionEngine
from backend.memory.database import init_db
from backend.orchestrator.task_manager import TaskManager
from backend.orchestrator.task_state_manager import TaskStateManager
from backend.orchestrator.tool_registry import ToolRegistry
from backend.security.key_manager import KeyManager
from backend.security.security_ledger import SecurityLedger
from config.config_manager import SHADOW_ROOT, ConfigManager
from server import create_app


class _InMemoryCredStore:
    def __init__(self) -> None:
        self._data: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, username: str) -> str | None:
        return self._data.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self._data[(service, username)] = password


def _make_config(tmp_path: Path, mode: str = "ONLINE") -> ConfigManager:
    cfg = json.loads((SHADOW_ROOT / "config" / "config.json").read_text(encoding="utf-8"))
    cfg["mode"] = mode
    p = tmp_path / "config.json"
    p.write_text(json.dumps(cfg), encoding="utf-8")
    return ConfigManager(p)


def _good_plan(tmp_path: Path) -> dict[str, Any]:
    return {
        "goal": "Open Notepad safely and capture stats",
        "packages": ["httpx"],
        "estimated_peak_ram_gb": 0.4,
        "estimated_disk_mb": 12.0,
        "assets_bundled_locally": True,
        "resumable_checkpoint": True,
        "steps": [
            {
                "step_id": "s1",
                "title": "Launch Notepad with wait and verify",
                "tool_name": "open_app",
                "arguments": {"app_name": "notepad"},
                "category": "automation",
                "phases": ["LAUNCH", "WAIT", "INTERACT", "VERIFY"],
                "wait_ready": True,
                "verify_signal": "Notepad window visible",
                "permission_level": "LEVEL_1",
                "max_retries": 2,
            },
            {
                "step_id": "s2",
                "title": "Collect PC stats",
                "tool_name": "get_pc_stats",
                "arguments": {},
                "verify_signal": "RAM & CPU stats returned",
                "permission_level": "LEVEL_1",
                "max_retries": 2,
            },
            {
                "step_id": "s3",
                "title": "Write report file safely",
                "tool_name": "file_op",
                "arguments": {"operation": "create", "path": str(tmp_path / "out.txt"), "content": "ok"},
                "file_path": str(tmp_path / "out.txt"),
                "modifies_files": True,
                "staged_replace": True,
                "rollback_path": str(tmp_path / "out.txt.bak"),
                "verify_signal": "File exists",
                "permission_level": "LEVEL_1",
                "max_retries": 1,
            },
        ],
    }


def _good_ctx() -> dict[str, Any]:
    return {
        "mode": "ONLINE",
        "available_ram_gb": 6.0,
        "available_providers": ["gemini", "nvidia", "groq"],
        "resumable_checkpoint": True,
    }


def test_prompts_templates_and_all_10_checks_good_and_bad_fixtures(tmp_path: Path) -> None:
    assert {"self_review", "cross_provider", "red_team"} <= set(PLAN_REVIEW_PROMPTS.keys())
    good_plan = _good_plan(tmp_path)
    ctx = _good_ctx()

    # Check 1 (LLM Self Review): PASS vs FAIL
    calls: list[str] = []

    async def llm_all_pass(provider: str, _prompt: str, _temp: float) -> dict[str, Any]:
        calls.append(provider)
        return {"status": "PASS", "confidence": 0.92, "reason": "Logical & sound", "total_tokens": 200}

    reviewer_ok = PlanReviewer(
        config_manager=_make_config(tmp_path, "ONLINE"),
        budget_manager=BudgetManager(db_path=tmp_path / "b1.db"),
        db_path=tmp_path / "b1.db",
        llm_call_fn=llm_all_pass,
    )
    res_ok = asyncio.run(reviewer_ok.run_checks(good_plan, ctx, task_id="t-good"))
    assert res_ok["verdict"] == "ACCEPT"
    assert len(res_ok["checks"]) == 10
    assert calls == ["gemini", "nvidia", "groq"]  # Provider rotation across Checks 1, 3, 4

    # Check 1 bad fixture
    async def llm_c1_fail(provider: str, prompt: str, _temp: float) -> dict[str, Any]:
        if "CHECK 1" in prompt:
            return {"status": "FAIL", "confidence": 0.2, "reason": "Circular dependency", "total_tokens": 100}
        return {"status": "PASS", "confidence": 0.9, "reason": "ok", "total_tokens": 100}

    r_c1 = PlanReviewer(
        config_manager=_make_config(tmp_path, "ONLINE"),
        budget_manager=BudgetManager(db_path=tmp_path / "b_c1.db"),
        db_path=tmp_path / "b_c1.db",
        llm_call_fn=llm_c1_fail,
    )
    out_c1 = asyncio.run(r_c1.run_checks(good_plan, ctx))
    assert out_c1["checks"][0]["status"] == "FAIL"
    assert out_c1["verdict"] == "REJECT"

    # Check 2 (Deterministic Sanity): PASS vs FAIL
    assert check_deterministic_sanity(good_plan, ctx)["status"] == "PASS"
    bad_c2 = _good_plan(tmp_path)
    bad_c2["steps"][0]["tool_name"] = "nonexistent_tool"
    assert check_deterministic_sanity(bad_c2, ctx)["status"] == "FAIL"

    # Check 3 (Cross-Provider Review): PASS vs FAIL
    async def llm_c3_fail(_p: str, prompt: str, _t: float) -> dict[str, Any]:
        if "CHECK 3" in prompt:
            return {"status": "FAIL", "confidence": 0.25, "reason": "Goal unreachable", "total_tokens": 100}
        return {"status": "PASS", "confidence": 0.9, "reason": "ok", "total_tokens": 100}

    out_c3 = asyncio.run(
        PlanReviewer(
            config_manager=_make_config(tmp_path, "ONLINE"),
            budget_manager=BudgetManager(db_path=tmp_path / "b_c3.db"),
            db_path=tmp_path / "b_c3.db",
            llm_call_fn=llm_c3_fail,
        ).run_checks(good_plan, ctx)
    )
    assert out_c3["checks"][2]["status"] == "FAIL"

    # Check 4 (Adversarial Red Team): PASS vs FAIL
    async def llm_c4_fail(_p: str, prompt: str, _t: float) -> dict[str, Any]:
        if "CHECK 4" in prompt:
            return {"status": "FAIL", "confidence": 0.3, "reason": "Critical prod flaw", "total_tokens": 100}
        return {"status": "PASS", "confidence": 0.9, "reason": "ok", "total_tokens": 100}

    out_c4 = asyncio.run(
        PlanReviewer(
            config_manager=_make_config(tmp_path, "ONLINE"),
            budget_manager=BudgetManager(db_path=tmp_path / "b_c4.db"),
            db_path=tmp_path / "b_c4.db",
            llm_call_fn=llm_c4_fail,
        ).run_checks(good_plan, ctx)
    )
    assert out_c4["checks"][3]["status"] == "FAIL"

    # Check 5 (Feasibility vs Reality): PASS vs FAIL
    assert check_feasibility_vs_reality(good_plan, ctx)["status"] == "PASS"
    bad_c5 = _good_plan(tmp_path)
    bad_c5["steps"][0]["tool_name"] = "registry_edit"
    assert check_feasibility_vs_reality(bad_c5, ctx)["status"] == "FAIL"

    # Check 6 (Offline Guarantee): PASS vs FAIL
    assert check_offline_guarantee(good_plan, ctx)["status"] == "PASS"
    bad_c6 = _good_plan(tmp_path)
    bad_c6["cdn_assets"] = ["https://cdn.example.com/lib.js"]
    assert check_offline_guarantee(bad_c6, ctx)["status"] == "FAIL"

    # Check 7 (Recovery Readiness): PASS vs FAIL (including file_op operation=delete)
    assert check_recovery_readiness(good_plan, ctx)["status"] == "PASS"
    bad_c7 = _good_plan(tmp_path)
    bad_c7["steps"].append(
        {"step_id": "s4", "title": "Delete old files", "action": "delete", "verify_signal": "gone"}
    )
    assert check_recovery_readiness(bad_c7, ctx)["status"] == "FAIL"
    bad_c7_arg = _good_plan(tmp_path)
    bad_c7_arg["steps"].append(
        {
            "step_id": "s4",
            "title": "Cleanup step",
            "tool_name": "file_op",
            "arguments": {"operation": "delete", "path": "workspace/tmp.txt"},
            "verify_signal": "done",
        }
    )
    assert check_recovery_readiness(bad_c7_arg, ctx)["status"] == "FAIL"

    # Check 8 (Storage Impact): PASS vs FAIL
    assert check_storage_impact(good_plan, ctx)["status"] == "PASS"
    bad_c8 = _good_plan(tmp_path)
    bad_c8["steps"][0]["max_retries"] = 6
    assert check_storage_impact(bad_c8, ctx)["status"] == "FAIL"

    # Check 9 (Human-Like Step Order): PASS vs FAIL (including phase ordering)
    assert check_human_like_step_order(good_plan, ctx)["status"] == "PASS"
    bad_c9 = _good_plan(tmp_path)
    bad_c9["steps"][0]["wait_ready"] = False
    bad_c9["steps"][0]["phases"] = ["LAUNCH", "INTERACT"]
    assert check_human_like_step_order(bad_c9, ctx)["status"] == "FAIL"
    bad_c9_order = _good_plan(tmp_path)
    bad_c9_order["steps"][0]["phases"] = ["INTERACT", "VERIFY", "WAIT", "LAUNCH"]
    assert check_human_like_step_order(bad_c9_order, ctx)["status"] == "FAIL"

    # Check 10 (Final Composite Score): PASS vs FAIL
    assert check_final_composite_score([{"status": "PASS", "confidence": 0.9}] * 9)["status"] == "PASS"
    assert (
        check_final_composite_score(
            [{"status": "WARN", "confidence": 0.8}] * 3 + [{"status": "PASS", "confidence": 0.9}] * 6
        )["status"]
        == "FAIL"
    )


def test_offline_mode_skip_and_budget_near_cap_fallback(tmp_path: Path) -> None:
    good_plan = _good_plan(tmp_path)

    # OFFLINE mode skips Checks 3 & 4 and labels "OFFLINE REVIEW"
    offline_reviewer = PlanReviewer(
        config_manager=_make_config(tmp_path, "OFFLINE"),
        budget_manager=BudgetManager(db_path=tmp_path / "off.db"),
        db_path=tmp_path / "off.db",
    )
    off_res = asyncio.run(offline_reviewer.run_checks(good_plan, {"mode": "OFFLINE", "available_ram_gb": 6.0}))
    assert "OFFLINE REVIEW" in off_res["hud_label"]
    assert off_res["checks"][2]["status"] == "SKIP"  # Check 3
    assert off_res["checks"][3]["status"] == "SKIP"  # Check 4
    assert off_res["verdict"] == "ACCEPT"

    # Budget near-cap triggers deterministic-only + HUD warning
    bm = BudgetManager(
        db_path=tmp_path / "cap.db",
        caps={"gemini": 1000, "nvidia": 1000, "groq": 1000},
    )
    bm.record_usage("gemini", total_tokens=950)
    bm.record_usage("nvidia", total_tokens=950)
    bm.record_usage("groq", total_tokens=950)

    llm_called = False

    async def fail_if_called(*_a: Any) -> dict[str, Any]:
        nonlocal llm_called
        llm_called = True
        return {"status": "PASS", "confidence": 1.0, "reason": "should not run"}

    cap_reviewer = PlanReviewer(
        config_manager=_make_config(tmp_path, "ONLINE"),
        budget_manager=bm,
        db_path=tmp_path / "cap.db",
        llm_call_fn=fail_if_called,
    )
    cap_res = asyncio.run(cap_reviewer.run_checks(good_plan, _good_ctx()))
    assert llm_called is False
    assert cap_res["review_mode"] == "BUDGET FALLBACK"
    assert cap_res["hud_warning"] is not None and "near-hit" in cap_res["hud_warning"]


def test_check8_storage_manager_graceful_fallback_and_module_hook(tmp_path: Path, monkeypatch: Any) -> None:
    good_plan = _good_plan(tmp_path)
    good_plan["estimated_disk_mb"] = 600.0
    # Without storage_manager module, falls back to 500 MB default -> WARN
    res_default = check_storage_impact(good_plan, {})
    assert res_default["status"] == "WARN" and "500 MB" in res_default["reason"]

    # With storage_manager returning larger cap (1000 MB), same plan -> PASS
    fake_mod = types.ModuleType("backend.memory.storage_manager")
    fake_mod.get_storage_caps = lambda: {"max_task_disk_mb": 1000.0}  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "backend.memory.storage_manager", fake_mod)
    res_hooked = check_storage_impact(good_plan, {})
    assert res_hooked["status"] == "PASS" and "storage_manager" in res_hooked["reason"]


def test_three_iteration_stop_task_manager_gate_and_api_route(tmp_path: Path) -> None:
    db_path = tmp_path / "shadow.db"
    init_db(db_path)
    cfg = _make_config(tmp_path, "OFFLINE")
    audits: list[tuple[str, str, dict[str, Any]]] = []
    reviewer = PlanReviewer(
        config_manager=cfg,
        budget_manager=BudgetManager(db_path=db_path),
        db_path=db_path,
        audit_hook=lambda a, t, p: audits.append((a, t, p)),
    )

    bad_plan = _good_plan(tmp_path)
    bad_plan["steps"][0]["tool_name"] = "invalid_tool"

    # Rejects 3 times -> stops honestly without exceeding 3 iterations
    def keep_bad_rewriter(cur: dict[str, Any], _rev: dict[str, Any]) -> dict[str, Any]:
        return cur

    iter_res = asyncio.run(
        reviewer.review_and_iterate(
            bad_plan,
            {"mode": "OFFLINE", "available_ram_gb": 6.0},
            rewriter_fn=keep_bad_rewriter,
            task_id="task-3x",
            max_iterations=5,  # Clamped to max 3
        )
    )
    assert iter_res["accepted"] is False
    assert iter_res["iteration"] == 3
    assert iter_res["stopped_honestly"] is True
    assert "3 baar reject" in iter_res["message"]
    assert sum(1 for a in audits if a[0] == "PLAN_REVIEW") == 3

    # TaskManager integration: blocks execution if rejected, executes after rewrite fix
    ws = tmp_path / "ws"
    ws.mkdir(parents=True, exist_ok=True)
    ctrl = MockPCController(approved_roots=[ws], autosave_dir=tmp_path / "auto")
    sv = ScreenVisionEngine(db_path=tmp_path / "sv.db", screenshots_dir=ws / "shots")
    reg = ToolRegistry(pc_controller=ctrl, screen_vision=sv)
    state_mgr = TaskStateManager(db_path=db_path, tmp_root=ws / ".tmp")
    tm = TaskManager(
        state_manager=state_mgr,
        tool_registry=reg,
        ram_bytes_fn=lambda: 2 * 1024 ** 3,
        plan_reviewer=reviewer,
    )

    rep_blocked = asyncio.run(
        tm.execute_task(
            title="Plan banao blocked test",
            steps=bad_plan["steps"],
            mode_execution="OFFLINE",
            review_context={"available_ram_gb": 6.0},
            task_id="task-tm-blocked",
        )
    )
    assert rep_blocked.ok is False and rep_blocked.state == "FAILED"
    assert rep_blocked.results == []

    # Now rewrite + confirm Level 2 file_op -> Plan v2 diff generated and task completes
    ws_steps = json.loads(json.dumps(bad_plan["steps"]))
    ws_steps[2]["arguments"]["path"] = str(ws / "out.txt")
    ws_steps[2]["file_path"] = str(ws / "out.txt")

    def fix_rewriter(cur: dict[str, Any], _rev: dict[str, Any]) -> dict[str, Any]:
        fixed = dict(cur)
        fixed["steps"] = [dict(s) for s in cur["steps"]]
        fixed["steps"][0]["tool_name"] = "open_app"
        return fixed

    rep = asyncio.run(
        tm.execute_task(
            title="Plan banao notepad and stats",
            steps=ws_steps,
            mode_execution="OFFLINE",
            confirmed=True,
            plan_rewriter_fn=fix_rewriter,
            review_context={"available_ram_gb": 6.0},
            task_id="task-tm-diff",
        )
    )
    assert rep.ok is True
    assert rep.state == "COMPLETED"
    assert "Plan v2 diff" in "\n".join(rep.notices)

    # Verify GET /api/plan_reviews/{task_id} with isolated KeyManager & SecurityLedger (zero real .env mutation)
    fake_root = tmp_path / "iso_root"
    (fake_root / "database").mkdir(parents=True, exist_ok=True)
    iso_env = fake_root / ".env"
    iso_env.write_text("", encoding="utf-8")
    iso_ledger = SecurityLedger(
        db_path=db_path,
        meta_path=fake_root / "database" / "meta.json",
        shadow_root=fake_root,
        hmac_key_provider=lambda: b"\x22" * 32,
    )
    iso_km = KeyManager(ledger=iso_ledger, env_path=iso_env, store=_InMemoryCredStore())

    # Reusing task_id allocates next distinct version (v4) without merging into v1..v3
    v4 = asyncio.run(
        reviewer.run_checks(_good_plan(tmp_path), {"mode": "OFFLINE", "available_ram_gb": 6.0}, task_id="task-3x")
    )
    assert v4["version"] == 4

    app = create_app(
        config_manager=cfg,
        db_path=db_path,
        security_ledger=iso_ledger,
        key_manager=iso_km,
        auth_secret="plan-review-test-secret",
        manage_pid=False,
    )
    with TestClient(
        app,
        base_url="http://127.0.0.1:8765",
        client=("127.0.0.1", 50112),
    ) as client:
        r_unauth = client.get("/api/plan_reviews/task-3x", headers={"Host": "127.0.0.1:8765"})
        assert r_unauth.status_code == 401
        root = client.get("/", headers={"Host": "127.0.0.1:8765"})
        assert root.status_code == 200
        r_ok = client.get("/api/plan_reviews/task-3x", headers={"Host": "127.0.0.1:8765"})
        assert r_ok.status_code == 200
        body = r_ok.json()
        assert body["task_id"] == "task-3x"
        assert body["latest_version"] == 4
        assert len(body["reviews"]) == 40  # 10 checks * 4 distinct versions


def test_coderabbit_regressions_verdict_budget_cancel_and_fail_closed(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path, "ONLINE")
    good_plan = _good_plan(tmp_path)

    # 1. Malformed / empty LLM verdict must FAIL, never default to PASS
    bad_llm_rev = PlanReviewer(
        config_manager=cfg,
        budget_manager=BudgetManager(db_path=tmp_path / "malf.db"),
        db_path=tmp_path / "malf.db",
        llm_call_fn=lambda *_a: {"reason": "no status field"},
    )
    res_malf = asyncio.run(bad_llm_rev.run_checks(good_plan, _good_ctx()))
    assert res_malf["checks"][0]["status"] == "FAIL"
    assert res_malf["verdict"] == "REJECT"

    # 2. Unconfigured llm_call_fn=None uses DETERMINISTIC FALLBACK (Checks 3,4 SKIP), never synthetic MULTI-BRAIN
    no_llm_rev = PlanReviewer(
        config_manager=cfg,
        budget_manager=BudgetManager(db_path=tmp_path / "nollm.db"),
        db_path=tmp_path / "nollm.db",
        llm_call_fn=None,
    )
    res_nollm = asyncio.run(no_llm_rev.run_checks(good_plan, _good_ctx()))
    assert res_nollm["review_mode"] == "DETERMINISTIC FALLBACK"
    assert res_nollm["checks"][2]["status"] == "SKIP"
    assert res_nollm["checks"][3]["status"] == "SKIP"

    # 3. Budget per-slot capacity: 2 providers each with 2300 left cannot satisfy 3x1500 slots
    bm_slot = BudgetManager(db_path=tmp_path / "slot.db", caps={"gemini": 10000, "nvidia": 10000})
    bm_slot.record_usage("gemini", total_tokens=7700)
    bm_slot.record_usage("nvidia", total_tokens=7700)
    slot_assess = bm_slot.assess_plan_review_budget(["gemini", "nvidia"], estimated_tokens_per_check=1500)
    assert slot_assess["deterministic_only"] is True

    # 4. Cancelled task during/before review must not execute tools & fail-closed when reviewer is None
    ws = tmp_path / "ws2"
    ws.mkdir(parents=True, exist_ok=True)
    db2 = tmp_path / "cancel.db"
    ctrl = MockPCController(approved_roots=[ws], autosave_dir=tmp_path / "auto2")
    sv = ScreenVisionEngine(db_path=tmp_path / "sv2.db", screenshots_dir=ws / "shots2")
    reg = ToolRegistry(pc_controller=ctrl, screen_vision=sv)
    sm = TaskStateManager(db_path=db2, tmp_root=ws / ".tmp")
    tm_no_rev = TaskManager(state_manager=sm, tool_registry=reg, plan_reviewer=None)
    rep_fc = asyncio.run(
        tm_no_rev.execute_task("Needs review", good_plan["steps"][:1], require_plan_review=True)
    )
    assert rep_fc.ok is False and rep_fc.state == "FAILED"

    tm_cancel = TaskManager(state_manager=sm, tool_registry=reg, plan_reviewer=no_llm_rev)
    c_tid = sm.create_task("Cancel race", pending_steps=good_plan["steps"][:1])
    sm.cancel_task(c_tid)
    rep_c = asyncio.run(
        tm_cancel.execute_task("Cancel race", good_plan["steps"][:1], task_id=c_tid, require_plan_review=True)
    )
    assert rep_c.ok is False and rep_c.state == "CANCELLED" and rep_c.results == []
