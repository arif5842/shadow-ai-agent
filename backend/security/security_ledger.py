"""Tamper-evident SQLite WAL hash-chain ledger and protected-file integrity verifier.

IMPORTANT: This ledger is TAMPER-EVIDENT (detects tampering via HMAC-SHA256
hash chaining), NOT tamper-proof (a same-user process with DB + DPAPI access
could rewrite state, though chain/signature verification will detect breaks).
"""

from __future__ import annotations

import hashlib
import hmac
import inspect
import json
import os
import secrets
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from backend.memory.database import DEFAULT_DB_PATH, db_session, init_db
from backend.recovery.logger import get_logger
from config.config_manager import SHADOW_ROOT

logger = get_logger("shadow.ledger")

KEYRING_SERVICE = "SHADOW_INTERNAL"
KEYRING_LEDGER_USER = "ledger_hmac_key"

SKILL_EVENT_TYPES = frozenset(
    {"SKILL_INSTALLED", "SKILL_EXECUTED", "SKILL_FAILED", "SKILL_UNINSTALLED"}
)
STORAGE_EVENT_TYPES = frozenset({"STORAGE_FULL_WARN", "CLEANUP_RUN"})
_BLOCKED_SKILL_LOG_KEYS = frozenset(
    {"script", "code", "source", "source_code", "entrypoint_content", "script_content"}
)
_BLOCKED_STORAGE_LOG_KEYS = frozenset(
    {"content", "file_content", "file_contents", "diff_blob", "raw_text", "body", "bytes", "payload"}
)

PROTECTED_FILES: tuple[str, ...] = (
    "server.py",
    "backend/security/security_manager.py",
    "backend/security/security_ledger.py",
    "backend/security/key_manager.py",
    "backend/ai/brain.py",
    "backend/automation/pc_controller.py",
    "backend/recovery/self_evolution_manager.py",
    "config/config_manager.py",
    "backend/ai/prompts.py",
    "backend/ai/tool_schema.py",
)


