"""Phase 1 Foundation unit tests: logger redaction, database WAL, config load, and HUD/server auth."""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from backend.memory.database import db_session, get_db, init_db
from backend.recovery.logger import (
    BACKUP_COUNT,
    MAX_BYTES,
    get_logger,
    redact_secrets,
)
from config.config_manager import (
    ConfigError,
    ConfigManager,
    SHADOW_ROOT,
    load_apps,
    load_approved_packages,
)
from server import create_app


def test_logger_redacts_all_secret_patterns_and_tracebacks(tmp_path: Path) -> None:
    gemini_key = "AIza" + ("A" * 35)
    nvidia_key = "nvapi-" + ("B" * 64)
    groq_key = "gsk_" + ("C" * 52)
    bearer_tok = "Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.payload.sig"
    auth_line = "SHADOW_AUTH_SECRET=supersecretvalue123"

    sample = f"{gemini_key} | {nvidia_key} | {groq_key} | {bearer_tok} | {auth_line}"
    redacted = redact_secrets(sample)
    for secret_val in (gemini_key, nvidia_key, groq_key, "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9", "supersecretvalue123"):
        assert secret_val not in redacted
    assert redacted.count("***REDACTED***") == 5

    log_file = tmp_path / "shadow_test.log"
    logger = get_logger("shadow.test.redaction", log_path=log_file, level=logging.INFO)
    logger.info("Leaky msg %s %s", gemini_key, nvidia_key)
    try:
        raise RuntimeError(f"Failure with {groq_key} and {bearer_tok} and {auth_line}")
    except RuntimeError:
        logger.exception("Caught failure")

    for handler in list(logger.handlers):
        handler.flush()
        handler.close()
        logger.removeHandler(handler)

    content = log_file.read_text(encoding="utf-8")
    assert gemini_key not in content
    assert nvidia_key not in content
    assert groq_key not in content
    assert "supersecretvalue123" not in content
    assert "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9" not in content
    assert "***REDACTED***" in content
    assert MAX_BYTES == 5 * 1024 * 1024
    assert BACKUP_COUNT == 5


def test_database_enforces_wal_and_busy_timeout(tmp_path: Path) -> None:
    db_path = tmp_path / "test_shadow.db"
    init_db(db_path)

    conn = get_db(db_path)
    try:
        journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        busy_timeout = conn.execute("PRAGMA busy_timeout").fetchone()[0]
        foreign_keys = conn.execute("PRAGMA foreign_keys").fetchone()[0]
        assert str(journal_mode).lower() == "wal"
        assert int(busy_timeout) == 5000
        assert int(foreign_keys) == 1

        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        expected = {
            "conversations",
            "summaries",
            "user_prefs",
            "project_context",
            "cost_ledger",
            "response_cache",
            "tasks",
            "task_file_diffs",
            "ledger_blocks",
            "cloud_upload_logs",
        }
        assert expected.issubset(tables)
    finally:
        conn.close()

    with db_session(db_path) as s:
        s.execute(
            "INSERT INTO user_prefs (key, value, updated_at) VALUES (?, ?, ?)",
            ("theme", "amber", "2026-12-12T00:00:00Z"),
        )
    with db_session(db_path) as s:
        row = s.execute("SELECT value FROM user_prefs WHERE key='theme'").fetchone()
        assert row is not None and row["value"] == "amber"


def test_config_manager_load_validate_and_update(tmp_path: Path) -> None:
    cfg_mgr = ConfigManager()
    assert cfg_mgr.get("app.name") == "SHADOW"
    assert cfg_mgr.get("app.host") == "127.0.0.1"
    assert cfg_mgr.get("mode") in {"ONLINE", "OFFLINE", "AUTOMATIC"}
    assert cfg_mgr.get("ai.ollama.max_param_billions") <= 3
    assert cfg_mgr.get("ai.swarm_min_free_ram_gb") >= 3.0

    apps = load_apps()
    assert "notepad" in apps and "chrome" in apps

    pkgs = load_approved_packages()
    assert "numpy" in pkgs and "requests" in pkgs and len(pkgs["numpy"]["sha256"]) > 0

    custom_cfg = tmp_path / "config.json"
    custom_cfg.write_text(
        json.dumps({"app": {"host": "0.0.0.0", "port": 8765}}),
        encoding="utf-8",
    )
    with pytest.raises(ConfigError):
        ConfigManager(custom_cfg)

    valid_cfg = tmp_path / "valid_config.json"
    valid_cfg.write_text(json.dumps({"mode": "OFFLINE"}), encoding="utf-8")
    cm = ConfigManager(valid_cfg)
    updated = cm.update({"mode": "AUTOMATIC"})
    assert updated["mode"] == "AUTOMATIC"
    assert ConfigManager(valid_cfg).get("mode") == "AUTOMATIC"


