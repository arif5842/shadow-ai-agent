"""SQLite persistent memory manager with auto-summarization and safe purge."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from backend.memory.database import DEFAULT_DB_PATH, db_session, init_db
from backend.recovery.logger import SECRET_PATTERNS

MEMORY_CLEAR_PHRASES = (
    "shadow, meri memory clear karo",
    "meri memory clear karo",
    "clear my memory",
)

_SENSITIVE_PREF_KEY_RE = re.compile(
    r"(?:api[_-]?key|password|passwd|secret|token|credential|private[_-]?key)",
    re.IGNORECASE,
)


def _contains_secret(value: str) -> bool:
    return any(pat.search(value) for pat in SECRET_PATTERNS)


class MemoryManager:
    """Manages conversations, summaries, user_prefs, and project_context."""

    def __init__(self, db_path: Path | None = None) -> None:
        self._db_path = Path(db_path) if db_path else DEFAULT_DB_PATH
        init_db(self._db_path)

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat()

    @staticmethod
    def estimate_tokens(text: str) -> int:
        return max(1, len(text.split()) + len(text) // 4) // 2

    def add_turn(
        self,
        session_id: str,
        role: str,
        content: str,
        tokens: int | None = None,
    ) -> int:
        """Persist a conversation turn, rejecting secrets/API keys."""
        if _contains_secret(content):
            raise ValueError("Refusing to persist API keys or secrets in memory DB.")
        tok = int(tokens) if tokens is not None else self.estimate_tokens(content)
        now = self._now()
        with db_session(self._db_path) as conn:
            cur = conn.execute(
                """
                INSERT INTO conversations (session_id, role, content, tokens, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (session_id, role, content, tok, now),
            )
            return int(cur.lastrowid)

    def get_turns(self, session_id: str, limit: int = 50) -> list[dict[str, Any]]:
        with db_session(self._db_path) as conn:
            rows = conn.execute(
                """
                SELECT id, session_id, role, content, tokens, created_at
                FROM conversations
                WHERE session_id = ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (session_id, limit),
            ).fetchall()
        return [dict(r) for r in reversed(rows)]

    def get_summaries(self, session_id: str) -> list[dict[str, Any]]:
        with db_session(self._db_path) as conn:
            rows = conn.execute(
                """
                SELECT id, session_id, summary_text, turn_start, turn_end, created_at
                FROM summaries
                WHERE session_id = ?
                ORDER BY id ASC
                """,
                (session_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def maybe_summarize(
        self,
        session_id: str,
        summarizer_fn: Callable[[list[dict[str, Any]]], str] | None = None,
        turn_threshold: int = 20,
        token_threshold: int = 4000,
        keep_raw_turns: int = 10,
    ) -> dict[str, Any] | None:
        """Auto-summarize older turns when >=20 turns or >=4000 tokens, keeping last 10."""
        with db_session(self._db_path) as conn:
            rows = conn.execute(
                """
                SELECT id, role, content, tokens
                FROM conversations
                WHERE session_id = ?
                ORDER BY id ASC
                """,
                (session_id,),
            ).fetchall()
            turns = [dict(r) for r in rows]
            total_tokens = sum(int(t["tokens"]) for t in turns)
            if len(turns) < turn_threshold and total_tokens < token_threshold:
                return None
            if len(turns) <= keep_raw_turns:
                return None

            to_summarize = turns[:-keep_raw_turns]
            if summarizer_fn is not None:
                summary_text = summarizer_fn(to_summarize).strip()
            else:
                snippets = [
                    f"{t['role']}: {str(t['content'])[:120]}" for t in to_summarize[-8:]
                ]
                summary_text = " | ".join(snippets)

            turn_start = int(to_summarize[0]["id"])
            turn_end = int(to_summarize[-1]["id"])
            now = self._now()
            conn.execute(
                """
                INSERT INTO summaries (
                    session_id, summary_text, turn_start, turn_end, created_at
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (session_id, summary_text, turn_start, turn_end, now),
            )
            ids_to_delete = [int(t["id"]) for t in to_summarize]
            placeholders = ",".join("?" for _ in ids_to_delete)
            conn.execute(
                f"DELETE FROM conversations WHERE id IN ({placeholders})",
                tuple(ids_to_delete),
            )
            return {
                "summarized_count": len(to_summarize),
                "kept_raw_count": keep_raw_turns,
                "turn_start": turn_start,
                "turn_end": turn_end,
            }

    def set_pref(self, key: str, value: str) -> None:
        if _SENSITIVE_PREF_KEY_RE.search(key) or _contains_secret(value):
            raise ValueError("Refusing to store secrets or API keys in user_prefs.")
        with db_session(self._db_path) as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO user_prefs (key, value, updated_at)
                VALUES (?, ?, ?)
                """,
                (key, value, self._now()),
            )

    def get_pref(self, key: str, default: str | None = None) -> str | None:
        with db_session(self._db_path) as conn:
            row = conn.execute(
                "SELECT value FROM user_prefs WHERE key = ?", (key,)
            ).fetchone()
            return str(row["value"]) if row else default

    def set_project_context(self, key: str, value: str) -> None:
        if _SENSITIVE_PREF_KEY_RE.search(key) or _contains_secret(value):
            raise ValueError("Refusing to store secrets in project_context.")
        with db_session(self._db_path) as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO project_context (key, value, updated_at)
                VALUES (?, ?, ?)
                """,
                (key, value, self._now()),
            )

    def get_project_context(self, key: str, default: str | None = None) -> str | None:
        with db_session(self._db_path) as conn:
            row = conn.execute(
                "SELECT value FROM project_context WHERE key = ?", (key,)
            ).fetchone()
            return str(row["value"]) if row else default

    def purge_all_memory(self) -> dict[str, int]:
        """Wipe all user memory tables; ledger_blocks is exempt by design."""
        counts: dict[str, int] = {}
        with db_session(self._db_path) as conn:
            for table in ("conversations", "summaries", "user_prefs", "project_context"):
                cnt = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                conn.execute(f"DELETE FROM {table}")
                counts[table] = int(cnt)
        return counts
