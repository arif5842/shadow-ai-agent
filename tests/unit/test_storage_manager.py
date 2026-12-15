"""Section 23 Storage & Retention Management unit tests."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.ai.plan_reviewer import check_storage_impact
from backend.memory.database import db_session, init_db
from backend.memory.storage_manager import StorageManager
from backend.security.security_ledger import PROTECTED_FILES, SecurityLedger
from config.config_manager import SHADOW_ROOT, ConfigManager
from server import create_app


def _make_fixture_env(tmp_path: Path, total_cap_bytes: int | None = None) -> tuple[Path, SecurityLedger, StorageManager]:
    root = tmp_path / "shadow_repo"
    for sub in (
        "database",
        "logs",
        "backups/autosave/2026-01-01",
        "backups/autosave/2026-01-02",
        "backups/autosave/2026-01-03",
        "backups/autosave/2026-01-04",
        "workspace/skills/demo_skill",
        "workspace/screenshots",
        "workspace/.tmp/active_task_1",
        "workspace/.tmp/done_task_2",
        "config",
    ):
        (root / sub).mkdir(parents=True, exist_ok=True)

    # Protected source file fixture (must never be deleted by cleanup or wipe)
    (root / "server.py").write_text("# protected server fixture\n", encoding="utf-8")
    for idx in range(7):
        pre_dir = root / "backups" / f"2026010{idx}" / "pre_promote"
        pre_dir.mkdir(parents=True, exist_ok=True)
        (pre_dir / "file.txt").write_bytes(b"B" * 20)

    db_path = root / "database" / "shadow.db"
    init_db(db_path)

    ledger = SecurityLedger(
        db_path=db_path,
        meta_path=root / "database" / "meta.json",
        shadow_root=root,
        hmac_key_provider=lambda: b"\x33" * 32,
    )
    ledger.ensure_genesis()
    sm = StorageManager(
        shadow_root=root,
        db_path=db_path,
        ledger=ledger,
        ollama_cache_dir=tmp_path / "ollama_cache",
        total_cap_bytes=total_cap_bytes,
    )
    return root, ledger, sm


def test_measure_usage_correct_per_category(tmp_path: Path) -> None:
    root, _ledger, sm = _make_fixture_env(tmp_path)
    (root / "logs" / "shadow.log").write_bytes(b"L" * 100)
    (root / "workspace" / "skills" / "demo_skill" / "main.py").write_bytes(b"S" * 250)
    (root / "workspace" / "screenshots" / "cap1.png").write_bytes(b"P" * 400)
    (root / "workspace" / ".tmp" / "done_task_2" / "tmp.bin").write_bytes(b"T" * 150)

    snap = sm.measure_usage(record_metric=True)
    cats = snap["by_category"]
    assert cats["logs"] == 100
    assert cats["skills"] == 250
    assert cats["screenshots"] == 400
    assert cats["temp"] == 150
    assert cats["backups"] == 140  # 7 pre_promote dirs * 20 bytes
    assert cats["db"] > 0
    assert snap["disk"]["total_bytes"] > 0

    with db_session(sm.db_path) as conn:
        cnt = conn.execute("SELECT COUNT(*) AS cnt FROM storage_metrics").fetchone()["cnt"]
        assert cnt >= 1


def test_cap_80_warns_and_100_blocks_non_essential_writes(tmp_path: Path) -> None:
    root, _ledger, sm_small = _make_fixture_env(tmp_path, total_cap_bytes=10000)
    base_usage = sm_small.measure_usage(record_metric=False)["total_bytes"]
    # Set total cap strictly relative to baseline so we can test 85% and 105% cleanly
    sm_warn = StorageManager(
        shadow_root=root,
        db_path=sm_small.db_path,
        ledger=_ledger,
        ollama_cache_dir=tmp_path / "ollama_cache",
        total_cap_bytes=int(base_usage / 0.85),
    )
    cap_85 = sm_warn.enforce_caps()
    assert cap_85["warn"] is True
    assert cap_85["blocked_non_essential"] is False
    assert "Cleanup chalao" in str(cap_85["warning_message"])

    sm_full = StorageManager(
        shadow_root=root,
        db_path=sm_small.db_path,
        ledger=_ledger,
        ollama_cache_dir=tmp_path / "ollama_cache",
        total_cap_bytes=max(1, base_usage - 10),
    )
    cap_100 = sm_full.enforce_caps()
    assert cap_100["warn"] is True
    assert cap_100["blocked_non_essential"] is True

    allow_ss, _ = sm_full.is_write_allowed("screenshots")
    allow_cache, _ = sm_full.is_write_allowed("cache")
    allow_ledger, _ = sm_full.is_write_allowed("ledger")
    allow_active, _ = sm_full.is_write_allowed("active_task")
    assert allow_ss is False
    assert allow_cache is False
    assert allow_ledger is True
    assert allow_active is True

    # PlanReviewer Check 8 directly wired to storage_manager blocks non_essential_write when >=100%
    c8 = check_storage_impact(
        {"goal": "Capture", "estimated_disk_mb": 1.0, "non_essential_write": True, "steps": []},
        {"storage_manager": sm_full},
    )
    assert c8["status"] == "FAIL"

    with db_session(sm_full.db_path) as conn:
        actions = [r["action_type"] for r in conn.execute("SELECT action_type FROM ledger_blocks").fetchall()]
        assert "STORAGE_FULL_WARN" in actions


def test_retention_prunes_tables_never_prunes_ledger_or_active_tasks(tmp_path: Path) -> None:
    root, ledger, sm = _make_fixture_env(tmp_path)
    old_40 = (datetime.now(timezone.utc) - timedelta(days=40)).isoformat()
    old_100 = (datetime.now(timezone.utc) - timedelta(days=100)).isoformat()
    fresh = datetime.now(timezone.utc).isoformat()
    expired = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()

    with db_session(sm.db_path) as conn:
        conn.execute(
            "INSERT INTO conversations (session_id, role, content, tokens, created_at) VALUES (?, ?, ?, ?, ?)",
            ("s1", "user", "old turn", 5, old_40),
        )
        conn.execute(
            "INSERT INTO conversations (session_id, role, content, tokens, created_at) VALUES (?, ?, ?, ?, ?)",
            ("s1", "user", "fresh turn", 5, fresh),
        )
        conn.execute(
            "INSERT INTO tasks (task_id, title, state, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
            ("active_task_1", "Running task", "RUNNING", old_40, fresh),
        )
        conn.execute(
            "INSERT INTO tasks (task_id, title, state, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
            ("done_task_2", "Completed task", "COMPLETED", old_40, old_40),
        )
        conn.execute(
            "INSERT INTO task_file_diffs (task_id, file_path, diff_blob, created_at) VALUES (?, ?, ?, ?)",
            ("active_task_1", "a.py", "diff-active", old_40),
        )
        conn.execute(
            "INSERT INTO task_file_diffs (task_id, file_path, diff_blob, created_at) VALUES (?, ?, ?, ?)",
            ("done_task_2", "b.py", "diff-old", old_40),
        )
        conn.execute(
            "INSERT INTO plan_reviews (task_id, version, check_num, status, reason, llm_cost, ts) VALUES (?, 1, 1, 'PASS', 'old', 0, ?)",
            ("done_task_2", old_40),
        )
        conn.execute(
            "INSERT INTO skill_usage_log (skill_name, task_id, invoked_at, input_hash, output_hash, exit_status) VALUES (?, ?, ?, 'h1', 'h2', 0)",
            ("demo_skill", "done_task_2", old_100),
        )
        conn.execute(
            "INSERT INTO response_cache (cache_key, provider, response_text, expires_at_utc, created_at_utc) VALUES (?, ?, ?, ?, ?)",
            ("k_exp", "gemini", "stale", expired, old_40),
        )

    ledger_before = 0
    with db_session(sm.db_path) as conn:
        ledger_before = conn.execute("SELECT COUNT(*) AS cnt FROM ledger_blocks").fetchone()["cnt"]

    res = sm.retention_jobs(include_backups=True)
    assert res["ok"] is True

    with db_session(sm.db_path) as conn:
        convs = [r["content"] for r in conn.execute("SELECT content FROM conversations").fetchall()]
        assert convs == ["fresh turn"]
        diffs = [r["task_id"] for r in conn.execute("SELECT task_id FROM task_file_diffs").fetchall()]
        assert diffs == ["active_task_1"]  # Active task diffs NEVER pruned
        assert conn.execute("SELECT COUNT(*) AS c FROM plan_reviews").fetchone()["c"] == 0
        assert conn.execute("SELECT COUNT(*) AS c FROM skill_usage_log").fetchone()["c"] == 0
        assert conn.execute("SELECT COUNT(*) AS c FROM response_cache").fetchone()["c"] == 0
        ledger_after = conn.execute("SELECT COUNT(*) AS cnt FROM ledger_blocks").fetchone()["cnt"]
        assert ledger_after >= ledger_before + 1  # CLEANUP_RUN appended, never pruned

    # .tmp/active_task_1 preserved; .tmp/done_task_2 pruned
    assert (root / "workspace" / ".tmp" / "active_task_1").exists()
    assert not (root / "workspace" / ".tmp" / "done_task_2").exists()
    # Backups capped: 5 pre_promote + 3 autosave
    pre_remaining = [d for d in (root / "backups").iterdir() if d.is_dir() and d.name != "autosave"]
    auto_remaining = list((root / "backups" / "autosave").iterdir())
    assert len(pre_remaining) == 5
    assert len(auto_remaining) == 3
    assert ledger.verify_chain()[0] is True


def test_confirm_wipe_and_never_delete_rules(tmp_path: Path) -> None:
    root, ledger, sm = _make_fixture_env(tmp_path)
    (root / "workspace" / "screenshots" / "shot.png").write_bytes(b"PNGDATA")
    (root / "workspace" / "skills" / "demo_skill" / "main.py").write_text("print('ok')\n", encoding="utf-8")
    with db_session(sm.db_path) as conn:
        conn.execute(
            "INSERT INTO tasks (task_id, title, state, created_at, updated_at) VALUES ('active_task_1', 'Live', 'RUNNING', '2026-01-01', '2026-01-01')"
        )
        conn.execute(
            "INSERT INTO conversations (session_id, role, content, tokens, created_at) VALUES ('s1', 'user', 'hi', 1, '2026-12-01')"
        )

    with pytest.raises(PermissionError):
        sm.wipe_non_protected("wrong confirm")

    wipe_res = sm.wipe_non_protected("CONFIRM WIPE")
    assert wipe_res["ok"] is True
    assert not (root / "workspace" / "screenshots" / "shot.png").exists()
    # Protected file, installed skill, active task, and ledger MUST survive wipe
    assert (root / "server.py").exists()
    assert (root / "workspace" / "skills" / "demo_skill" / "main.py").exists()
    with db_session(sm.db_path) as conn:
        assert conn.execute("SELECT COUNT(*) AS c FROM tasks WHERE task_id='active_task_1'").fetchone()["c"] == 1
        assert conn.execute("SELECT COUNT(*) AS c FROM conversations").fetchone()["c"] == 0
        assert conn.execute("SELECT COUNT(*) AS c FROM ledger_blocks").fetchone()["c"] >= 2
    assert ledger.verify_chain()[0] is True


def test_daily_scheduler_and_storage_api_routes(tmp_path: Path) -> None:
    root, _ledger, sm = _make_fixture_env(tmp_path)

    async def _run_sched() -> None:
        task = sm.start_daily_scheduler(interval_seconds=60.0)
        assert sm.is_scheduler_running() is True
        for _ in range(40):
            if sm._daily_run_count >= 1:
                break
            await asyncio.sleep(0.05)
        assert sm._daily_run_count >= 1
        assert not task.done()
        await sm.stop_daily_scheduler()
        assert sm.is_scheduler_running() is False

    asyncio.run(_run_sched())

    cfg_path = tmp_path / "config.json"
    cfg_path.write_text((SHADOW_ROOT / "config" / "config.json").read_text(encoding="utf-8"), encoding="utf-8")
    app_db_path = tmp_path / "app_srv.db"
    init_db(app_db_path)
    app = create_app(
        config_manager=ConfigManager(cfg_path),
        db_path=app_db_path,
        auth_secret="sec23-test-secret",
        manage_pid=False,
    )
    app.state.storage_manager = sm

    with TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50223)) as client:
        app.state.storage_manager = sm
        app.state.security_ledger = _ledger
        assert client.get("/").status_code == 200
        st = client.get("/api/storage", headers={"Host": "127.0.0.1:8765"})
        assert st.status_code == 200
        assert "by_category" in st.json()["usage"]

        bad_wipe = client.post(
            "/api/cleanup/wipe",
            headers={"Host": "127.0.0.1:8765", "Origin": "http://127.0.0.1:8765"},
            json={"confirmation": "nope", "level3_approved": True},
        )
        assert bad_wipe.status_code == 403

        chat_res = client.post(
            "/api/chat",
            headers={"Host": "127.0.0.1:8765", "Origin": "http://127.0.0.1:8765"},
            json={"message": "Shadow, storage dikhao"},
        )
        assert chat_res.status_code == 200
        assert "SHADOW storage" in chat_res.json()["reply"]

        cln = client.post(
            "/api/cleanup",
            headers={"Host": "127.0.0.1:8765", "Origin": "http://127.0.0.1:8765"},
            json={"target": "all"},
        )
        assert cln.status_code == 200 and cln.json()["ok"] is True
