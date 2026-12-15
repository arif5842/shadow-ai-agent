"""Command-only staged self-evolution manager (NOT falsely atomic).

OS file replacement (os.replace) and SQLite ledger updates are two separate
subsystems and do NOT form a single ACID transaction. SHADOW uses ordered
staged promotion with pre_promote backups and controlled rollback.
"""

from __future__ import annotations

import difflib
import json
import os
import shutil
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import httpx

from backend.recovery.logger import get_logger
from backend.security.security_ledger import PROTECTED_FILES, SecurityLedger
from config.config_manager import SHADOW_ROOT

logger = get_logger("shadow.evolution")

BACKUP_RETENTION_COUNT = 5
RELOAD_EXIT_CODE = 42

StageTestFn = Callable[[Path], tuple[bool, str]]
HealthCheckFn = Callable[[], dict[str, Any]]


@dataclass
class StagedRebuild:
    """Represents a validated staged rebuild awaiting Level 3 diff approval."""

    stage_id: str
    timestamp: str
    stage_dir: Path
    reason: str
    changed_files: list[str]
    unified_diffs: dict[str, str]
    status: str = "awaiting_approval"  # awaiting_approval | promoted | rejected | rolled_back
    pre_promote_dir: Path | None = None


def _copy_tree_filtered(src: Path, dst: Path) -> None:
    if not src.exists():
        return
    shutil.copytree(
        src,
        dst,
        dirs_exist_ok=True,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".pytest_cache", ".venv"),
    )


def _atomic_same_volume_replace(src_file: Path, dst_file: Path) -> None:
    """Stage src_file next to dst_file and swap with os.replace()."""
    dst_file.parent.mkdir(parents=True, exist_ok=True)
    tmp_dst = dst_file.with_name(f".{dst_file.name}.promote.tmp")
    shutil.copy2(src_file, tmp_dst)
    os.replace(tmp_dst, dst_file)


