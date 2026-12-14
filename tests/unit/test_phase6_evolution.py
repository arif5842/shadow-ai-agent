"""Phase 6 Recovery & Self-Evolution unit tests."""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend.memory.database import db_session
from backend.recovery.recovery_manager import RecoveryManager
from backend.recovery.self_evolution_manager import RELOAD_EXIT_CODE, SelfEvolutionManager
from backend.security.security_ledger import SecurityLedger


def _make_sandbox_repo(tmp_path: Path) -> tuple[Path, SecurityLedger]:
    root = tmp_path / "repo"
    (root / "backend" / "ai").mkdir(parents=True)
    (root / "frontend").mkdir(parents=True)
    (root / "config").mkdir(parents=True)
    (root / "database").mkdir(parents=True)
    (root / "tests" / "unit").mkdir(parents=True)

    (root / "server.py").write_text("VERSION = 'v1'\n", encoding="utf-8")
    (root / "backend" / "ai" / "brain.py").write_text("BRAIN = 'v1'\n", encoding="utf-8")
    (root / "frontend" / "index.html").write_text("<h1>v1</h1>\n", encoding="utf-8")
    (root / "config" / "config.json").write_text('{"mode": "OFFLINE"}\n', encoding="utf-8")
    (root / "tests" / "unit" / "test_smoke.py").write_text(
        "def test_ok():\n    assert True\n", encoding="utf-8"
    )

    fixed_key = b"\x22" * 32
    ledger = SecurityLedger(
        db_path=root / "database" / "shadow.db",
        meta_path=root / "database" / "meta.json",
        shadow_root=root,
        hmac_key_provider=lambda: fixed_key,
    )
    ledger.ensure_genesis()
    ledger.init_protected_baseline_if_empty()
    return root, ledger


def test_recovery_manager_retries_and_proactive_bug_alert(tmp_path: Path) -> None:
    sleeps: list[float] = []

    async def fake_sleep(d: float) -> None:
        sleeps.append(d)

    rm = RecoveryManager(db_path=tmp_path / "r.db", exception_threshold=3, sleep_fn=fake_sleep)

    attempts = {"n": 0}

    async def flaky_db() -> str:
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise sqlite3.OperationalError("database is locked")
        return "ok"

    assert asyncio.run(rm.retry_with_backoff("db_write", flaky_db)) == "ok"
    assert sleeps == [0.5, 1.0]

    # Repeated exceptions emit Hinglish bug proposal on 3rd failure without mutating files
    assert rm.record_exception("brain.py", RuntimeError("timeout")) is None
    assert rm.record_exception("brain.py", RuntimeError("timeout")) is None
    prop = rm.record_exception("brain.py", RuntimeError("timeout"), suggested_diff="--- a/brain.py")
    assert prop is not None
    assert "bug detect hua hai" in prop.alert_message
    assert prop.status == "pending"


def test_staging_isolation_blocks_broken_syntax_and_failing_tests(tmp_path: Path) -> None:
    root, ledger = _make_sandbox_repo(tmp_path)
    evo = SelfEvolutionManager(ledger=ledger, shadow_root=root, backups_dir=root / "backups")

    # 1. Broken Python syntax in stage/ -> halts, production untouched
    bad_syntax = evo.stage_changes({"server.py": "def broken(:\n    pass\n"}, reason="Bad syntax")
    assert bad_syntax["ok"] is False
    assert bad_syntax["step"] == "STAGE"
    assert bad_syntax["production_untouched"] is True
    assert (root / "server.py").read_text(encoding="utf-8") == "VERSION = 'v1'\n"

    # 2. Failing stage test -> halts, production untouched
    evo_fail_test = SelfEvolutionManager(
        ledger=ledger,
        shadow_root=root,
        backups_dir=root / "backups",
        stage_test_fn=lambda _sd: (False, "1 failed in stage pytest"),
    )
    bad_test = evo_fail_test.stage_changes({"server.py": "VERSION = 'v2'\n"}, reason="Fail test")
    assert bad_test["ok"] is False and bad_test["step"] == "STAGE"
    assert (root / "server.py").read_text(encoding="utf-8") == "VERSION = 'v1'\n"

    with db_session(ledger._db_path) as conn:
        actions = [r[0] for r in conn.execute("SELECT action_type FROM ledger_blocks").fetchall()]
        assert actions.count("SELF_EVOLUTION_STAGE_FAILED") == 2


