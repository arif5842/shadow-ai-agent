"""Persistent task state, idempotent checkpoints, crash recovery, and cancel cleanup."""

from __future__ import annotations

import difflib
import hashlib
import json
import shutil
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from backend.automation.pc_controller import is_reparse_or_symlink
from backend.memory.database import DEFAULT_DB_PATH, db_session, init_db
from config.config_manager import SHADOW_ROOT

TASK_STATES = frozenset(
    {
        "CREATED",
        "PLANNING",
        "RUNNING",
        "SWARM_EXECUTING",
        "PAUSED",
        "RECOVERING",
        "COMPLETED",
        "FAILED",
        "CANCELLED",
    }
)

RECOVERABLE_STATES = frozenset(
    {"PLANNING", "RUNNING", "SWARM_EXECUTING", "PAUSED", "RECOVERING"}
)


class TaskStateManager:
    """Manages SQLite task lifecycle, idempotency checkpoints, and file diffs."""

    def __init__(
        self,
        db_path: Path | None = None,
        tmp_root: Path | None = None,
    ) -> None:
        self._db_path = Path(db_path) if db_path else DEFAULT_DB_PATH
        init_db(self._db_path)
        self._tmp_root = (
            Path(tmp_root) if tmp_root else (SHADOW_ROOT / "workspace" / ".tmp")
        ).resolve(strict=False)

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat()

    def create_task(
        self,
        title: str,
        mode: str = "CHAIN",
        pending_steps: list[dict[str, Any]] | None = None,
        swarm_graph: dict[str, Any] | None = None,
        task_id: str | None = None,
    ) -> str:
        tid = task_id or str(uuid.uuid4())
        now = self._now()
        checkpoints = {"completed_idempotency_keys": [], "step_results": {}}
        with db_session(self._db_path) as conn:
            conn.execute(
                """
                INSERT INTO tasks (
                    task_id, title, state, mode, swarm_graph_json,
                    completed_steps_json, pending_steps_json, checkpoints_json,
                    error_text, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    tid,
                    title,
                    "CREATED",
                    mode,
                    json.dumps(swarm_graph) if swarm_graph is not None else None,
                    "[]",
                    json.dumps(pending_steps or []),
                    json.dumps(checkpoints),
                    None,
                    now,
                    now,
                ),
            )
        return tid

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        with db_session(self._db_path) as conn:
            row = conn.execute(
                "SELECT * FROM tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
            if row is None:
                return None
            return {
                "task_id": row["task_id"],
                "title": row["title"],
                "state": row["state"],
                "mode": row["mode"],
                "swarm_graph": json.loads(row["swarm_graph_json"])
                if row["swarm_graph_json"]
                else None,
                "completed_steps": json.loads(row["completed_steps_json"]),
                "pending_steps": json.loads(row["pending_steps_json"]),
                "checkpoints": json.loads(row["checkpoints_json"]),
                "error_text": row["error_text"],
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
            }

    def transition_state(
        self,
        task_id: str,
        new_state: str,
        error_text: str | None = None,
        mode: str | None = None,
        swarm_graph: dict[str, Any] | None = None,
        pending_steps: list[dict[str, Any]] | None = None,
    ) -> None:
        if new_state not in TASK_STATES:
            raise ValueError(f"Invalid task state: {new_state!r}")
        now = self._now()
        with db_session(self._db_path) as conn:
            cur = conn.execute(
                "SELECT mode, swarm_graph_json, pending_steps_json FROM tasks WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            if cur is None:
                raise KeyError(f"Task not found: {task_id}")
            conn.execute(
                """
                UPDATE tasks
                SET state = ?, error_text = ?, mode = ?, swarm_graph_json = ?,
                    pending_steps_json = ?, updated_at = ?
                WHERE task_id = ?
                """,
                (
                    new_state,
                    error_text,
                    mode if mode is not None else cur["mode"],
                    json.dumps(swarm_graph)
                    if swarm_graph is not None
                    else cur["swarm_graph_json"],
                    json.dumps(pending_steps)
                    if pending_steps is not None
                    else cur["pending_steps_json"],
                    now,
                    task_id,
                ),
            )

    def has_completed_idempotency_key(self, task_id: str, idempotency_key: str) -> bool:
        task = self.get_task(task_id)
        if task is None:
            return False
        keys = task["checkpoints"].get("completed_idempotency_keys", [])
        return idempotency_key in keys

    def record_step_checkpoint(
        self,
        task_id: str,
        step_id: str,
        idempotency_key: str,
        result: Any,
    ) -> None:
        """Persist completed step and idempotency key atomically inside SQLite."""
        now = self._now()
        with db_session(self._db_path) as conn:
            row = conn.execute(
                "SELECT completed_steps_json, pending_steps_json, checkpoints_json FROM tasks WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"Task not found: {task_id}")

            completed = json.loads(row["completed_steps_json"])
            pending = json.loads(row["pending_steps_json"])
            checkpoints = json.loads(row["checkpoints_json"])

            keys = checkpoints.setdefault("completed_idempotency_keys", [])
            if idempotency_key not in keys:
                keys.append(idempotency_key)
            checkpoints.setdefault("step_results", {})[step_id] = result

            if not any(s.get("step_id") == step_id for s in completed):
                completed.append({"step_id": step_id, "idempotency_key": idempotency_key})
            pending = [s for s in pending if s.get("step_id") != step_id]

            conn.execute(
                """
                UPDATE tasks
                SET completed_steps_json = ?, pending_steps_json = ?,
                    checkpoints_json = ?, updated_at = ?
                WHERE task_id = ?
                """,
                (
                    json.dumps(completed),
                    json.dumps(pending),
                    json.dumps(checkpoints),
                    now,
                    task_id,
                ),
            )

    def get_recoverable_tasks(self) -> list[dict[str, Any]]:
        """Return tasks left in active/paused states across crash/restart."""
        placeholders = ",".join("?" for _ in RECOVERABLE_STATES)
        with db_session(self._db_path) as conn:
            rows = conn.execute(
                f"SELECT task_id FROM tasks WHERE state IN ({placeholders}) ORDER BY updated_at ASC",
                tuple(sorted(RECOVERABLE_STATES)),
            ).fetchall()
        tasks: list[dict[str, Any]] = []
        for r in rows:
            t = self.get_task(str(r["task_id"]))
            if t is not None:
                tasks.append(t)
        return tasks

    def get_task_tmp_dir(self, task_id: str) -> Path:
        safe_id = "".join(ch for ch in task_id if ch.isalnum() or ch in {"-", "_"})
        if not safe_id:
            raise ValueError("Invalid task_id for tmp dir.")
        candidate = (self._tmp_root / safe_id).resolve(strict=False)
        if not candidate.is_relative_to(self._tmp_root):
            raise PermissionError("Unsafe task tmp path.")
        return candidate

    def cancel_task(self, task_id: str) -> dict[str, Any]:
        """Cancel a task and clean up partial files under workspace/.tmp/<task_id>/."""
        task = self.get_task(task_id)
        if task is None:
            raise KeyError(f"Task not found: {task_id}")

        tmp_dir = self.get_task_tmp_dir(task_id)
        cleaned_count = 0
        if tmp_dir.exists() and not is_reparse_or_symlink(tmp_dir):
            cleaned_count = sum(1 for _ in tmp_dir.rglob("*") if _.is_file())
            shutil.rmtree(tmp_dir)

        self.transition_state(task_id, "CANCELLED", error_text="Cancelled by user.")
        return {
            "ok": True,
            "task_id": task_id,
            "state": "CANCELLED",
            "completed_steps": task["completed_steps"],
            "remaining_pending_steps": task["pending_steps"],
            "cleaned_tmp_files": cleaned_count,
        }

    def record_file_diff(
        self,
        task_id: str,
        file_path: str,
        before_content: str | None,
        after_content: str | None,
    ) -> dict[str, Any]:
        """Store before/after SHA-256 and unified diff in task_file_diffs."""
        before_sha = (
            hashlib.sha256(before_content.encode("utf-8")).hexdigest()
            if before_content is not None
            else None
        )
        after_sha = (
            hashlib.sha256(after_content.encode("utf-8")).hexdigest()
            if after_content is not None
            else None
        )
        diff_blob = "".join(
            difflib.unified_diff(
                (before_content or "").splitlines(keepends=True),
                (after_content or "").splitlines(keepends=True),
                fromfile=f"a/{file_path}",
                tofile=f"b/{file_path}",
            )
        )
        now = self._now()
        with db_session(self._db_path) as conn:
            conn.execute(
                """
                INSERT INTO task_file_diffs (
                    task_id, file_path, before_sha256, after_sha256, diff_blob, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (task_id, file_path, before_sha, after_sha, diff_blob, now),
            )
        return {
            "task_id": task_id,
            "file_path": file_path,
            "before_sha256": before_sha,
            "after_sha256": after_sha,
            "diff_blob": diff_blob,
        }

    def get_file_diffs(self, task_id: str) -> list[dict[str, Any]]:
        with db_session(self._db_path) as conn:
            rows = conn.execute(
                "SELECT * FROM task_file_diffs WHERE task_id = ? ORDER BY id ASC",
                (task_id,),
            ).fetchall()
            return [dict(r) for r in rows]
