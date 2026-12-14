"""Phase 4 Task Orchestration unit tests."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from backend.automation.mock_controller import MockPCController
from backend.automation.screen_vision import ScreenVisionEngine
from backend.memory.database import db_session, init_db
from backend.memory.memory_manager import MemoryManager
from backend.orchestrator.task_manager import TaskManager
from backend.orchestrator.task_state_manager import TaskStateManager
from backend.orchestrator.tool_registry import ToolRegistry


def _make_registry(tmp_path: Path) -> tuple[ToolRegistry, Path, list[tuple[str, str, dict[str, Any]]]]:
    ws = tmp_path / "workspace"
    ws.mkdir(parents=True, exist_ok=True)
    audits: list[tuple[str, str, dict[str, Any]]] = []
    ctrl = MockPCController(approved_roots=[ws], autosave_dir=tmp_path / "autosave")
    sv = ScreenVisionEngine(db_path=tmp_path / "sv.db", screenshots_dir=ws / "screenshots")
    reg = ToolRegistry(
        pc_controller=ctrl,
        screen_vision=sv,
        audit_hook=lambda act, mod, pay: audits.append((act, mod, pay)),
    )
    return reg, ws, audits


def test_six_gate_validation_pipeline_all_gates(tmp_path: Path) -> None:
    reg, ws, audits = _make_registry(tmp_path)

    # Gate 1 failure: malformed JSON
    r1 = asyncio.run(
        reg.execute_validated_pipeline(tool_name="open_app", raw_arguments="{bad json", mode="OFFLINE")
    )
    assert r1["ok"] is False and "gate1" in r1["error"]

    # Gate 2 failure: unknown key
    r2 = asyncio.run(
        reg.execute_validated_pipeline(
            tool_name="open_app", raw_arguments={"app_name": "notepad", "bad": 1}, mode="OFFLINE"
        )
    )
    assert r2["ok"] is False and "gate2" in r2["error"]

    # Gate 3 failure: cloud tool disabled in OFFLINE mode
    r3 = asyncio.run(
        reg.execute_validated_pipeline(
            tool_name="analyze_screen_cloud",
            raw_arguments={"question": "What is on screen?"},
            mode="OFFLINE",
        )
    )
    assert r3["ok"] is False and "gate3" in r3["error"]

    # Gate 4 failure: HARD_DENY on .env
    r4_deny = asyncio.run(
        reg.execute_validated_pipeline(
            tool_name="file_op",
            raw_arguments={"operation": "read", "path": str(ws / ".env")},
            mode="OFFLINE",
        )
    )
    assert r4_deny["ok"] is False and "gate4" in r4_deny["error"] and "HARD_DENY" in r4_deny["error"]

    # Gate 4 failure: Level 2 file write without confirmation
    target = ws / "notes.txt"
    r4_unconf = asyncio.run(
        reg.execute_validated_pipeline(
            tool_name="file_op",
            raw_arguments={"operation": "create", "path": str(target), "content": "private secret body"},
            mode="OFFLINE",
            confirmed=False,
        )
    )
    assert r4_unconf["ok"] is False and "confirmation" in r4_unconf["error"].lower()
    assert not target.exists()

    # Gates 1-6 pass with confirmation; Gate 5 logs BEFORE & AFTER with sanitized content
    r_ok = asyncio.run(
        reg.execute_validated_pipeline(
            tool_name="file_op",
            raw_arguments={"operation": "create", "path": str(target), "content": "private secret body"},
            mode="OFFLINE",
            confirmed=True,
        )
    )
    assert r_ok["ok"] is True and target.exists()
    req_logs = [a for a in audits if a[0] == "TOOL_CALL_REQUESTED"]
    res_logs = [a for a in audits if a[0] == "TOOL_CALL_RESULT"]
    assert len(req_logs) == 1 and len(res_logs) == 1
    assert "private secret body" not in str(req_logs[0][2])
    assert req_logs[0][2]["args"]["content"]["redacted"] is True

    # Gate 6 failure: runtime exception becomes structured error envelope (never crashes)
    def _boom(_args: dict[str, Any]) -> Any:
        raise RuntimeError("boom inside tool")

    reg.register("open_app", _boom)
    r6 = asyncio.run(
        reg.execute_validated_pipeline(
            tool_name="open_app", raw_arguments={"app_name": "notepad"}, mode="OFFLINE"
        )
    )
    assert r6["ok"] is False and "boom inside tool" in r6["error"]


def test_task_crash_recovery_idempotency_cancel_and_diffs(tmp_path: Path) -> None:
    reg, ws, _ = _make_registry(tmp_path)
    state_mgr = TaskStateManager(db_path=tmp_path / "tasks.db", tmp_root=ws / ".tmp")
    tm = TaskManager(state_manager=state_mgr, tool_registry=reg, ram_bytes_fn=lambda: 2 * 1024 ** 3)

    exec_counts = {"s1": 0, "s2": 0}
    orig_open = reg._tools["open_app"].handler

    def _counting_open(args: dict[str, Any]) -> Any:
        exec_counts[args["app_name"]] = exec_counts.get(args["app_name"], 0) + 1
        return orig_open({"app_name": "notepad"})

    reg.register("open_app", _counting_open)

    tid = state_mgr.create_task(
        title="Open apps",
        pending_steps=[
            {"step_id": "s1", "tool_name": "open_app", "arguments": {"app_name": "s1"}, "idempotency_key": "idem-1"},
            {"step_id": "s2", "tool_name": "open_app", "arguments": {"app_name": "s2"}, "idempotency_key": "idem-2"},
        ],
    )
    # Simulate step 1 completed before crash
    state_mgr.transition_state(tid, "RUNNING")
    state_mgr.record_step_checkpoint(tid, "s1", "idem-1", {"tool": "open_app", "ok": True})
    exec_counts["s1"] = 1

    recoverable = state_mgr.get_recoverable_tasks()
    assert len(recoverable) == 1 and recoverable[0]["task_id"] == tid

    # Resume with same steps -> s1 must NOT replay, only s2 runs!
    report = asyncio.run(
        tm.execute_task(
            title="Open apps",
            steps=[
                {"step_id": "s1", "tool_name": "open_app", "arguments": {"app_name": "s1"}, "idempotency_key": "idem-1"},
                {"step_id": "s2", "tool_name": "open_app", "arguments": {"app_name": "s2"}, "idempotency_key": "idem-2"},
            ],
            task_id=tid,
        )
    )
    assert report.ok is True and report.state == "COMPLETED"
    assert exec_counts["s1"] == 1  # Not replayed
    assert exec_counts["s2"] == 1  # Executed once

    # File diff checkpoint + cancel cleanup
    tid2 = state_mgr.create_task("Temp work")
    tmp_task_dir = state_mgr.get_task_tmp_dir(tid2)
    tmp_task_dir.mkdir(parents=True, exist_ok=True)
    (tmp_task_dir / "partial.py").write_text("x = 1", encoding="utf-8")
    diff_info = state_mgr.record_file_diff(tid2, "workspace/a.py", "a = 1\n", "a = 2\n")
    assert diff_info["before_sha256"] != diff_info["after_sha256"]
    assert "-a = 1" in diff_info["diff_blob"] and "+a = 2" in diff_info["diff_blob"]

    cancel_res = state_mgr.cancel_task(tid2)
    assert cancel_res["state"] == "CANCELLED"
    assert cancel_res["cleaned_tmp_files"] == 1
    assert not tmp_task_dir.exists()


def test_swarm_ram_guard_dag_and_planner_degradation(tmp_path: Path) -> None:
    reg, ws, _ = _make_registry(tmp_path)
    audits: list[tuple[str, str, dict[str, Any]]] = []
    state_mgr = TaskStateManager(db_path=tmp_path / "swarm.db", tmp_root=ws / ".tmp")

    # RAM < 3 GB -> must refuse Swarm
    tm_low_ram = TaskManager(
        state_manager=state_mgr,
        tool_registry=reg,
        audit_hook=lambda a, t, p: audits.append((a, t, p)),
        ram_bytes_fn=lambda: int(2.5 * 1024 ** 3),
    )
    use_swarm, reason = tm_low_ram.should_use_swarm("Build full module", estimated_files=8)
    assert use_swarm is False and "3.0 GB" in reason

    # RAM >= 3 GB -> Swarm runs Planner DAG in topological order
    tm_high_ram = TaskManager(
        state_manager=state_mgr,
        tool_registry=reg,
        audit_hook=lambda a, t, p: audits.append((a, t, p)),
        ram_bytes_fn=lambda: 4 * 1024 ** 3,
    )

    async def _planner(_title: str, _steps: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "nodes": [
                {
                    "id": "build_node",
                    "role": "code_builder",
                    "tool_name": "file_op",
                    "arguments": {"operation": "create", "path": str(ws / "dag.txt"), "content": "hi"},
                    "depends_on": ["check_node"],
                },
                {
                    "id": "check_node",
                    "role": "auditor",
                    "tool_name": "get_pc_stats",
                    "arguments": {},
                    "depends_on": [],
                },
            ]
        }

    report = asyncio.run(
        tm_high_ram.execute_task(
            title="Create multi-file project",
            steps=[],
            estimated_files=7,
            confirmed=True,
            planner_fn=_planner,
        )
    )
    assert report.ok is True and report.mode == "SWARM"
    assert [r["step_id"] for r in report.results] == ["check_node", "build_node"]
    saved_task = state_mgr.get_task(report.task_id)
    assert saved_task is not None and saved_task["swarm_graph"] is not None

    # Planner drop -> SWARM_DEGRADED fallback to Chain Mode
    async def _failing_planner(_t: str, _s: list[dict[str, Any]]) -> dict[str, Any]:
        raise RuntimeError("Gemini timeout")

    report_deg = asyncio.run(
        tm_high_ram.execute_task(
            title="Create project",
            steps=[{"step_id": "s1", "tool_name": "get_pc_stats", "arguments": {}}],
            estimated_files=6,
            planner_fn=_failing_planner,
        )
    )
    assert report_deg.ok is True and report_deg.mode == "CHAIN"
    assert any(a[0] == "SWARM_DEGRADED" for a in audits)

    # User command disables swarm
    use_after_stop, _ = tm_high_ram.should_use_swarm("Shadow, group mode band karo", estimated_files=10)
    assert use_after_stop is False and tm_high_ram.swarm_disabled_by_user is True


def test_file_conflict_halt_replaces_last_writer_wins(tmp_path: Path) -> None:
    reg, ws, _ = _make_registry(tmp_path)
    audits: list[tuple[str, str, dict[str, Any]]] = []
    state_mgr = TaskStateManager(db_path=tmp_path / "conflict.db", tmp_root=ws / ".tmp")
    tm = TaskManager(
        state_manager=state_mgr,
        tool_registry=reg,
        audit_hook=lambda a, t, p: audits.append((a, t, p)),
        ram_bytes_fn=lambda: 4 * 1024 ** 3,
    )

    shared_file = ws / "shared.py"
    shared_file.write_text("original = True\n", encoding="utf-8")

    # Concurrent task A claims shared_file, then task B claims same file -> immediate HALT
    tid_a = state_mgr.create_task("Task A")
    tid_b = state_mgr.create_task("Task B")
    tm.claim_file_for_modification(tid_a, str(shared_file), "Task A preview")

    from backend.orchestrator.task_manager import FileConflictError

    with pytest.raises(FileConflictError) as exc_info:
        tm.claim_file_for_modification(tid_b, str(shared_file), "Task B preview")

    conflict = exc_info.value.conflict
    assert "shared.py" in conflict.modal_prompt
    assert "Cancel both" in conflict.modal_prompt
    assert any(a[0] == "FILE_CONFLICT_HALT" for a in audits)
    assert state_mgr.get_task(tid_a)["state"] == "PAUSED"
    assert state_mgr.get_task(tid_b)["state"] == "PAUSED"
    # File was NOT overwritten by last-writer-wins!
    assert shared_file.read_text(encoding="utf-8") == "original = True\n"

    # Explicit user resolution cancels task B and resumes task A
    res = tm.resolve_file_conflict(conflict.conflict_id, "task_a")
    assert res["resolution"] == "task_a"
    assert state_mgr.get_task(tid_b)["state"] == "CANCELLED"
    assert state_mgr.get_task(tid_a)["state"] == "RUNNING"

    # Also test intra-swarm two roles touching same file halts cleanly
    tm.release_file_claim(tid_a, str(shared_file))

    async def _conflicting_dag(_t: str, _s: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "nodes": [
                {
                    "id": "r1",
                    "role": "code_builder",
                    "tool_name": "file_op",
                    "arguments": {"operation": "write", "path": str(shared_file), "content": "v1"},
                    "depends_on": [],
                },
                {
                    "id": "r2",
                    "role": "auditor",
                    "tool_name": "file_op",
                    "arguments": {"operation": "write", "path": str(shared_file), "content": "v2"},
                    "depends_on": ["r1"],
                },
            ]
        }

    swarm_conflict_report = asyncio.run(
        tm.execute_task(
            title="Build conflicting swarm",
            steps=[],
            estimated_files=8,
            confirmed=True,
            planner_fn=_conflicting_dag,
        )
    )
    assert swarm_conflict_report.ok is False
    assert swarm_conflict_report.state == "PAUSED"
    assert swarm_conflict_report.conflict is not None


def test_memory_manager_summarize_secret_reject_and_purge(tmp_path: Path) -> None:
    dbp = tmp_path / "mem.db"
    init_db(dbp)
    mm = MemoryManager(db_path=dbp)

    # Reject secret storage in memory
    with pytest.raises(ValueError):
        mm.add_turn("s1", "user", "my key is AIza" + ("X" * 35))
    with pytest.raises(ValueError):
        mm.set_pref("gemini_api_key", "secret123")

    # Seed a ledger block to verify ledger is EXEMPT from memory purge
    with db_session(dbp) as conn:
        conn.execute(
            """
            INSERT INTO ledger_blocks (
                block_index, timestamp_utc, action_type, target_module,
                payload_hash, previous_hash, block_signature
            ) VALUES (0, '2026-12-13T00:00:00Z', 'GENESIS', 'setup.py', 'aa', '00', 'sig')
            """
        )

    for i in range(20):
        mm.add_turn("s1", "user" if i % 2 == 0 else "assistant", f"Turn message {i}")
    summ = mm.maybe_summarize("s1")
    assert summ is not None and summ["kept_raw_count"] == 10
    assert len(mm.get_turns("s1")) == 10
    assert len(mm.get_summaries("s1")) == 1

    mm.set_pref("language", "hinglish")
    mm.set_project_context("active_project", "SHADOW")

    purged = mm.purge_all_memory()
    assert purged["conversations"] == 10
    assert purged["summaries"] == 1
    assert purged["user_prefs"] == 1
    assert purged["project_context"] == 1

    # Audit ledger remains untouched
    with db_session(dbp) as conn:
        cnt = conn.execute("SELECT COUNT(*) FROM ledger_blocks").fetchone()[0]
        assert cnt == 1
