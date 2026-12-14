"""Optional offline-first Supabase memory & chat archive sync for SHADOW."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx

from backend.memory.database import DEFAULT_DB_PATH, db_session, init_db
from backend.memory.memory_manager import _contains_secret
from backend.recovery.logger import get_logger

logger = get_logger("shadow.supabase_sync")

DEFAULT_SUPABASE_URL = "https://aywymkngqlysjjajjxhm.supabase.co"
KEYRING_API_SERVICE = "SHADOW_API_KEYS"
KEYRING_SUPABASE_USER = "supabase_service_key"


def get_supabase_key_from_cred_manager() -> str | None:
    """Read Supabase secret/service key strictly from Windows Credential Manager."""
    try:
        import keyring

        val = keyring.get_password(KEYRING_API_SERVICE, KEYRING_SUPABASE_USER)
        return val.strip() if val and val.strip() else None
    except Exception:
        return None


class SupabaseMemorySync:
    """Syncs non-secret SQLite memory/chat tables to Supabase Postgres when online."""

    def __init__(
        self,
        supabase_url: str = DEFAULT_SUPABASE_URL,
        service_key: str | None = None,
        db_path: Path | None = None,
        timeout_s: float = 15.0,
    ) -> None:
        self.supabase_url = (supabase_url or DEFAULT_SUPABASE_URL).rstrip("/")
        self._service_key = service_key
        self._db_path = Path(db_path) if db_path else DEFAULT_DB_PATH
        self.timeout_s = timeout_s
        init_db(self._db_path)

    def _resolve_key(self) -> str | None:
        if self._service_key is not None:
            return self._service_key.strip() or None
        return get_supabase_key_from_cred_manager()

    def is_configured(self) -> bool:
        return bool(self.supabase_url and self._resolve_key())

    def _headers(self, key: str) -> dict[str, str]:
        return {
            "apikey": key,
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "Prefer": "resolution=merge-duplicates,return=minimal",
        }

    def collect_non_secret_snapshot(self) -> dict[str, list[dict[str, Any]]]:
        """Collect sanitized local memory/chat rows (secrets never leave machine)."""
        with db_session(self._db_path) as conn:
            conv_rows = [
                {
                    "local_id": int(r["id"]),
                    "session_id": str(r["session_id"]),
                    "role": str(r["role"]),
                    "content": str(r["content"]),
                    "tokens": int(r["tokens"]),
                    "created_at": str(r["created_at"]),
                }
                for r in conn.execute(
                    "SELECT id, session_id, role, content, tokens, created_at FROM conversations ORDER BY id ASC"
                ).fetchall()
                if not _contains_secret(str(r["content"]))
            ]
            sum_rows = [
                {
                    "local_id": int(r["id"]),
                    "session_id": str(r["session_id"]),
                    "summary_text": str(r["summary_text"]),
                    "turn_start": r["turn_start"],
                    "turn_end": r["turn_end"],
                    "created_at": str(r["created_at"]),
                }
                for r in conn.execute(
                    "SELECT id, session_id, summary_text, turn_start, turn_end, created_at FROM summaries ORDER BY id ASC"
                ).fetchall()
                if not _contains_secret(str(r["summary_text"]))
            ]
            pref_rows = [
                {
                    "key": str(r["key"]),
                    "value": str(r["value"]),
                    "updated_at": str(r["updated_at"]),
                }
                for r in conn.execute(
                    "SELECT key, value, updated_at FROM user_prefs"
                ).fetchall()
                if not _contains_secret(str(r["value"]))
            ]
            ctx_rows = [
                {
                    "key": str(r["key"]),
                    "value": str(r["value"]),
                    "updated_at": str(r["updated_at"]),
                }
                for r in conn.execute(
                    "SELECT key, value, updated_at FROM project_context"
                ).fetchall()
                if not _contains_secret(str(r["value"]))
            ]
        return {
            "shadow_conversations": conv_rows,
            "shadow_summaries": sum_rows,
            "shadow_user_prefs": pref_rows,
            "shadow_project_context": ctx_rows,
        }

    def prune_local_archived_turns(self, session_id: str = "default", keep_recent: int = 20) -> int:
        """Delete older local conversation turns already synced to cloud, keeping recent turns."""
        keep = max(5, int(keep_recent))
        with db_session(self._db_path) as conn:
            rows = conn.execute(
                "SELECT id FROM conversations WHERE session_id = ? ORDER BY id ASC",
                (session_id,),
            ).fetchall()
            if len(rows) <= keep:
                return 0
            to_delete = [int(r["id"]) for r in rows[:-keep]]
            placeholders = ",".join("?" for _ in to_delete)
            conn.execute(
                f"DELETE FROM conversations WHERE id IN ({placeholders})",
                tuple(to_delete),
            )
            return len(to_delete)

    async def sync_to_cloud(
        self,
        *,
        mode: str = "AUTOMATIC",
        prune_local_after_sync: bool = False,
        keep_recent: int = 20,
        client: httpx.AsyncClient | None = None,
    ) -> dict[str, Any]:
        """Push non-secret memory & chat snapshot to Supabase PostgREST."""
        if mode.upper() == "OFFLINE":
            return {
                "ok": False,
                "skipped": True,
                "reason": "OFFLINE mode active — local SQLite kept.",
            }
        key = self._resolve_key()
        if not key:
            return {
                "ok": False,
                "skipped": True,
                "reason": "Supabase service key not stored in Windows Credential Manager.",
            }

        snapshot = self.collect_non_secret_snapshot()
        conflict_cols = {
            "shadow_conversations": "session_id,local_id",
            "shadow_summaries": "session_id,local_id",
            "shadow_user_prefs": "key",
            "shadow_project_context": "key",
        }
        synced_counts: dict[str, int] = {}

        async def _push(http_client: httpx.AsyncClient) -> None:
            for table, rows in snapshot.items():
                if not rows:
                    synced_counts[table] = 0
                    continue
                url = f"{self.supabase_url}/rest/v1/{table}?on_conflict={conflict_cols[table]}"
                resp = await http_client.post(url, headers=self._headers(key), json=rows)
                if resp.status_code not in (200, 201, 204):
                    raise RuntimeError(f"Supabase {table} upsert HTTP {resp.status_code}")
                synced_counts[table] = len(rows)

        try:
            if client is not None:
                await _push(client)
            else:
                async with httpx.AsyncClient(timeout=self.timeout_s) as own_client:
                    await _push(own_client)
        except Exception as exc:
            logger.warning("Supabase memory sync failed: %s", exc)
            return {"ok": False, "skipped": False, "error": str(exc)}

        pruned = 0
        if prune_local_after_sync:
            pruned = self.prune_local_archived_turns(keep_recent=keep_recent)

        return {
            "ok": True,
            "skipped": False,
            "synced": synced_counts,
            "pruned_local_turns": pruned,
        }
