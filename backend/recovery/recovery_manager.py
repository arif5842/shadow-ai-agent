"""Runtime self-healing and Level 2 proactive bug alerting for SHADOW."""

from __future__ import annotations

import asyncio
import sqlite3
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

from backend.memory.database import DEFAULT_DB_PATH, get_db
from backend.recovery.logger import get_logger, redact_secrets

logger = get_logger("shadow.recovery")

SleepAsyncFn = Callable[[float], Awaitable[None]]


@dataclass
class BugProposal:
    """Suggested fix awaiting explicit Level 3 approval (never applied silently)."""

    proposal_id: str
    module: str
    summary: str
    diff_preview: str
    proposed_files: dict[str, str] = field(default_factory=dict)
    alert_message: str = ""
    status: str = "pending"  # pending | approved | rejected


class RecoveryManager:
    """Handles transient runtime recovery and proactive bug alerts without silent edits."""

    def __init__(
        self,
        db_path: Path | None = None,
        exception_threshold: int = 3,
        sleep_fn: SleepAsyncFn | None = None,
    ) -> None:
        self._db_path = Path(db_path) if db_path else DEFAULT_DB_PATH
        self._threshold = max(2, int(exception_threshold))
        self._sleep: SleepAsyncFn = sleep_fn or asyncio.sleep
        self._exception_counts: dict[str, int] = {}
        self.proposals: dict[str, BugProposal] = {}
        self.ws_reconnect_count: int = 0

    async def retry_with_backoff(
        self,
        op_name: str,
        fn: Callable[[], Awaitable[Any]],
        max_attempts: int = 3,
        base_delay: float = 0.5,
        cap_delay: float = 10.0,
    ) -> Any:
        """Retry transient runtime failures (timeouts, DB locks) with exponential backoff."""
        last_exc: Exception | None = None
        for attempt in range(max_attempts):
            try:
                return await fn()
            except (sqlite3.OperationalError, TimeoutError, asyncio.TimeoutError, OSError) as exc:
                last_exc = exc
                logger.warning(
                    "Transient error in %s (attempt %d/%d): %s",
                    op_name,
                    attempt + 1,
                    max_attempts,
                    redact_secrets(str(exc)),
                )
                if attempt < max_attempts - 1:
                    delay = min(cap_delay, base_delay * (2 ** attempt))
                    await self._sleep(delay)
            except Exception as exc:
                self.record_exception(op_name, exc)
                raise
        assert last_exc is not None
        self.record_exception(op_name, last_exc)
        raise last_exc

    def recover_db_connection(self) -> sqlite3.Connection:
        """Recreate a fresh WAL SQLite connection via database.get_db()."""
        conn = get_db(self._db_path)
        conn.execute("SELECT 1").fetchone()
        return conn

    def record_ws_drop(self) -> int:
        self.ws_reconnect_count += 1
        logger.info("WebSocket drop recorded; reconnect count=%d", self.ws_reconnect_count)
        return self.ws_reconnect_count

    def record_exception(
        self,
        module: str,
        exc: Exception,
        suggested_diff: str = "",
        proposed_files: dict[str, str] | None = None,
    ) -> BugProposal | None:
        """Track repeated exceptions per module; emit Hinglish Level 2 bug alert at threshold."""
        mod = module.strip() or "unknown"
        count = self._exception_counts.get(mod, 0) + 1
        self._exception_counts[mod] = count
        safe_err = redact_secrets(f"{type(exc).__name__}: {exc}")
        logger.error("Module %s exception #%d: %s", mod, count, safe_err)

        if count < self._threshold:
            return None

        self._exception_counts[mod] = 0
        pid = str(uuid.uuid4())
        alert = (
            f"Boss, mere {mod} mein ek bug detect hua hai: {safe_err}. "
            "Kya main safe backup lekar fix karoon?"
        )
        proposal = BugProposal(
            proposal_id=pid,
            module=mod,
            summary=safe_err,
            diff_preview=suggested_diff or f"# Proposed fix required in {mod}: {safe_err}",
            proposed_files=dict(proposed_files or {}),
            alert_message=alert,
            status="pending",
        )
        self.proposals[pid] = proposal
        return proposal

    def list_proposals(self) -> list[dict[str, Any]]:
        return [
            {
                "proposal_id": p.proposal_id,
                "module": p.module,
                "summary": p.summary,
                "diff_preview": p.diff_preview,
                "proposed_files": list(p.proposed_files.keys()),
                "alert_message": p.alert_message,
                "status": p.status,
            }
            for p in self.proposals.values()
        ]

    def reject_proposal(self, proposal_id: str) -> dict[str, Any]:
        p = self.proposals.get(proposal_id)
        if p is None:
            raise KeyError(f"Unknown proposal_id: {proposal_id}")
        p.status = "rejected"
        return {"ok": True, "proposal_id": proposal_id, "status": "rejected"}