class SelfEvolutionManager:
    """Manages staged rebuilds, Level 3 approval, ordered promotion, and rollback."""

    def __init__(
        self,
        ledger: SecurityLedger,
        shadow_root: Path | None = None,
        backups_dir: Path | None = None,
        retention_count: int = BACKUP_RETENTION_COUNT,
        stage_test_fn: StageTestFn | None = None,
    ) -> None:
        self.ledger = ledger
        self.root = (Path(shadow_root) if shadow_root else SHADOW_ROOT).resolve(strict=False)
        self.backups_dir = (
            Path(backups_dir) if backups_dir else (self.root / "backups")
        ).resolve(strict=False)
        self.retention_count = max(1, int(retention_count))
        self._stage_test_fn = stage_test_fn
        self.evolution_halted: bool = False
        self.staged: dict[str, StagedRebuild] = {}
        self.evolution_state_path = self.root / "database" / "evolution_state.json"

    def _new_timestamp(self) -> str:
        base = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        candidate = base
        idx = 1
        while (self.backups_dir / candidate).exists():
            candidate = f"{base}_{idx}"
            idx += 1
        return candidate

    def _validate_rel_path(self, rel_path: str) -> str:
        norm = Path(rel_path).as_posix().lstrip("/")
        if not norm or ".." in Path(norm).parts:
            raise ValueError(f"Unsafe relative path for evolution: {rel_path!r}")
        return norm

    def _run_stage_compile_and_tests(self, stage_dir: Path) -> tuple[bool, str]:
        """Run python -m py_compile on every .py in stage/ and pytest tests/unit."""
        py_files = sorted(
            p for p in stage_dir.rglob("*.py") if "__pycache__" not in p.parts
        )
        for pyf in py_files:
            proc = subprocess.run(
                [sys.executable, "-m", "py_compile", str(pyf)],
                capture_output=True,
                text=True,
                timeout=30,
            )
            if proc.returncode != 0:
                return False, f"py_compile failed in {pyf.name}: {proc.stderr.strip()}"

        if self._stage_test_fn is not None:
            return self._stage_test_fn(stage_dir)

        unit_dir = stage_dir / "tests" / "unit"
        if unit_dir.exists():
            env = dict(os.environ)
            env["PYTHONPATH"] = str(stage_dir)
            proc = subprocess.run(
                [sys.executable, "-m", "pytest", str(unit_dir), "-q"],
                cwd=str(stage_dir),
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            if proc.returncode != 0:
                return False, f"stage pytest failed:\n{proc.stdout[-1500:]}\n{proc.stderr[-800:]}"

        return True, "py_compile + stage tests passed"

    # ------------------------------------------------------------------
    # Step A — STAGE
    # ------------------------------------------------------------------
    def stage_changes(
        self,
        proposed_files: dict[str, str],
        reason: str = "Self-evolution rebuild",
    ) -> dict[str, Any]:
        """Copy project into backups/<ts>/stage/, apply edits there, compile & test."""
        if self.evolution_halted:
            return {
                "ok": False,
                "step": "HALTED",
                "error": "Boss, is session mein self-evolution halt hai (double rollback ke baad).",
            }
        if not proposed_files:
            return {"ok": False, "step": "STAGE", "error": "No proposed file changes supplied."}

        ts = self._new_timestamp()
        stage_dir = self.backups_dir / ts / "stage"
        stage_dir.mkdir(parents=True, exist_ok=True)

        for folder in ("backend", "frontend", "config", "tests"):
            _copy_tree_filtered(self.root / folder, stage_dir / folder)
        if (self.root / "docs").exists():
            _copy_tree_filtered(self.root / "docs", stage_dir / "docs")
        if (self.root / "workspace" / "skills").exists():
            _copy_tree_filtered(
                self.root / "workspace" / "skills",
                stage_dir / "workspace" / "skills",
            )
        srv = self.root / "server.py"
        if srv.exists():
            shutil.copy2(srv, stage_dir / "server.py")

        changed_files: list[str] = []
        unified_diffs: dict[str, str] = {}
        for raw_rel, new_content in proposed_files.items():
            rel = self._validate_rel_path(raw_rel)
            prod_file = (self.root / rel).resolve(strict=False)
            stage_file = (stage_dir / rel).resolve(strict=False)
            if not stage_file.is_relative_to(stage_dir):
                raise PermissionError(f"Path traversal outside stage rejected: {rel}")

            old_content = (
                prod_file.read_text(encoding="utf-8", errors="replace")
                if prod_file.exists()
                else ""
            )
            stage_file.parent.mkdir(parents=True, exist_ok=True)
            stage_file.write_text(new_content, encoding="utf-8")
            changed_files.append(rel)
            unified_diffs[rel] = "".join(
                difflib.unified_diff(
                    old_content.splitlines(keepends=True),
                    new_content.splitlines(keepends=True),
                    fromfile=f"a/{rel}",
                    tofile=f"b/{rel}",
                )
            )

        ok, summary = self._run_stage_compile_and_tests(stage_dir)
        if not ok:
            self.ledger.log_event(
                "SELF_EVOLUTION_STAGE_FAILED",
                "self_evolution_manager.py",
                {"timestamp": ts, "files": changed_files, "error": summary[:400]},
            )
            return {
                "ok": False,
                "step": "STAGE",
                "timestamp": ts,
                "error": summary,
                "production_untouched": True,
            }

        stage_id = str(uuid.uuid4())
        rec = StagedRebuild(
            stage_id=stage_id,
            timestamp=ts,
            stage_dir=stage_dir,
            reason=reason,
            changed_files=changed_files,
            unified_diffs=unified_diffs,
        )
        self.staged[stage_id] = rec
        return {
            "ok": True,
            "step": "DIFF_APPROVAL",
            "stage_id": stage_id,
            "timestamp": ts,
            "changed_files": changed_files,
            "unified_diffs": unified_diffs,
            "note": "Staged (not atomic). Awaiting explicit Level 3 approval.",
        }

    # ------------------------------------------------------------------
    # Step C — BACKUP (retention: last 5 pre_promote backups)
    # ------------------------------------------------------------------
    def create_pre_promote_backup(self, timestamp: str) -> Path:
        pre_dir = self.backups_dir / timestamp / "pre_promote"
        pre_dir.mkdir(parents=True, exist_ok=True)

        for folder in ("backend", "frontend", "config"):
            _copy_tree_filtered(self.root / folder, pre_dir / folder)
        srv = self.root / "server.py"
        if srv.exists():
            shutil.copy2(srv, pre_dir / "server.py")

        meta_src = self.ledger._meta_path
        if meta_src.exists():
            (pre_dir / "database").mkdir(parents=True, exist_ok=True)
            shutil.copy2(meta_src, pre_dir / "database" / "meta.json")

        self._prune_old_backups()
        return pre_dir

    def _prune_old_backups(self) -> list[str]:
        """Keep last N pre_promote backup directories; prune older ones."""
        if not self.backups_dir.exists():
            return []
        pre_dirs = sorted(
            [
                d
                for d in self.backups_dir.iterdir()
                if d.is_dir() and (d / "pre_promote").is_dir()
            ],
            key=lambda p: p.name,
        )
        pruned: list[str] = []
        while len(pre_dirs) > self.retention_count:
            oldest = pre_dirs.pop(0)
            shutil.rmtree(oldest, ignore_errors=True)
            pruned.append(oldest.name)
        return pruned

    def list_backups(self) -> list[str]:
        if not self.backups_dir.exists():
            return []
        return sorted(
            d.name
            for d in self.backups_dir.iterdir()
            if d.is_dir() and (d / "pre_promote").is_dir()
        )

    # ------------------------------------------------------------------
    # Step D — ORDERED PROMOTION (each step logged separately, NOT atomic)
    # ------------------------------------------------------------------
    def promote_staged(
        self,
        stage_id: str,
        *,
        level3_approved: bool = False,
        save_checkpoints_fn: Callable[[], None] | None = None,
        app_state: Any | None = None,
        inject_promote_error_at_step: int | None = None,
    ) -> dict[str, Any]:
        """Execute Step C backup + Step D ordered promotion + Step E reload trigger."""
        if self.evolution_halted:
            return {
                "ok": False,
                "error": "Self-evolution is halted for this session.",
            }
        rec = self.staged.get(stage_id)
        if rec is None:
            raise KeyError(f"Unknown stage_id: {stage_id}")
        if not level3_approved:
            raise PermissionError("Level 3 explicit approval required before promotion.")

        verify_res = self.ledger.verify_chain_and_files(log_on_tamper=False)
        if not verify_res["ok"] or self.ledger.tamper_locked:
            raise PermissionError(
                verify_res.get("alert")
                or "Boss, tamper lock active — self-evolution promotion blocked."
            )

        pre_dir = self.create_pre_promote_backup(rec.timestamp)
        rec.pre_promote_dir = pre_dir

        try:
            # 1. Save active task checkpoints
            if save_checkpoints_fn is not None:
                save_checkpoints_fn()

            # 2. Log PROMOTE_START
            self.ledger.log_event(
                "SELF_EVOLUTION_PROMOTE_START",
                "self_evolution_manager.py",
                {"stage_id": stage_id, "timestamp": rec.timestamp, "files": rec.changed_files},
            )

            # 3. File swap via os.replace()
            if inject_promote_error_at_step == 3:
                raise OSError("Injected Step D.3 file swap failure")
            for rel in rec.changed_files:
                src_f = rec.stage_dir / rel
                dst_f = self.root / rel
                _atomic_same_volume_replace(src_f, dst_f)

            # 4. Update protected baseline checksums (anti-self-lockout)
            if inject_promote_error_at_step == 4:
                raise RuntimeError("Injected Step D.4 baseline update failure")
            protected_set = set(PROTECTED_FILES)
            changed_protected = [
                rel for rel in rec.changed_files if rel in protected_set
            ]
            if changed_protected:
                self.ledger.update_protected_baseline(
                    changed_protected,
                    rec.reason,
                    level3_approved=True,
                )

            # 5. Log PROMOTE_COMMITTED
            if inject_promote_error_at_step == 5:
                raise RuntimeError("Injected Step D.5 commit log failure")
            self.ledger.log_event(
                "SELF_EVOLUTION_PROMOTE_COMMITTED",
                "self_evolution_manager.py",
                {"stage_id": stage_id, "timestamp": rec.timestamp},
            )
            rec.status = "promoted"
            self._write_evolution_state(
                {"pending_health_check": True, "timestamp": rec.timestamp, "retry_count": 0}
            )
            if app_state is not None:
                self.trigger_graceful_reload(app_state)
            return {
                "ok": True,
                "stage_id": stage_id,
                "timestamp": rec.timestamp,
                "pre_promote_dir": str(pre_dir),
                "reload_exit_code": RELOAD_EXIT_CODE if app_state is not None else None,
                "note": "Ordered staged promotion completed (not atomic).",
            }
        except Exception as exc:
            logger.error("Step D promotion failed (%s); triggering controlled rollback.", exc)
            rb = self.rollback(rec.timestamp, reason=f"Step D failure: {exc}", app_state=app_state)
            rec.status = "rolled_back"
            return {"ok": False, "rolled_back": True, "error": str(exc), "rollback": rb}

    def reject_staged(self, stage_id: str) -> dict[str, Any]:
        rec = self.staged.get(stage_id)
        if rec is None:
            raise KeyError(f"Unknown stage_id: {stage_id}")
        rec.status = "rejected"
        return {"ok": True, "stage_id": stage_id, "status": "rejected"}

    # ------------------------------------------------------------------
    # Step E & F — RELOAD, 30s HEALTH WATCHDOG & CONTROLLED ROLLBACK
    # ------------------------------------------------------------------
    @staticmethod
    def trigger_graceful_reload(app_state: Any) -> None:
        """Request Uvicorn graceful exit with code 42 for Start_Shadow.bat restart loop."""
        app_state.exit_code = RELOAD_EXIT_CODE
        uv_server = getattr(app_state, "uvicorn_server", None)
        if uv_server is not None:
            uv_server.should_exit = True

    def _write_evolution_state(self, data: dict[str, Any]) -> None:
        self.evolution_state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.evolution_state_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, self.evolution_state_path)

    def read_evolution_state(self) -> dict[str, Any]:
        if not self.evolution_state_path.exists():
            return {}
        try:
            return json.loads(self.evolution_state_path.read_text(encoding="utf-8"))
        except Exception:
            return {}

    def clear_evolution_state(self) -> None:
        if self.evolution_state_path.exists():
            self.evolution_state_path.unlink()

    def verify_post_reload_health(
        self,
        timestamp: str,
        *,
        port: int = 8765,
        timeout_s: float = 30.0,
        poll_interval_s: float = 0.5,
        health_fn: HealthCheckFn | None = None,
        app_state: Any | None = None,
    ) -> dict[str, Any]:
        """Poll GET /health up to 30s; rollback on unhealthy status or hash mismatch."""
        deadline = time.monotonic() + timeout_s
        last_payload: dict[str, Any] = {}
        healthy = False

        while time.monotonic() <= deadline:
            try:
                if health_fn is not None:
                    payload = health_fn()
                else:
                    resp = httpx.get(f"http://127.0.0.1:{port}/health", timeout=2.0)
                    payload = resp.json() if resp.status_code == 200 else {}
                last_payload = payload
                files_ok, _ = self.ledger.verify_protected_files()
                if (
                    payload.get("status") == "ok"
                    and payload.get("chain_valid") is True
                    and files_ok
                ):
                    healthy = True
                    break
            except Exception:
                pass
            if timeout_s <= 0:
                break
            time.sleep(min(poll_interval_s, max(0.01, deadline - time.monotonic())))

        if healthy:
            self.clear_evolution_state()
            return {"ok": True, "health": last_payload}

        state = self.read_evolution_state()
        retry_count = int(state.get("retry_count", 0))
        rb = self.rollback(
            timestamp,
            reason="Post-reload health check failed",
            retry_count=retry_count,
            app_state=app_state,
        )
        return {"ok": False, "rolled_back": True, "rollback": rb}

    def rollback(
        self,
        timestamp: str,
        *,
        reason: str = "Health check failed",
        retry_count: int = 0,
        app_state: Any | None = None,
    ) -> dict[str, Any]:
        """Restore files + database/meta.json from pre_promote/, log ROLLBACK, max 1 retry."""
        pre_dir = self.backups_dir / timestamp / "pre_promote"
        if not pre_dir.exists():
            self.evolution_halted = True
            self.ledger.log_event(
                "SELF_EVOLUTION_HALTED",
                "self_evolution_manager.py",
                {"timestamp": timestamp, "reason": f"Missing backup: {reason}"},
            )
            return {"ok": False, "halted": True, "error": f"Backup not found: {pre_dir}"}

        for folder in ("backend", "frontend", "config"):
            src_sub = pre_dir / folder
            if src_sub.exists():
                for src_file in src_sub.rglob("*"):
                    if src_file.is_file():
                        rel = src_file.relative_to(pre_dir)
                        _atomic_same_volume_replace(src_file, self.root / rel)

        srv_bak = pre_dir / "server.py"
        if srv_bak.exists():
            _atomic_same_volume_replace(srv_bak, self.root / "server.py")

        meta_bak = pre_dir / "database" / "meta.json"
        if meta_bak.exists():
            _atomic_same_volume_replace(meta_bak, self.ledger._meta_path)

        self.ledger.log_event(
            "SELF_EVOLUTION_ROLLBACK",
            "self_evolution_manager.py",
            {"timestamp": timestamp, "reason": reason, "retry_count": retry_count},
        )

        # Max 1 retry via exit code 42; second failure halts self-evolution for session (no auto-regen)
        if retry_count >= 1:
            self.evolution_halted = True
            self.clear_evolution_state()
            self.ledger.log_event(
                "SELF_EVOLUTION_HALTED",
                "self_evolution_manager.py",
                {"timestamp": timestamp, "reason": "Second health check failed after rollback"},
            )
            return {
                "ok": True,
                "halted": True,
                "message": "Boss, second health check bhi fail hua — self-evolution is session ke liye halt kar diya.",
            }

        self._write_evolution_state(
            {"pending_health_check": True, "timestamp": timestamp, "retry_count": retry_count + 1}
        )
        if app_state is not None:
            self.trigger_graceful_reload(app_state)
        return {
            "ok": True,
            "halted": False,
            "retry_count": retry_count + 1,
            "reload_exit_code": RELOAD_EXIT_CODE if app_state is not None else None,
            "message": "Boss, controlled rollback complete (pre_promote restored).",
        }
