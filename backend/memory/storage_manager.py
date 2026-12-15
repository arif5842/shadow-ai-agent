"""Section 23 Storage & Retention Management (never fill the PC)."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import psutil

from backend.automation.pc_controller import is_reparse_or_symlink
from backend.memory.database import DEFAULT_DB_PATH, db_session, init_db
from backend.recovery.logger import get_logger
from backend.security.security_ledger import PROTECTED_FILES
from config.config_manager import SHADOW_ROOT

logger = get_logger("shadow.storage")

BYTES_PER_MB = 1024 * 1024
BYTES_PER_GB = 1024 * 1024 * 1024

MAX_TASK_DISK_WRITE_MB = 500.0
DEFAULT_TOTAL_CAP_BYTES = 5 * BYTES_PER_GB
DEFAULT_CONVERSATIONS_DB_CAP_BYTES = 500 * BYTES_PER_MB
DEFAULT_TASKS_DIFFS_CAP_BYTES = 500 * BYTES_PER_MB
DEFAULT_RESPONSE_CACHE_CAP_BYTES = 100 * BYTES_PER_MB
DEFAULT_AUTOSAVE_CAP_BYTES = 200 * BYTES_PER_MB
DEFAULT_SCREENSHOTS_CAP_BYTES = 200 * BYTES_PER_MB
DEFAULT_MAX_SKILL_BYTES = 1 * BYTES_PER_GB

DEFAULT_KEEP_PRE_PROMOTE = 5
DEFAULT_KEEP_AUTOSAVE = 3
WARN_RATIO = 0.80
BLOCK_RATIO = 1.00
DAILY_INTERVAL_SECONDS = 86400

CONFIRM_WIPE_PHRASE = "CONFIRM WIPE"

ACTIVE_TASK_STATES: tuple[str, ...] = (
    "PENDING",
    "RUNNING",
    "PAUSED",
    "AWAITING_CONFIRM",
    "CONFLICT_PAUSED",
)

NON_ESSENTIAL_WRITE_KINDS = frozenset(
    {"cache", "response_cache", "screenshots", "screenshot", "temp", "tmp"}
)
ESSENTIAL_WRITE_KINDS = frozenset(
    {"ledger", "active_task", "security", "db_core", "task_state"}
)


def get_storage_caps(config_manager: Any | None = None) -> dict[str, Any]:
    """Return configured storage caps with safe Section 23.2 defaults."""
    cfg = config_manager.get("storage", {}) if config_manager is not None else {}
    cfg = cfg if isinstance(cfg, dict) else {}
    total_gb = float(cfg.get("total_cap_gb", 5.0))
    return {
        "total_cap_bytes": int(max(1, total_gb * BYTES_PER_GB)),
        "max_task_disk_mb": float(cfg.get("max_task_disk_mb", MAX_TASK_DISK_WRITE_MB)),
        "conversations_cap_bytes": int(cfg.get("conversations_cap_mb", 500) * BYTES_PER_MB),
        "tasks_diffs_cap_bytes": int(cfg.get("tasks_diffs_cap_mb", 500) * BYTES_PER_MB),
        "response_cache_cap_bytes": int(cfg.get("response_cache_cap_mb", 100) * BYTES_PER_MB),
        "autosave_cap_bytes": int(cfg.get("autosave_cap_mb", 200) * BYTES_PER_MB),
        "screenshots_cap_bytes": int(cfg.get("screenshots_cap_mb", 200) * BYTES_PER_MB),
        "skill_cap_bytes": int(cfg.get("skill_cap_mb", 1024) * BYTES_PER_MB),
        "keep_pre_promote": int(cfg.get("keep_pre_promote", DEFAULT_KEEP_PRE_PROMOTE)),
        "keep_autosave": int(cfg.get("keep_autosave", DEFAULT_KEEP_AUTOSAVE)),
    }


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _walk_size_bytes(directory: Path) -> int:
    """Sum file sizes in a directory safely via os.path.getsize without following symlinks."""
    if not directory.exists() or not directory.is_dir() or is_reparse_or_symlink(directory):
        return 0
    total = 0
    for root, dirs, files in os.walk(directory, followlinks=False):
        dirs[:] = [d for d in dirs if not is_reparse_or_symlink(Path(root) / d)]
        for fname in files:
            fpath = Path(root) / fname
            if is_reparse_or_symlink(fpath):
                continue
            try:
                total += os.path.getsize(fpath)
            except OSError:
                continue
    return total


def _default_ollama_cache_dir() -> Path:
    env_dir = os.environ.get("OLLAMA_MODELS", "").strip()
    if env_dir:
        return Path(env_dir)
    return Path.home() / ".ollama" / "models"


def _human_size(num_bytes: int) -> str:
    if num_bytes >= BYTES_PER_GB:
        return f"{num_bytes / BYTES_PER_GB:.2f} GB"
    if num_bytes >= BYTES_PER_MB:
        return f"{num_bytes / BYTES_PER_MB:.1f} MB"
    if num_bytes >= 1024:
        return f"{num_bytes / 1024:.1f} KB"
    return f"{num_bytes} B"


class StorageManager:
    """Monitors SHADOW disk footprint, enforces hard caps, and runs safe retention jobs."""

    def __init__(
        self,
        shadow_root: Path | None = None,
        db_path: Path | None = None,
        config_manager: Any | None = None,
        ledger: Any | None = None,
        ollama_cache_dir: Path | None = None,
        total_cap_bytes: int | None = None,
    ) -> None:
        self.root = (Path(shadow_root) if shadow_root else SHADOW_ROOT).resolve(strict=False)
        self.db_path = (
            Path(db_path) if db_path else (self.root / "database" / "shadow.db")
        )
        if db_path is None and shadow_root is None:
            self.db_path = DEFAULT_DB_PATH
        self.config_manager = config_manager
        self.ledger = ledger
        self.ollama_cache_dir = Path(ollama_cache_dir) if ollama_cache_dir else _default_ollama_cache_dir()
        caps = get_storage_caps(config_manager)
        self.caps = caps
        if total_cap_bytes is not None:
            self.caps["total_cap_bytes"] = int(max(1, total_cap_bytes))

        self._scheduler_task: asyncio.Task[None] | None = None
        self._daily_run_count: int = 0
        self._warn_logged_full: bool = False
        self._lock = threading.Lock()
        init_db(self.db_path)

    def _protected_paths_resolved(self) -> set[Path]:
        return {(self.root / rel).resolve(strict=False) for rel in PROTECTED_FILES}

    def _safe_delete_file(self, target: Path) -> int:
        resolved = target.resolve(strict=False)
        if not resolved.is_relative_to(self.root):
            raise PermissionError(f"Refusing to delete file outside SHADOW root: {resolved}")
        if resolved in self._protected_paths_resolved():
            raise PermissionError(f"Refusing to delete protected file: {resolved}")
        if is_reparse_or_symlink(resolved) or not resolved.exists() or not resolved.is_file():
            return 0
        size = os.path.getsize(resolved)
        resolved.unlink(missing_ok=True)
        return size

    def _safe_delete_dir(self, target: Path) -> tuple[int, int]:
        resolved = target.resolve(strict=False)
        if not resolved.is_relative_to(self.root) or resolved == self.root:
            raise PermissionError(f"Refusing to delete directory outside SHADOW root: {resolved}")
        for prot in self._protected_paths_resolved():
            if prot == resolved or prot.is_relative_to(resolved):
                raise PermissionError(f"Directory contains protected file: {prot}")
        if is_reparse_or_symlink(resolved) or not resolved.exists() or not resolved.is_dir():
            return 0, 0
        freed = 0
        files_removed = 0
        for root, dirs, files in os.walk(resolved, followlinks=False):
            for f in files:
                fp = Path(root) / f
                try:
                    freed += os.path.getsize(fp)
                except OSError:
                    pass
                files_removed += 1
        shutil.rmtree(resolved, ignore_errors=False)
        return freed, max(1, files_removed)

    def _measure_response_cache_bytes(self) -> int:
        try:
            with db_session(self.db_path) as conn:
                row = conn.execute(
                    "SELECT COALESCE(SUM(LENGTH(cache_key) + LENGTH(response_text)), 0) AS sz "
                    "FROM response_cache"
                ).fetchone()
                return int(row["sz"] if row else 0)
        except Exception:
            return 0

    def _log_cleanup(self, job_name: str, freed_bytes: int, items_removed: int) -> None:
        now = _utc_now().isoformat()
        with db_session(self.db_path) as conn:
            conn.execute(
                """
                INSERT INTO cleanup_log (ran_at, job_name, freed_bytes, items_removed)
                VALUES (?, ?, ?, ?)
                """,
                (now, job_name, int(max(0, freed_bytes)), int(max(0, items_removed))),
            )

    def _emit_ledger_storage_event(self, event_type: str, metadata: dict[str, Any]) -> None:
        if self.ledger is None:
            return
        try:
            if hasattr(self.ledger, "log_storage_event"):
                self.ledger.log_storage_event(event_type, "storage_manager.py", metadata)
            elif hasattr(self.ledger, "log_event"):
                self.ledger.log_event(event_type, "storage_manager.py", metadata)
        except Exception as exc:
            logger.warning("Failed to append %s to ledger: %s", event_type, exc)

    def measure_usage(self, record_metric: bool = True) -> dict[str, Any]:
        """Measure SHADOW footprint across categories via os.path.getsize + psutil.disk_usage."""
        db_dir = self.root / "database"
        logs_dir = self.root / "logs"
        backups_dir = self.root / "backups"
        skills_dir = self.root / "workspace" / "skills"
        screenshots_dir = self.root / "workspace" / "screenshots"
        temp_dir = self.root / "workspace" / ".tmp"
        fs_cache_dir = self.root / "workspace" / ".cache"

        db_bytes = _walk_size_bytes(db_dir)
        # Fallback if a custom db_path outside shadow_root/database is used in tests
        if self.db_path.exists() and not self.db_path.resolve(strict=False).is_relative_to(db_dir.resolve(strict=False)):
            try:
                db_bytes += os.path.getsize(self.db_path)
            except OSError:
                pass

        cache_bytes = self._measure_response_cache_bytes() + _walk_size_bytes(fs_cache_dir)
        by_category: dict[str, int] = {
            "db": db_bytes,
            "logs": _walk_size_bytes(logs_dir),
            "backups": _walk_size_bytes(backups_dir),
            "skills": _walk_size_bytes(skills_dir),
            "screenshots": _walk_size_bytes(screenshots_dir),
            "temp": _walk_size_bytes(temp_dir),
            "cache": cache_bytes,
        }
        # Avoid double-counting SQLite response_cache rows inside total SHADOW footprint if inside db_dir
        total_bytes = sum(by_category[k] for k in ("db", "logs", "backups", "skills", "screenshots", "temp")) + _walk_size_bytes(fs_cache_dir)

        ollama_cache_bytes = _walk_size_bytes(self.ollama_cache_dir)
        cap_bytes = int(self.caps["total_cap_bytes"])
        ratio = (total_bytes / cap_bytes) if cap_bytes > 0 else 0.0
        disk = psutil.disk_usage(str(self.root if self.root.exists() else SHADOW_ROOT))

        if record_metric:
            now = _utc_now().isoformat()
            try:
                with db_session(self.db_path) as conn:
                    conn.execute(
                        """
                        INSERT INTO storage_metrics (sampled_at, total_bytes, by_category_json)
                        VALUES (?, ?, ?)
                        """,
                        (now, int(total_bytes), json.dumps(by_category, sort_keys=True)),
                    )
            except Exception as exc:
                logger.warning("Failed to record storage_metrics row: %s", exc)

        return {
            "sampled_at": _utc_now().isoformat(),
            "total_bytes": int(total_bytes),
            "total_human": _human_size(int(total_bytes)),
            "total_cap_bytes": cap_bytes,
            "total_cap_human": _human_size(cap_bytes),
            "usage_ratio": round(ratio, 4),
            "usage_percent": round(ratio * 100.0, 2),
            "warn": ratio >= WARN_RATIO,
            "blocked_non_essential": ratio >= BLOCK_RATIO,
            "by_category": by_category,
            "by_category_human": {k: _human_size(v) for k, v in by_category.items()},
            "ollama_cache_bytes": ollama_cache_bytes,
            "ollama_cache_human": _human_size(ollama_cache_bytes),
            "disk": {
                "total_bytes": int(disk.total),
                "used_bytes": int(disk.used),
                "free_bytes": int(disk.free),
                "percent": float(disk.percent),
            },
        }

    def enforce_caps(self, snapshot: dict[str, Any] | None = None) -> dict[str, Any]:
        """Evaluate 80% warn and 100% hard-stop thresholds, logging STORAGE_FULL_WARN at >=100%."""
        snap = snapshot or self.measure_usage(record_metric=False)
        total_bytes = int(snap["total_bytes"])
        cap_bytes = int(snap["total_cap_bytes"])
        ratio = (total_bytes / cap_bytes) if cap_bytes > 0 else 0.0
        warn = ratio >= WARN_RATIO
        blocked = ratio >= BLOCK_RATIO

        warning_message: str | None = None
        if blocked:
            warning_message = (
                f"Boss, SHADOW ka storage {_human_size(total_bytes)} (100% cap) par pahunch gaya hai. "
                "Non-essential writes block kiye gaye hain — cleanup chalao!"
            )
            if not self._warn_logged_full:
                self._warn_logged_full = True
                self._emit_ledger_storage_event(
                    "STORAGE_FULL_WARN",
                    {
                        "total_bytes": total_bytes,
                        "total_cap_bytes": cap_bytes,
                        "usage_percent": round(ratio * 100.0, 2),
                    },
                )
        elif warn:
            self._warn_logged_full = False
            warning_message = (
                f"Boss, SHADOW ka storage {_human_size(total_bytes)} tak pahunch gaya hai. Cleanup chalao?"
            )
        else:
            self._warn_logged_full = False

        return {
            "warn": warn,
            "blocked_non_essential": blocked,
            "total_bytes": total_bytes,
            "total_cap_bytes": cap_bytes,
            "usage_percent": round(ratio * 100.0, 2),
            "warning_message": warning_message,
        }

    def is_write_allowed(self, write_kind: str) -> tuple[bool, str]:
        """Allow essential paths always; block non-essential paths when usage >= 100% cap."""
        kind = str(write_kind or "").strip().lower()
        cap_state = self.enforce_caps()
        if kind in ESSENTIAL_WRITE_KINDS:
            return True, "Essential write permitted (ledger/active task state preserved)."
        if cap_state["blocked_non_essential"] and kind in NON_ESSENTIAL_WRITE_KINDS:
            return False, (
                f"Non-essential write '{kind}' blocked: SHADOW storage at "
                f"{cap_state['usage_percent']}% (>= 100% cap)."
            )
        if cap_state["blocked_non_essential"]:
            return False, f"Write '{kind}' blocked: SHADOW storage >= 100% cap."
        return True, "Within storage cap."

    def check_skill_size_within_cap(self, skill_dir: Path) -> tuple[bool, int]:
        """Enforce Section 23.2: 1 GB hard cap per installed skill directory/venv."""
        size = _walk_size_bytes(Path(skill_dir))
        cap = int(self.caps["skill_cap_bytes"])
        return size <= cap, size

    def _active_task_ids(self) -> set[str]:
        placeholders = ",".join("?" for _ in ACTIVE_TASK_STATES)
        with db_session(self.db_path) as conn:
            rows = conn.execute(
                f"SELECT task_id FROM tasks WHERE state IN ({placeholders})",
                ACTIVE_TASK_STATES,
            ).fetchall()
            return {str(r["task_id"]) for r in rows}

    def prune_old_conversations(
        self,
        *,
        raw_days: int = 30,
        summary_days: int = 90,
        min_summaries_keep: int = 1000,
    ) -> dict[str, Any]:
        """Prune raw turns >30d (keep summaries) and summaries >90d beyond top 1000."""
        now = _utc_now()
        raw_cutoff = (now - timedelta(days=raw_days)).isoformat()
        sum_cutoff = (now - timedelta(days=summary_days)).isoformat()
        removed = 0
        freed = 0

        with db_session(self.db_path) as conn:
            old_rows = conn.execute(
                "SELECT id, LENGTH(content) AS sz FROM conversations WHERE created_at < ?",
                (raw_cutoff,),
            ).fetchall()
            if old_rows:
                freed += sum(int(r["sz"] or 0) for r in old_rows)
                cur = conn.execute(
                    "DELETE FROM conversations WHERE created_at < ?",
                    (raw_cutoff,),
                )
                removed += int(cur.rowcount or 0)

            # Enforce conversations 500 MB soft DB row limit by trimming oldest raw turns
            conv_cap = int(self.caps["conversations_cap_bytes"])
            total_conv_row = conn.execute(
                "SELECT COALESCE(SUM(LENGTH(content)), 0) AS sz FROM conversations"
            ).fetchone()
            total_conv_sz = int(total_conv_row["sz"] if total_conv_row else 0)
            while total_conv_sz > conv_cap:
                oldest = conn.execute(
                    "SELECT id, LENGTH(content) AS sz FROM conversations ORDER BY created_at ASC, id ASC LIMIT 100"
                ).fetchall()
                if not oldest:
                    break
                ids = [int(r["id"]) for r in oldest]
                chunk_sz = sum(int(r["sz"] or 0) for r in oldest)
                placeholders = ",".join("?" for _ in ids)
                conn.execute(f"DELETE FROM conversations WHERE id IN ({placeholders})", ids)
                removed += len(ids)
                freed += chunk_sz
                total_conv_sz -= chunk_sz

            # Summaries: keep last 90 days OR top 1000 most recent/referenced, whichever is larger
            total_sum_cnt = int(
                conn.execute("SELECT COUNT(*) AS cnt FROM summaries").fetchone()["cnt"]
            )
            if total_sum_cnt > min_summaries_keep:
                top_keep_ids = {
                    int(r["id"])
                    for r in conn.execute(
                        "SELECT id FROM summaries ORDER BY id DESC LIMIT ?",
                        (min_summaries_keep,),
                    ).fetchall()
                }
                stale_sum = conn.execute(
                    "SELECT id, LENGTH(summary_text) AS sz FROM summaries WHERE created_at < ?",
                    (sum_cutoff,),
                ).fetchall()
                del_ids = [int(r["id"]) for r in stale_sum if int(r["id"]) not in top_keep_ids]
                if del_ids:
                    placeholders = ",".join("?" for _ in del_ids)
                    freed += sum(int(r["sz"] or 0) for r in stale_sum if int(r["id"]) in del_ids)
                    cur = conn.execute(f"DELETE FROM summaries WHERE id IN ({placeholders})", del_ids)
                    removed += int(cur.rowcount or 0)

        self._log_cleanup("prune_conversations", freed, removed)
        return {"job": "prune_conversations", "freed_bytes": freed, "items_removed": removed}

    def prune_task_diffs_reviews_and_skills(self, days: int = 30, skill_days: int = 90) -> dict[str, Any]:
        """Prune old task_file_diffs (never active tasks), plan_reviews (>30d), skill_usage_log (>90d)."""
        now = _utc_now()
        cutoff_30 = (now - timedelta(days=days)).isoformat()
        cutoff_90 = (now - timedelta(days=skill_days)).isoformat()
        active_ids = self._active_task_ids()

        removed = 0
        freed = 0
        with db_session(self.db_path) as conn:
            rows = conn.execute(
                "SELECT id, task_id, LENGTH(diff_blob) AS sz FROM task_file_diffs WHERE created_at < ?",
                (cutoff_30,),
            ).fetchall()
            del_diff_ids = [int(r["id"]) for r in rows if str(r["task_id"]) not in active_ids]
            if del_diff_ids:
                placeholders = ",".join("?" for _ in del_diff_ids)
                freed += sum(int(r["sz"] or 0) for r in rows if int(r["id"]) in del_diff_ids)
                cur = conn.execute(
                    f"DELETE FROM task_file_diffs WHERE id IN ({placeholders})",
                    del_diff_ids,
                )
                removed += int(cur.rowcount or 0)

            old_reviews = conn.execute(
                "SELECT id, LENGTH(reason) AS sz FROM plan_reviews WHERE ts < ?",
                (cutoff_30,),
            ).fetchall()
            if old_reviews:
                freed += sum(int(r["sz"] or 0) for r in old_reviews)
                cur = conn.execute("DELETE FROM plan_reviews WHERE ts < ?", (cutoff_30,))
                removed += int(cur.rowcount or 0)

            old_skill_logs = conn.execute(
                "SELECT id FROM skill_usage_log WHERE invoked_at < ?",
                (cutoff_90,),
            ).fetchall()
            if old_skill_logs:
                cur = conn.execute(
                    "DELETE FROM skill_usage_log WHERE invoked_at < ?",
                    (cutoff_90,),
                )
                removed += int(cur.rowcount or 0)
                freed += len(old_skill_logs) * 128

        self._log_cleanup("prune_sql_tables", freed, removed)
        return {"job": "prune_sql_tables", "freed_bytes": freed, "items_removed": removed}

    def prune_response_cache(self) -> dict[str, Any]:
        """Delete expired cache entries (>24h) and trim oldest entries over 100 MB cap."""
        now_iso = _utc_now().isoformat()
        cache_cap = int(self.caps["response_cache_cap_bytes"])
        removed = 0
        freed = 0

        with db_session(self.db_path) as conn:
            expired = conn.execute(
                "SELECT cache_key, LENGTH(response_text) AS sz FROM response_cache WHERE expires_at_utc <= ?",
                (now_iso,),
            ).fetchall()
            if expired:
                freed += sum(int(r["sz"] or 0) for r in expired)
                cur = conn.execute(
                    "DELETE FROM response_cache WHERE expires_at_utc <= ?",
                    (now_iso,),
                )
                removed += int(cur.rowcount or 0)

            rows = conn.execute(
                "SELECT cache_key, LENGTH(cache_key) + LENGTH(response_text) AS sz "
                "FROM response_cache ORDER BY created_at_utc ASC"
            ).fetchall()
            total_cache = sum(int(r["sz"] or 0) for r in rows)
            for row in rows:
                if total_cache <= cache_cap:
                    break
                sz = int(row["sz"] or 0)
                conn.execute("DELETE FROM response_cache WHERE cache_key = ?", (row["cache_key"],))
                total_cache -= sz
                freed += sz
                removed += 1

        self._log_cleanup("prune_response_cache", freed, removed)
        return {"job": "prune_response_cache", "freed_bytes": freed, "items_removed": removed}

    def prune_workspace_tmp(self) -> dict[str, Any]:
        """Auto-delete workspace/.tmp/<task_id>/ for completed/cancelled/non-active tasks."""
        tmp_dir = self.root / "workspace" / ".tmp"
        if not tmp_dir.exists() or not tmp_dir.is_dir():
            return {"job": "prune_workspace_tmp", "freed_bytes": 0, "items_removed": 0}
        active_ids = self._active_task_ids()
        freed = 0
        removed = 0
        for entry in list(tmp_dir.iterdir()):
            if entry.name in active_ids:
                continue
            if is_reparse_or_symlink(entry):
                continue
            if entry.is_dir():
                b, cnt = self._safe_delete_dir(entry)
                freed += b
                removed += cnt
            elif entry.is_file():
                freed += self._safe_delete_file(entry)
                removed += 1

        self._log_cleanup("prune_workspace_tmp", freed, removed)
        return {"job": "prune_workspace_tmp", "freed_bytes": freed, "items_removed": removed}

    def prune_backups(self, *, keep_pre_promote: int | None = None, keep_autosave: int | None = None) -> dict[str, Any]:
        """Retain last 5 pre_promote + last 3 autosave backups (or under 200 MB autosave cap)."""
        backups_dir = self.root / "backups"
        if not backups_dir.exists():
            return {"job": "prune_backups", "freed_bytes": 0, "items_removed": 0}

        k_pre = self.caps["keep_pre_promote"] if keep_pre_promote is None else int(keep_pre_promote)
        k_auto = self.caps["keep_autosave"] if keep_autosave is None else int(keep_autosave)
        freed = 0
        removed = 0

        pre_dirs = sorted(
            [
                d
                for d in backups_dir.iterdir()
                if d.is_dir() and d.name != "autosave" and (d / "pre_promote").is_dir()
            ],
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for old_dir in pre_dirs[k_pre:]:
            b, cnt = self._safe_delete_dir(old_dir)
            freed += b
            removed += cnt

        autosave_root = backups_dir / "autosave"
        if autosave_root.exists() and autosave_root.is_dir():
            auto_dirs = sorted(
                [d for d in autosave_root.iterdir() if d.is_dir() and not is_reparse_or_symlink(d)],
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            for old_auto in auto_dirs[k_auto:]:
                b, cnt = self._safe_delete_dir(old_auto)
                freed += b
                removed += cnt

            auto_cap = int(self.caps["autosave_cap_bytes"])
            remaining = [d for d in auto_dirs[:k_auto] if d.exists()]
            while _walk_size_bytes(autosave_root) > auto_cap and len(remaining) > 1:
                victim = remaining.pop()
                b, cnt = self._safe_delete_dir(victim)
                freed += b
                removed += cnt

        self._log_cleanup("prune_backups", freed, removed)
        return {"job": "prune_backups", "freed_bytes": freed, "items_removed": removed}

    def prune_screenshots(self, *, clear_all: bool = False) -> dict[str, Any]:
        """Enforce 200 MB cap on workspace/screenshots/ or delete all on explicit request."""
        ss_dir = self.root / "workspace" / "screenshots"
        if not ss_dir.exists() or not ss_dir.is_dir():
            return {"job": "prune_screenshots", "freed_bytes": 0, "items_removed": 0}
        files = sorted(
            [f for f in ss_dir.iterdir() if f.is_file() and not is_reparse_or_symlink(f)],
            key=lambda p: p.stat().st_mtime,
        )
        freed = 0
        removed = 0
        if clear_all:
            for f in files:
                freed += self._safe_delete_file(f)
                removed += 1
        else:
            cap = int(self.caps["screenshots_cap_bytes"])
            total = sum(os.path.getsize(f) for f in files)
            for f in files:
                if total <= cap:
                    break
                sz = self._safe_delete_file(f)
                total -= sz
                freed += sz
                removed += 1

        self._log_cleanup("prune_screenshots", freed, removed)
        return {"job": "prune_screenshots", "freed_bytes": freed, "items_removed": removed}

    def clear_screenshots(self) -> dict[str, Any]:
        """Explicit user cleanup: delete all screenshots under workspace/screenshots/."""
        res = self.prune_screenshots(clear_all=True)
        self._emit_ledger_storage_event("CLEANUP_RUN", res)
        return res

    def retention_jobs(self, *, include_backups: bool = True) -> dict[str, Any]:
        """Execute all automatic retention policies and record CLEANUP_RUN ledger block."""
        results = [
            self.prune_old_conversations(),
            self.prune_task_diffs_reviews_and_skills(),
            self.prune_response_cache(),
            self.prune_workspace_tmp(),
            self.prune_screenshots(clear_all=False),
        ]
        if include_backups:
            results.append(self.prune_backups())

        total_freed = sum(int(r.get("freed_bytes", 0)) for r in results)
        total_removed = sum(int(r.get("items_removed", 0)) for r in results)
        summary = {
            "ok": True,
            "freed_bytes": total_freed,
            "freed_human": _human_size(total_freed),
            "items_removed": total_removed,
            "jobs": results,
        }
        self._emit_ledger_storage_event(
            "CLEANUP_RUN",
            {
                "mode": "retention_jobs",
                "freed_bytes": total_freed,
                "items_removed": total_removed,
            },
        )
        return summary

    def wipe_non_protected(self, confirmation_text: str) -> dict[str, Any]:
        """Level 3 full wipe requiring exact 'CONFIRM WIPE'.

        NEVER deletes: ledger_blocks, cloud_upload_logs, active tasks/diffs,
        protected source files, installed skills, config files, or Credential Manager.
        """
        if str(confirmation_text or "").strip() != CONFIRM_WIPE_PHRASE:
            raise PermissionError(
                f"Boss, full wipe ke liye exact '{CONFIRM_WIPE_PHRASE}' likhna zaroori hai."
            )

        active_ids = self._active_task_ids()
        freed = 0
        removed = 0

        with db_session(self.db_path) as conn:
            for tbl in ("conversations", "summaries", "plan_reviews", "skill_usage_log", "response_cache"):
                cur = conn.execute(f"DELETE FROM {tbl}")
                removed += int(cur.rowcount or 0)

            placeholders = ",".join("?" for _ in ACTIVE_TASK_STATES)
            cur_diffs = conn.execute(
                f"DELETE FROM task_file_diffs WHERE task_id NOT IN (SELECT task_id FROM tasks WHERE state IN ({placeholders}))",
                ACTIVE_TASK_STATES,
            )
            removed += int(cur_diffs.rowcount or 0)
            cur_tasks = conn.execute(
                f"DELETE FROM tasks WHERE state NOT IN ({placeholders})",
                ACTIVE_TASK_STATES,
            )
            removed += int(cur_tasks.rowcount or 0)

        ss_res = self.prune_screenshots(clear_all=True)
        tmp_res = self.prune_workspace_tmp()
        bk_res = self.prune_backups(keep_pre_promote=1, keep_autosave=0)
        freed += int(ss_res["freed_bytes"]) + int(tmp_res["freed_bytes"]) + int(bk_res["freed_bytes"])
        removed += int(ss_res["items_removed"]) + int(tmp_res["items_removed"]) + int(bk_res["items_removed"])

        # Clear rotated log archives (.1, .2, ...) without touching active shadow.log handle
        logs_dir = self.root / "logs"
        if logs_dir.exists() and logs_dir.is_dir():
            for log_item in logs_dir.iterdir():
                if log_item.is_file() and log_item.name != "shadow.log" and ".log." in log_item.name:
                    freed += self._safe_delete_file(log_item)
                    removed += 1

        self._log_cleanup("wipe_non_protected", freed, removed)
        self._emit_ledger_storage_event(
            "CLEANUP_RUN",
            {
                "mode": "level3_wipe",
                "freed_bytes": freed,
                "items_removed": removed,
                "preserved_active_tasks": len(active_ids),
            },
        )
        return {
            "ok": True,
            "freed_bytes": freed,
            "freed_human": _human_size(freed),
            "items_removed": removed,
            "preserved": [
                "security_ledger",
                "active_tasks",
                "protected_files",
                "installed_skills",
                "config",
                "credential_manager",
            ],
        }

    def run_daily(self) -> dict[str, Any]:
        """Run startup/daily measurement, retention cleanup, and cap enforcement."""
        retention = self.retention_jobs()
        snapshot = self.measure_usage(record_metric=True)
        caps = self.enforce_caps(snapshot)
        self._daily_run_count += 1
        return {
            "ok": True,
            "run_count": self._daily_run_count,
            "retention": retention,
            "usage": snapshot,
            "caps": caps,
        }

    def is_scheduler_running(self) -> bool:
        return self._scheduler_task is not None and not self._scheduler_task.done()

    def start_daily_scheduler(self, interval_seconds: float = DAILY_INTERVAL_SECONDS) -> asyncio.Task[None]:
        """Start asyncio background scheduler executing run_daily() at startup + every 24h."""
        if self.is_scheduler_running():
            assert self._scheduler_task is not None
            return self._scheduler_task

        interval = max(1.0, float(interval_seconds))

        async def _loop() -> None:
            while True:
                try:
                    await asyncio.to_thread(self.run_daily)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning("Daily storage retention cycle failed: %s", exc)
                await asyncio.sleep(interval)

        self._scheduler_task = asyncio.create_task(_loop(), name="shadow-storage-daily")
        return self._scheduler_task

    async def stop_daily_scheduler(self) -> None:
        if self._scheduler_task is not None and not self._scheduler_task.done():
            self._scheduler_task.cancel()
            try:
                await self._scheduler_task
            except asyncio.CancelledError:
                pass
        self._scheduler_task = None


__all__ = [
    "ACTIVE_TASK_STATES",
    "CONFIRM_WIPE_PHRASE",
    "DAILY_INTERVAL_SECONDS",
    "MAX_TASK_DISK_WRITE_MB",
    "StorageManager",
    "get_storage_caps",
]
