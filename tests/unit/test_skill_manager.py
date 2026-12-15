"""Section 22 Skill System unit tests."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from backend.ai.prompts import build_system_prompt
from backend.memory.database import db_session, init_db
from backend.orchestrator.skill_manager import (
    SkillManager,
    SkillPermissionError,
    SkillValidationError,
)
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


def _build_env(tmp_path: Path) -> tuple[SkillManager, SecurityLedger, Path, Path]:
    fake_root = tmp_path / "root"
    (fake_root / "database").mkdir(parents=True)
    db_path = fake_root / "database" / "shadow.db"
    init_db(db_path)
    ledger = SecurityLedger(
        db_path=db_path,
        meta_path=fake_root / "database" / "meta.json",
        shadow_root=fake_root,
        hmac_key_provider=lambda: b"\x33" * 32,
    )
    skills_dir = tmp_path / "installed_skills"
    tmp_dir = tmp_path / "tmp_work"
    sm = SkillManager(
        skills_dir=skills_dir,
        tmp_dir=tmp_dir,
        db_path=db_path,
        ledger=ledger,
        ram_mb_fn=lambda: 4096.0,
    )
    return sm, ledger, skills_dir, db_path


def _create_skill_pack(
    folder: Path,
    *,
    name: str = "sample_tool",
    license_id: str = "MIT",
    level: int = 1,
    requires_packages: list[str] | None = None,
    keywords: list[str] | None = None,
    script_body: str | None = None,
    override_manifest: dict[str, Any] | None = None,
) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    manifest: dict[str, Any] = {
        "name": name,
        "version": "1.0.0",
        "description": "Sample test skill for SHADOW.",
        "author": "Test",
        "license": license_id,
        "entrypoint": "main.py",
        "runtime": "python",
        "permissions": ["file_read"],
        "requires_packages": list(requires_packages or []),
        "trigger_keywords": list(keywords or ["sample ping"]),
        "input_schema": {
            "type": "object",
            "required": ["text"],
            "properties": {"text": {"type": "string"}},
            "additionalProperties": False,
        },
        "output_schema": {
            "type": "object",
            "required": ["reply"],
            "properties": {
                "reply": {"type": "string"},
                "saw_secret": {"type": "boolean"},
                "cwd": {"type": "string"},
            },
        },
        "min_ram_mb": 64,
        "offline_capable": True,
        "level": level,
    }
    if override_manifest:
        manifest.update(override_manifest)
    (folder / "skill.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    body = script_body or (
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "data = json.loads(Path(os.environ['SHADOW_SKILL_INPUT_PATH']).read_text(encoding='utf-8'))\n"
        "out = {'reply': str(data.get('text', '')), 'saw_secret': 'GEMINI_API_KEY' in os.environ, 'cwd': os.getcwd()}\n"
        "Path(os.environ['SHADOW_SKILL_OUTPUT_PATH']).write_text(json.dumps(out), encoding='utf-8')\n"
        "print(json.dumps(out))\n"
    )
    (folder / "main.py").write_text(body, encoding="utf-8")
    (folder / "README.md").write_text('# Sample\n```json\n{"text": "hi"}\n```\n', encoding="utf-8")
    (folder / "LICENSE").write_text(f"{license_id} License\n", encoding="utf-8")
    return folder


def test_valid_install_registered_and_tool_registry_and_prompt(tmp_path: Path) -> None:
    sm, ledger, skills_dir, db_path = _build_env(tmp_path)
    reg = ToolRegistry()
    sm._on_registry_change = lambda: reg.sync_skills_from_manager(sm)

    example_src = SHADOW_ROOT / "workspace" / "skills" / "example_echo"
    res = sm.install_skill(example_src, confirmed=True)
    assert res["ok"] is True
    assert res["name"] == "example_echo"
    assert (skills_dir / "example_echo" / "skill.json").exists()

    listed = sm.list_skills()
    assert len(listed) == 1 and listed[0]["name"] == "example_echo"

    assert reg.is_registered("skill__example_echo")
    gate_res = asyncio.run(
        reg.execute_validated_pipeline(
            tool_name="skill__example_echo",
            raw_arguments={"text": "hello"},
            mode="OFFLINE",
            confirmed=False,
        )
    )
    assert gate_res["ok"] is True
    assert gate_res["result"]["result"] == {"echo": "hello", "length": 5}

    # Verify prompt includes installed skill name, description, schema summary
    prompt_txt = build_system_prompt(installed_skills=sm.get_tier3_tool_specs())
    assert "skill__example_echo" in prompt_txt
    assert "Echo input text" in prompt_txt

    # Verify ledger has SKILL_INSTALLED and SKILL_EXECUTED, never script source
    assert ledger.verify_chain()[0] is True
    with db_session(db_path) as conn:
        actions = [r["action_type"] for r in conn.execute("SELECT action_type FROM ledger_blocks").fetchall()]
    assert "SKILL_INSTALLED" in actions
    assert "SKILL_EXECUTED" in actions


def test_reject_no_auto_install_bad_schema_unknown_license_bad_package_and_symlink(
    tmp_path: Path, monkeypatch: Any
) -> None:
    sm, _ledger, skills_dir, _db = _build_env(tmp_path)

    # 1. No auto-install without explicit command/confirmation
    pack_unconf = _create_skill_pack(tmp_path / "src_unconf", name="unconf_skill")
    with pytest.raises(SkillPermissionError):
        sm.install_skill(pack_unconf, confirmed=False)
    assert sm.list_skills() == []

    # 2. Bad schema -> rejected
    pack_bad_schema = _create_skill_pack(
        tmp_path / "src_bad_schema",
        name="bad_schema",
        override_manifest={"runtime": "python", "entrypoint": "main.ps1"},
    )
    with pytest.raises(SkillValidationError):
        sm.install_skill(pack_bad_schema, confirmed=True)
    assert not (skills_dir / "bad_schema").exists()

    # 3. Unknown license -> rejected
    pack_bad_lic = _create_skill_pack(
        tmp_path / "src_bad_lic",
        name="bad_lic",
        license_id="PROPRIETARY-UNKNOWN",
    )
    with pytest.raises(SkillValidationError):
        sm.install_skill(pack_bad_lic, confirmed=True)
    assert not (skills_dir / "bad_lic").exists()

    # 4. Non-allowlisted package -> rejected
    pack_bad_pkg = _create_skill_pack(
        tmp_path / "src_bad_pkg",
        name="bad_pkg",
        requires_packages=["evil-unverified-pkg==9.9.9"],
    )
    with pytest.raises(SkillValidationError):
        sm.install_skill(pack_bad_pkg, confirmed=True)
    assert not (skills_dir / "bad_pkg").exists()

    # 5. Malicious skill (symlink in assets) -> rejected
    pack_sym = _create_skill_pack(tmp_path / "src_sym", name="sym_skill")
    assets = pack_sym / "assets"
    assets.mkdir()
    evil_target = tmp_path / "outside_secret.txt"
    evil_target.write_text("secret", encoding="utf-8")
    sym_file = assets / "leak.txt"
    try:
        os.symlink(evil_target, sym_file)
    except OSError:
        sym_file.write_text("placeholder", encoding="utf-8")
        monkeypatch.setattr(
            "backend.orchestrator.skill_manager.is_reparse_or_symlink",
            lambda p: Path(p).name == "leak.txt",
        )
    with pytest.raises(SkillValidationError):
        sm.install_skill(pack_sym, confirmed=True)
    assert not (skills_dir / "sym_skill").exists()


def test_t1_fast_path_t2_proposal_subprocess_isolation_and_uninstall(
    tmp_path: Path, monkeypatch: Any
) -> None:
    sm, ledger, skills_dir, db_path = _build_env(tmp_path)
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaFakeSecretKeyShouldBeStripped")

    pack_l1 = _create_skill_pack(
        tmp_path / "src_probe",
        name="env_probe",
        level=1,
        keywords=["probe check"],
    )
    pack_l2 = _create_skill_pack(
        tmp_path / "src_l2",
        name="pdf_summary",
        level=2,
        keywords=["summarize pdf"],
    )
    sm.install_skill(pack_l1, confirmed=True)
    sm.install_skill(pack_l2, confirmed=True)

    # T1 fast-path keyword match auto-runs level=1 skill
    t1 = sm.match_tier1_fast_path("Shadow, run probe check now")
    assert t1 is not None and t1["skill"] == "env_probe"

    exec_res = asyncio.run(sm.execute_skill("env_probe", {"text": "isolated"}))
    assert exec_res["ok"] is True
    assert exec_res["result"]["saw_secret"] is False
    assert Path(exec_res["result"]["cwd"]).resolve() == (skills_dir / "env_probe").resolve()
    assert exec_res["badge"] == "⚡ skill: env_probe"

    # Privacy check: skill_usage_log stores hashes only, never raw inputs
    with db_session(db_path) as conn:
        row = conn.execute("SELECT input_hash, output_hash FROM skill_usage_log WHERE skill_name='env_probe'").fetchone()
    assert row is not None and len(row["input_hash"]) == 64 and len(row["output_hash"]) == 64

    # T2 proposes matching enabled skills with recommendation tag
    t2 = sm.match_tier2_schema("please summarize pdf report", candidate_inputs={"text": "hello"})
    assert len(t2) >= 1
    assert any(item["skill"] == "pdf_summary" and item["tag"] == "recommendation" for item in t2)

    # Level 2 skill blocks without confirmation
    with pytest.raises(SkillPermissionError):
        asyncio.run(sm.execute_skill("pdf_summary", {"text": "hi"}, confirmed=False))

    # Uninstall removes files + DB row + logs SKILL_UNINSTALLED
    sm.uninstall_skill("env_probe", level3_approved=True)
    assert not (skills_dir / "env_probe").exists()
    assert sm.get_skill("env_probe") is None
    with db_session(db_path) as conn:
        actions = [r["action_type"] for r in conn.execute("SELECT action_type FROM ledger_blocks").fetchall()]
    assert "SKILL_UNINSTALLED" in actions


def test_skills_api_routes_install_run_disable_uninstall(tmp_path: Path) -> None:
    sm, ledger, skills_dir, db_path = _build_env(tmp_path)
    cfg_data = json.loads((SHADOW_ROOT / "config" / "config.json").read_text(encoding="utf-8"))
    cfg_data["mode"] = "OFFLINE"
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(json.dumps(cfg_data), encoding="utf-8")
    cfg = ConfigManager(cfg_path)

    iso_env = tmp_path / ".env"
    iso_env.write_text("", encoding="utf-8")
    km = KeyManager(ledger=ledger, env_path=iso_env, store=_InMemoryCredStore())

    app = create_app(
        config_manager=cfg,
        db_path=db_path,
        security_ledger=ledger,
        key_manager=km,
        auth_secret="skills-route-secret",
        manage_pid=False,
    )
    app.state.skill_manager = sm
    pack_dir = _create_skill_pack(tmp_path / "api_pack", name="route_echo", level=2)

    with TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50115)) as client:
        assert client.get("/", headers={"Host": "127.0.0.1:8765"}).status_code == 200
        hdrs = {"Host": "127.0.0.1:8765", "Origin": "http://127.0.0.1:8765"}

        # Install without confirm -> 403
        r_unconf = client.post(
            "/api/skills/install",
            headers=hdrs,
            json={"path": str(pack_dir), "confirmed": False},
        )
        assert r_unconf.status_code == 403

        # Install with Level 3 approval -> 200
        r_inst = client.post(
            "/api/skills/install",
            headers=hdrs,
            json={"path": str(pack_dir), "confirmed": True, "level3_approved": True},
        )
        assert r_inst.status_code == 200 and r_inst.json()["name"] == "route_echo"

        r_list = client.get("/api/skills", headers={"Host": "127.0.0.1:8765"})
        assert r_list.status_code == 200 and len(r_list.json()["skills"]) == 1

        r_run = client.post(
            "/api/skills/route_echo/run",
            headers=hdrs,
            json={"inputs": {"text": "boss"}, "confirmed": True},
        )
        assert r_run.status_code == 200 and r_run.json()["ok"] is True

        r_dis = client.post(
            "/api/skills/route_echo/disable",
            headers=hdrs,
            json={"enabled": False},
        )
        assert r_dis.status_code == 200 and r_dis.json()["enabled"] is False

        r_uninst = client.post(
            "/api/skills/route_echo/uninstall",
            headers=hdrs,
            json={"confirmed": True, "level3_approved": True},
        )
        assert r_uninst.status_code == 200 and not (skills_dir / "route_echo").exists()