def sha256_file(path: Path) -> str:
    """Compute hex SHA-256 digest of a file."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def default_hmac_key_provider() -> bytes:
    """Retrieve or create the machine-bound HMAC key in Windows Credential Manager (DPAPI)."""
    import keyring

    existing = keyring.get_password(KEYRING_SERVICE, KEYRING_LEDGER_USER)
    if existing:
        return bytes.fromhex(existing)
    raw = secrets.token_bytes(32)
    keyring.set_password(KEYRING_SERVICE, KEYRING_LEDGER_USER, raw.hex())
    return raw


class SecurityLedger:
    """Tamper-evident HMAC-SHA256 hash-chain audit ledger and file integrity guard."""

    def __init__(
        self,
        db_path: Path | None = None,
        meta_path: Path | None = None,
        shadow_root: Path | None = None,
        hmac_key_provider: Callable[[], bytes] | None = None,
    ) -> None:
        self._root = (Path(shadow_root) if shadow_root else SHADOW_ROOT).resolve(strict=False)
        self._db_path = Path(db_path) if db_path else DEFAULT_DB_PATH
        self._meta_path = (
            Path(meta_path) if meta_path else (self._root / "database" / "meta.json")
        )
        self._key_provider = hmac_key_provider or default_hmac_key_provider
        self.tamper_locked: bool = False
        self.last_alert: str | None = None
        init_db(self._db_path)

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat()

    @staticmethod
    def _block_canonical_bytes(
        block_index: int,
        timestamp_utc: str,
        action_type: str,
        target_module: str,
        payload_hash: str,
        previous_hash: str,
    ) -> bytes:
        return (
            f"{block_index}|{timestamp_utc}|{action_type}|{target_module}|"
            f"{payload_hash}|{previous_hash}"
        ).encode("utf-8")

    @classmethod
    def _block_chain_hash(cls, row: dict[str, Any]) -> str:
        block_bytes = cls._block_canonical_bytes(
            int(row["block_index"]),
            str(row["timestamp_utc"]),
            str(row["action_type"]),
            str(row["target_module"]),
            str(row["payload_hash"]),
            str(row["previous_hash"]),
        )
        combined = block_bytes + b"|" + str(row["block_signature"]).encode("utf-8")
        return hashlib.sha256(combined).hexdigest()

    def ensure_genesis(self) -> bool:
        """Create block 0 (GENESIS) if ledger_blocks is empty."""
        with db_session(self._db_path) as conn:
            row = conn.execute(
                "SELECT block_index FROM ledger_blocks WHERE block_index = 0"
            ).fetchone()
            if row is not None:
                return False

            key = self._key_provider()
            ts = self._now()
            payload_hash = hashlib.sha256(b"SHADOW_GENESIS_V1").hexdigest()
            prev_hash = "0" * 64
            block_bytes = self._block_canonical_bytes(
                0, ts, "GENESIS", "setup.py", payload_hash, prev_hash
            )
            sig = hmac.new(key, block_bytes, hashlib.sha256).hexdigest()
            conn.execute(
                """
                INSERT INTO ledger_blocks (
                    block_index, timestamp_utc, action_type, target_module,
                    payload_hash, previous_hash, block_signature
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (0, ts, "GENESIS", "setup.py", payload_hash, prev_hash, sig),
            )
            return True

    def log_event(
        self,
        action_type: str,
        target_module: str,
        payload: dict[str, Any] | str | None = None,
    ) -> int:
        """Append a signed block to the tamper-evident hash chain and return block_index."""
        self.ensure_genesis()
        if isinstance(payload, str):
            raw_payload = payload.encode("utf-8")
        else:
            raw_payload = json.dumps(payload or {}, sort_keys=True, ensure_ascii=False).encode("utf-8")
        payload_hash = hashlib.sha256(raw_payload).hexdigest()

        key = self._key_provider()
        with db_session(self._db_path) as conn:
            last = conn.execute(
                "SELECT * FROM ledger_blocks ORDER BY block_index DESC LIMIT 1"
            ).fetchone()
            if last is None:
                raise RuntimeError("Genesis block missing unexpectedly.")
            last_dict = dict(last)
            next_index = int(last_dict["block_index"]) + 1
            prev_hash = self._block_chain_hash(last_dict)
            ts = self._now()
            block_bytes = self._block_canonical_bytes(
                next_index, ts, action_type, target_module, payload_hash, prev_hash
            )
            sig = hmac.new(key, block_bytes, hashlib.sha256).hexdigest()
            conn.execute(
                """
                INSERT INTO ledger_blocks (
                    block_index, timestamp_utc, action_type, target_module,
                    payload_hash, previous_hash, block_signature
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (next_index, ts, action_type, target_module, payload_hash, prev_hash, sig),
            )
            return next_index

    def log_skill_event(
        self,
        action_type: str,
        skill_name: str,
        metadata: dict[str, Any] | None = None,
    ) -> int:
        """Append a skill lifecycle ledger block (never storing script contents)."""
        act = str(action_type).upper().strip()
        if act not in SKILL_EVENT_TYPES:
            raise ValueError(f"Unsupported skill ledger event: {action_type!r}")
        safe_meta = {
            str(k): v
            for k, v in (metadata or {}).items()
            if str(k).lower() not in _BLOCKED_SKILL_LOG_KEYS
        }
        return self.log_event(act, f"skill:{skill_name}", safe_meta)

    def log_storage_event(
        self,
        action_type: str,
        target_module: str = "storage_manager.py",
        metadata: dict[str, Any] | None = None,
    ) -> int:
        """Append STORAGE_FULL_WARN or CLEANUP_RUN ledger block (never logging file contents)."""
        act = str(action_type).upper().strip()
        if act not in STORAGE_EVENT_TYPES:
            raise ValueError(f"Unsupported storage ledger event: {action_type!r}")
        safe_meta = {
            str(k): v
            for k, v in (metadata or {}).items()
            if str(k).lower() not in _BLOCKED_STORAGE_LOG_KEYS
        }
        return self.log_event(act, target_module, safe_meta)

    def _read_meta(self) -> dict[str, Any]:
        if not self._meta_path.exists():
            return {"schema_version": 1, "protected_files": {}}
        return json.loads(self._meta_path.read_text(encoding="utf-8"))

    def _write_meta_staged(self, meta: dict[str, Any]) -> None:
        self._meta_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._meta_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, self._meta_path)

    def init_protected_baseline_if_empty(self) -> dict[str, str]:
        """Populate initial SHA-256 baseline in database/meta.json if empty."""
        meta = self._read_meta()
        existing = meta.get("protected_files") or {}
        if existing:
            return dict(existing)

        baseline: dict[str, str] = {}
        for rel in PROTECTED_FILES:
            fp = self._root / rel
            if fp.exists() and fp.is_file():
                baseline[rel] = sha256_file(fp)
        meta["protected_files"] = baseline
        meta["baseline_initialized_utc"] = self._now()
        self._write_meta_staged(meta)
        return baseline

    @staticmethod
    def _is_authorized_evolution_caller() -> bool:
        for frame in inspect.stack():
            if Path(frame.filename).name == "self_evolution_manager.py":
                return True
        return False

    def update_protected_baseline(
        self,
        files: list[str] | tuple[str, ...],
        reason: str,
        level3_approved: bool = False,
    ) -> dict[str, str]:
        """Update protected file SHA-256 baseline (callable ONLY by self_evolution_manager.py)."""
        if not self._is_authorized_evolution_caller():
            raise PermissionError(
                "update_protected_baseline is callable ONLY by self_evolution_manager.py."
            )
        if not level3_approved:
            raise PermissionError("Level 3 approval required to update protected baseline.")

        meta = self._read_meta()
        protected = dict(meta.get("protected_files") or {})
        updated: dict[str, str] = {}
        for rel in files:
            norm_rel = Path(rel).as_posix()
            fp = (self._root / norm_rel).resolve(strict=False)
            if not fp.is_relative_to(self._root) or not fp.exists():
                raise FileNotFoundError(f"Protected file missing for baseline update: {norm_rel}")
            digest = sha256_file(fp)
            protected[norm_rel] = digest
            updated[norm_rel] = digest

        meta["protected_files"] = protected
        meta["last_baseline_update_utc"] = self._now()
        meta["last_baseline_reason"] = reason
        self._write_meta_staged(meta)
        self.log_event(
            "BASELINE_UPDATED",
            "self_evolution_manager.py",
            {"files": sorted(updated.keys()), "reason": reason},
        )
        return updated

    def verify_chain(self) -> tuple[bool, str | None]:
        """Verify HMAC-SHA256 signatures and hash links across all ledger_blocks."""
        key = self._key_provider()
        with db_session(self._db_path) as conn:
            rows = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM ledger_blocks ORDER BY block_index ASC"
                ).fetchall()
            ]
        if not rows:
            return False, "Ledger empty (genesis block missing)."

        expected_prev = "0" * 64
        for idx, row in enumerate(rows):
            if int(row["block_index"]) != idx:
                return False, f"Ledger block_index gap at {idx} (found {row['block_index']})."
            if str(row["previous_hash"]) != expected_prev:
                return False, f"Ledger previous_hash mismatch at block {idx}."

            block_bytes = self._block_canonical_bytes(
                idx,
                str(row["timestamp_utc"]),
                str(row["action_type"]),
                str(row["target_module"]),
                str(row["payload_hash"]),
                str(row["previous_hash"]),
            )
            expected_sig = hmac.new(key, block_bytes, hashlib.sha256).hexdigest()
            if not hmac.compare_digest(str(row["block_signature"]), expected_sig):
                return False, f"Ledger HMAC signature mismatch at block {idx}."

            expected_prev = self._block_chain_hash(row)

        return True, None

    def verify_protected_files(self) -> tuple[bool, list[str]]:
        """Verify SHA-256 of every protected file recorded in database/meta.json."""
        meta = self._read_meta()
        baseline: dict[str, str] = meta.get("protected_files") or {}
        mismatches: list[str] = []
        for rel, expected_sha in baseline.items():
            fp = self._root / rel
            if not fp.exists() or not fp.is_file():
                mismatches.append(rel)
                continue
            if sha256_file(fp) != expected_sha:
                mismatches.append(rel)
        return len(mismatches) == 0, mismatches

    def verify_chain_and_files(self, log_on_tamper: bool = True) -> dict[str, Any]:
        """Run full tamper-evident verification; freeze Level 2/3 actions on mismatch."""
        chain_ok, chain_err = self.verify_chain()
        files_ok, bad_files = self.verify_protected_files()
        all_ok = chain_ok and files_ok

        if not all_ok:
            self.tamper_locked = True
            detail = ", ".join(bad_files) if bad_files else (chain_err or "ledger_blocks")
            alert = (
                f"Boss, tampering detect hui hai — {detail}. "
                "Level 2/3 actions lock hain. Restore backup?"
            )
            self.last_alert = alert
            logger.critical("TAMPER_DETECTED: %s", detail)
            if log_on_tamper:
                try:
                    self.log_event(
                        "TAMPER_DETECTED",
                        "security_ledger.py",
                        {"chain_error": chain_err, "mismatched_files": bad_files},
                    )
                except Exception:
                    pass
            return {
                "ok": False,
                "chain_valid": chain_ok,
                "files_valid": files_ok,
                "tamper_locked": True,
                "mismatched_files": bad_files,
                "chain_error": chain_err,
                "alert": alert,
                "tamper_model": "tamper-evident",
            }

        self.tamper_locked = False
        self.last_alert = None
        return {
            "ok": True,
            "chain_valid": True,
            "files_valid": True,
            "tamper_locked": False,
            "mismatched_files": [],
            "chain_error": None,
            "alert": None,
            "tamper_model": "tamper-evident",
        }