def test_server_auth_health_and_ws_rejection(tmp_path: Path) -> None:
    db_path = tmp_path / "srv.db"
    init_db(db_path)
    cfg_copy = tmp_path / "config.json"
    cfg_copy.write_text(
        (SHADOW_ROOT / "config" / "config.json").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    app = create_app(
        config_manager=ConfigManager(cfg_copy),
        db_path=db_path,
        auth_secret="test-local-secret-only",
        manage_pid=False,
    )

    with TestClient(
        app,
        base_url="http://127.0.0.1:8765",
        client=("127.0.0.1", 50000),
    ) as client:
        unauth = client.get("/api/status", headers={"Host": "127.0.0.1:8765"})
        assert unauth.status_code == 401

        root_res = client.get("/", headers={"Host": "127.0.0.1:8765"})
        assert root_res.status_code == 200
        assert "shadow_session" in root_res.cookies

        health_res = client.get("/health", headers={"Host": "127.0.0.1:8765"})
        assert health_res.status_code == 200
        payload = health_res.json()
        assert payload["status"] == "ok"
        assert "chain_valid" in payload

        status_res = client.get("/api/status", headers={"Host": "127.0.0.1:8765"})
        assert status_res.status_code == 200
        assert status_res.json()["app"]["name"] == "SHADOW"

        # Wrong Origin on /ws must close with 4401
        with pytest.raises(WebSocketDisconnect) as exc_info:
            with client.websocket_connect(
                "/ws",
                headers={
                    "Origin": "http://evil.example",
                    "Cookie": f"shadow_session={root_res.cookies['shadow_session']}",
                },
            ) as bad_ws:
                bad_ws.receive_text()
        assert exc_info.value.code == 4401

        # Missing cookie on /ws must close with 4401
        with pytest.raises(WebSocketDisconnect) as exc_info_no_cookie:
            with client.websocket_connect(
                "/ws", headers={"Origin": "http://127.0.0.1:8765"}
            ) as no_cookie_ws:
                no_cookie_ws.receive_text()
        assert exc_info_no_cookie.value.code == 4401

        # Valid cookie + strict Origin succeeds
        with client.websocket_connect(
            "/ws",
            headers={
                "Origin": "http://127.0.0.1:8765",
                "Cookie": f"shadow_session={root_res.cookies['shadow_session']}",
            },
        ) as ws:
            hello = json.loads(ws.receive_text())
            assert hello["type"] == "hello"

    with TestClient(
        app,
        base_url="http://127.0.0.1:8765",
        client=("192.168.1.50", 50000),
    ) as remote_client:
        remote_res = remote_client.get("/health", headers={"Host": "127.0.0.1:8765"})
        assert remote_res.status_code == 403


def test_frontend_offline_and_brand_hygiene() -> None:
    frontend = SHADOW_ROOT / "frontend"
    assert (frontend / "vendor" / "three.min.js").stat().st_size > 100_000
    assert (frontend / "fallback.html").exists()

    for path in list(frontend.rglob("*.html")) + list(frontend.rglob("*.js")) + list(frontend.rglob("*.css")):
        if path.name == "three.min.js":
            continue
        text = path.read_text(encoding="utf-8")
        assert "jarvis" not in text.lower(), f"Forbidden brand word in {path}"
        assert "https://" not in text.lower(), f"External URL found in {path}"
        assert "touchstart" not in text.lower(), f"Mobile touch handler in {path}"
