"""Phase 5 Security & Keys unit tests."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from backend.memory.database import db_session
from backend.security.key_manager import KeyManager
from backend.security.security_ledger import SecurityLedger
from backend.security.security_manager import SecurityBlockedError, SecurityManager
from config.config_manager import SHADOW_ROOT


class InMemoryCredStore:
    """In-memory mock of Windows Credential Manager (DPAPI) for unit tests."""

    def __init__(self) -> None:
        self._data: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, username: str) -> str | None:
        return self._data.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self._data[(service, username)] = password


def _setup_ledger(tmp_path: Path) -> tuple[SecurityLedger, Path]:
    fake_root = tmp_path / "shadow_root"
    (fake_root / "backend" / "ai").mkdir(parents=True)
    (fake_root / "database").mkdir(parents=True)
    (fake_root / "server.py").write_text("# server v1\n", encoding="utf-8")
    (fake_root / "backend" / "ai" / "brain.py").write_text("# brain v1\n", encoding="utf-8")

    fixed_key = b"\x11" * 32
    ledger = SecurityLedger(
        db_path=fake_root / "database" / "shadow.db",
        meta_path=fake_root / "database" / "meta.json",
        shadow_root=fake_root,
        hmac_key_provider=lambda: fixed_key,
    )
    ledger.ensure_genesis()
    ledger.init_protected_baseline_if_empty()
    return ledger, fake_root


def test_ledger_verification_tamper_detection_and_freeze(tmp_path: Path) -> None:
    ledger, fake_root = _setup_ledger(tmp_path)
    sec = SecurityManager(ledger)

    ledger.log_event("TEST_ACTION", "unit_test", {"step": 1})
    res_ok = ledger.verify_chain_and_files()
    assert res_ok["ok"] is True and res_ok["tamper_locked"] is False
    assert res_ok["tamper_model"] == "tamper-evident"

    # Deliberate file tamper -> detects mismatch and freezes Level 2/3 actions
    (fake_root / "server.py").write_text("# tampered!\n", encoding="utf-8")
    res_bad = ledger.verify_chain_and_files()
    assert res_bad["ok"] is False
    assert res_bad["tamper_locked"] is True
    assert "server.py" in res_bad["mismatched_files"]
    assert "tampering detect hui hai" in res_bad["alert"]

    with pytest.raises(SecurityBlockedError):
        sec.check_level_allowed("file_op", {"operation": "create", "path": "a.txt"}, confirmed=True)

    # Restore file -> chain still valid, tamper lock clears
    (fake_root / "server.py").write_text("# server v1\n", encoding="utf-8")
    assert ledger.verify_chain_and_files()["ok"] is True

    # Deliberate DB row tamper -> HMAC verification detects it
    with db_session(ledger._db_path) as conn:
        conn.execute("UPDATE ledger_blocks SET action_type = 'FORGED' WHERE block_index = 1")
    res_db_bad = ledger.verify_chain_and_files(log_on_tamper=False)
    assert res_db_bad["ok"] is False and res_db_bad["tamper_locked"] is True


def test_baseline_update_restricted_to_self_evolution_manager(tmp_path: Path) -> None:
    ledger, fake_root = _setup_ledger(tmp_path)
    (fake_root / "server.py").write_text("# server v2\n", encoding="utf-8")

    # Direct call from non-evolution module must fail
    with pytest.raises(PermissionError):
        ledger.update_protected_baseline(["server.py"], "unauthorized", level3_approved=True)

    # Authorized evolution caller with Level 3 approval updates baseline cleanly
    with patch.object(SecurityLedger, "_is_authorized_evolution_caller", return_value=True):
        with pytest.raises(PermissionError):
            ledger.update_protected_baseline(["server.py"], "missing approval", level3_approved=False)
        updated = ledger.update_protected_baseline(["server.py"], "approved rebuild", level3_approved=True)
        assert "server.py" in updated

    assert ledger.verify_chain_and_files()["ok"] is True


def test_security_manager_levels_hard_deny_and_cloud_upload_log(tmp_path: Path) -> None:
    ledger, _ = _setup_ledger(tmp_path)
    sec = SecurityManager(ledger)

    # Level 1
    assert sec.classify("get_pc_stats", {}) == "LEVEL_1"
    assert sec.classify("capture_screen", {"monitor_index": 1}) == "LEVEL_1"
    assert sec.classify("open_url", {"url": "https://example.com"}) == "LEVEL_1"

    # Level 2
    assert sec.classify("file_op", {"operation": "write", "path": "workspace/x.txt"}) == "LEVEL_2"
    assert sec.classify("analyze_screen_cloud", {"question": "err?"}) == "LEVEL_2"
    assert sec.classify("rotate_api_key", {"provider": "gemini"}) == "LEVEL_2"

    # Level 3 + shell allowlist
    assert sec.classify("run_safe_check", {"command": "pytest"}) == "LEVEL_3"
    assert sec.classify("self_evolution_rebuild", {}) == "LEVEL_3"
    assert sec.classify("file_op", {"operation": "write", "path": "workspace/shadow_core/a.py"}) == "LEVEL_3"

    # HARD_DENY
    assert sec.classify("run_safe_check", {"command": "rm -rf /"}) == "HARD_DENY"
    assert sec.classify("registry_edit", {"key": "HKLM\\Run"}) == "HARD_DENY"
    assert sec.classify("open_url", {"url": "https://evil.test/payload.exe"}) == "HARD_DENY"
    assert sec.classify("open_url", {"url": "javascript:alert(1)"}) == "HARD_DENY"
    assert sec.classify("file_op", {"operation": "read", "path": ".env"}) == "HARD_DENY"
    assert sec.classify("open_app", {"app_name": "powershell reg add HKCU\\Run"}) == "HARD_DENY"

    # Cloud upload confirmation logs SHA-256 only, never raw content
    prompt_info = sec.build_cloud_upload_prompt("gemini", "image")
    assert prompt_info["default_action"] == "cancel"
    assert "[Preview] [Send] [Cancel]" in prompt_info["prompt"]

    secret_bytes = b"SECRET_IMAGE_BYTES_DO_NOT_LOG"
    rec = sec.record_cloud_upload_decision("gemini", "image", secret_bytes, approved=True)
    assert rec["decision"] == "approved"
    with db_session(ledger._db_path) as conn:
        row = conn.execute("SELECT * FROM cloud_upload_logs ORDER BY id DESC LIMIT 1").fetchone()
        assert row is not None and row["content_sha256"] == rec["content_sha256"]


def test_key_manager_env_import_policy_and_rotation_no_writeback(tmp_path: Path) -> None:
    ledger, fake_root = _setup_ledger(tmp_path)
    env_file = fake_root / ".env"
    store = InMemoryCredStore()
    km = KeyManager(ledger=ledger, env_path=env_file, store=store)

    # 1. First-run import: .env has key, CredMgr empty -> import + clear .env
    gemini_v1 = "AIza" + ("1" * 35)
    env_file.write_text(
        f"SHADOW_AUTH_SECRET=local-sec\nGEMINI_API_KEY={gemini_v1}\nNVIDIA_API_KEY=\nGROQ_API_KEY=\n",
        encoding="utf-8",
    )
    imported = km.import_from_env_on_startup()
    assert len(imported) == 1 and imported[0]["outcome"] == "imported_to_credential_manager"
    assert km.get_key("gemini") == gemini_v1
    assert gemini_v1 not in env_file.read_text(encoding="utf-8")
    assert "SHADOW_AUTH_SECRET=local-sec" in env_file.read_text(encoding="utf-8")

    # 2. Both .env and CredMgr have key -> CredMgr wins, .env cleared
    gemini_env_stale = "AIza" + ("9" * 35)
    env_file.write_text(
        f"SHADOW_AUTH_SECRET=local-sec\nGEMINI_API_KEY={gemini_env_stale}\n",
        encoding="utf-8",
    )
    imported2 = km.import_from_env_on_startup()
    assert imported2[0]["outcome"] == "credential_manager_kept_env_cleared"
    assert km.get_key("gemini") == gemini_v1
    assert gemini_env_stale not in env_file.read_text(encoding="utf-8")

    # 3. Rotation: failed validation keeps old key
    reloaded: list[tuple[str, str]] = []
    fail_res = asyncio.run(
        km.rotate_key(
            "gemini",
            "AIza" + ("2" * 35),
            validator_fn=lambda _p, _k: asyncio.sleep(0, result=(False, "HTTP 401")),
            hot_reload_fn=lambda p, k: reloaded.append((p, k)),
        )
    )
    assert fail_res["ok"] is False
    assert km.get_key("gemini") == gemini_v1
    assert len(reloaded) == 0

    # 4. Rotation: valid key updates CredMgr ONLY (never .env), hot-reloads, logs KEY_ROTATED without key/hash
    gemini_v2 = "AIza" + ("3" * 35)
    ok_res = asyncio.run(
        km.rotate_key(
            "gemini",
            gemini_v2,
            validator_fn=lambda _p, _k: asyncio.sleep(0, result=(True, "HTTP 200")),
            hot_reload_fn=lambda p, k: reloaded.append((p, k)),
        )
    )
    assert ok_res["ok"] is True
    assert km.get_key("gemini") == gemini_v2
    assert reloaded == [("gemini", gemini_v2)]
    assert gemini_v2 not in env_file.read_text(encoding="utf-8")
    assert ledger.verify_chain_and_files()["ok"] is True

    # 5. HUD masked input & screen-record warning present
    html = (SHADOW_ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
    assert 'type="password"' in html
    assert 'autocomplete="new-password"' in html
    assert "screen recording band kar do" in html