def test_backup_retention_and_ordered_promotion_sequence(tmp_path: Path) -> None:
    root, ledger = _make_sandbox_repo(tmp_path)
    evo = SelfEvolutionManager(
        ledger=ledger,
        shadow_root=root,
        backups_dir=root / "backups",
        retention_count=5,
        stage_test_fn=lambda _sd: (True, "ok"),
    )

    # Create 7 backups -> retention=5 prunes oldest 2
    for i in range(7):
        evo.create_pre_promote_backup(f"20261213T00000{i}Z")
    assert len(evo.list_backups()) == 5
    assert evo.list_backups()[0] == "20261213T000002Z"

    # Stage valid update to protected server.py
    staged = evo.stage_changes({"server.py": "VERSION = 'v2'\n"}, reason="Upgrade server")
    assert staged["ok"] is True and "--- a/server.py" in staged["unified_diffs"]["server.py"]

    # Requires explicit Level 3 approval
    with pytest.raises(PermissionError):
        evo.promote_staged(staged["stage_id"], level3_approved=False)

    checkpoints_saved = {"called": False}
    uv_server = SimpleNamespace(should_exit=False)
    app_state = SimpleNamespace(exit_code=0, uvicorn_server=uv_server)

    promo = evo.promote_staged(
        staged["stage_id"],
        level3_approved=True,
        save_checkpoints_fn=lambda: checkpoints_saved.__setitem__("called", True),
        app_state=app_state,
    )
    assert promo["ok"] is True
    assert checkpoints_saved["called"] is True
    assert app_state.exit_code == RELOAD_EXIT_CODE
    assert uv_server.should_exit is True
    assert (root / "server.py").read_text(encoding="utf-8") == "VERSION = 'v2'\n"
    assert ledger.verify_chain_and_files()["ok"] is True

    # Verify strict ledger ordering: START -> BASELINE_UPDATED -> COMMITTED
    with db_session(ledger._db_path) as conn:
        actions = [r[0] for r in conn.execute("SELECT action_type FROM ledger_blocks ORDER BY block_index").fetchall()]
    start_i = actions.index("SELF_EVOLUTION_PROMOTE_START")
    base_i = actions.index("BASELINE_UPDATED")
    commit_i = actions.index("SELF_EVOLUTION_PROMOTE_COMMITTED")
    assert start_i < base_i < commit_i


def test_step_d_failure_and_health_check_rollback_halt(tmp_path: Path) -> None:
    root, ledger = _make_sandbox_repo(tmp_path)
    evo = SelfEvolutionManager(
        ledger=ledger,
        shadow_root=root,
        backups_dir=root / "backups",
        stage_test_fn=lambda _sd: (True, "ok"),
    )

    # 1. Inject failure during Step D.4 -> rolls back server.py & meta.json
    s1 = evo.stage_changes({"server.py": "VERSION = 'v_broken'\n"}, reason="Inject fail")
    uv1 = SimpleNamespace(should_exit=False)
    app1 = SimpleNamespace(exit_code=0, uvicorn_server=uv1)
    res1 = evo.promote_staged(
        s1["stage_id"],
        level3_approved=True,
        app_state=app1,
        inject_promote_error_at_step=4,
    )
    assert res1["ok"] is False and res1["rolled_back"] is True
    assert (root / "server.py").read_text(encoding="utf-8") == "VERSION = 'v1'\n"
    assert ledger.verify_chain_and_files()["ok"] is True

    # 2. Promote cleanly, then simulate post-reload health failure -> rollback + 1 retry -> 2nd fail HALTS
    evo2 = SelfEvolutionManager(
        ledger=ledger,
        shadow_root=root,
        backups_dir=root / "backups",
        stage_test_fn=lambda _sd: (True, "ok"),
    )
    s2 = evo2.stage_changes({"server.py": "VERSION = 'v3'\n"}, reason="Bad runtime health")
    promo2 = evo2.promote_staged(s2["stage_id"], level3_approved=True)
    assert promo2["ok"] is True and (root / "server.py").read_text(encoding="utf-8") == "VERSION = 'v3'\n"

    # First health check fails -> rolls back to v1, retry_count becomes 1, triggers exit 42
    app2 = SimpleNamespace(exit_code=0, uvicorn_server=SimpleNamespace(should_exit=False))
    hc1 = evo2.verify_post_reload_health(
        s2["timestamp"],
        timeout_s=0.0,
        health_fn=lambda: {"status": "error", "chain_valid": False},
        app_state=app2,
    )
    assert hc1["ok"] is False and hc1["rolled_back"] is True
    assert hc1["rollback"]["halted"] is False
    assert app2.exit_code == RELOAD_EXIT_CODE
    assert (root / "server.py").read_text(encoding="utf-8") == "VERSION = 'v1'\n"

    # Second health check ALSO fails -> HALTS self-evolution for session (no auto-regeneration)
    hc2 = evo2.verify_post_reload_health(
        s2["timestamp"],
        timeout_s=0.0,
        health_fn=lambda: {"status": "error", "chain_valid": False},
    )
    assert hc2["rollback"]["halted"] is True
    assert evo2.evolution_halted is True

    # Further stage_changes refused once halted
    refused = evo2.stage_changes({"server.py": "VERSION = 'v4'\n"})
    assert refused["ok"] is False and refused["step"] == "HALTED"
