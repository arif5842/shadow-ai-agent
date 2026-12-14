"""Unit tests for Supabase memory & chat archive sync (offline-safe, zero secrets)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import httpx

from backend.memory.database import db_session, init_db
from backend.memory.memory_manager import MemoryManager
from backend.memory.supabase_sync import SupabaseMemorySync


def test_supabase_sync_offline_skip_secret_filter_and_prune(tmp_path: Path) -> None:
    db_path = tmp_path / "sync_test.db"
    init_db(db_path)
    mm = MemoryManager(db_path=db_path)

    for i in range(25):
        mm.add_turn("default", "user" if i % 2 == 0 else "assistant", f"Turn {i} hello Boss")
    mm.set_pref("theme", "amber")
    mm.set_project_context("stack", "fastapi-sqlite")

    # Simulate a leaked secret inserted directly into DB — sync must filter it out
    with db_session(db_path) as conn:
        conn.execute(
            "INSERT INTO conversations (session_id, role, content, tokens, created_at) VALUES (?, ?, ?, ?, ?)",
            ("default", "user", "AIza" + ("X" * 35), 10, "2026-12-14T00:00:00Z"),
        )

    syncer = SupabaseMemorySync(
        supabase_url="https://aywymkngqlysjjajjxhm.supabase.co",
        service_key="sb_secret_test_key",
        db_path=db_path,
    )

    snap = syncer.collect_non_secret_snapshot()
    assert len(snap["shadow_conversations"]) == 25
    assert all("AIza" not in r["content"] for r in snap["shadow_conversations"])

    offline_res = asyncio.run(syncer.sync_to_cloud(mode="OFFLINE"))
    assert offline_res["skipped"] is True

    posted: list[tuple[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        posted.append((str(request.url), request.content.decode("utf-8")))
        return httpx.Response(201)

    async def _run_online() -> dict[str, Any]:
        transport = httpx.MockTransport(_handler)
        async with httpx.AsyncClient(transport=transport) as client:
            return await syncer.sync_to_cloud(
                mode="AUTOMATIC",
                prune_local_after_sync=True,
                keep_recent=10,
                client=client,
            )

    res = asyncio.run(_run_online())
    assert res["ok"] is True
    assert res["synced"]["shadow_conversations"] == 25
    assert res["synced"]["shadow_user_prefs"] == 1
    assert res["synced"]["shadow_project_context"] == 1
    assert res["pruned_local_turns"] == 16  # 26 total rows - 10 kept
    assert len(mm.get_turns("default", limit=50)) == 10
    assert len(posted) == 3
