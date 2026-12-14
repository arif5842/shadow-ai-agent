"""3-level permission classifier, HARD_DENY guard, shell allowlist, and cloud-upload gate."""

from __future__ import annotations

import hashlib
import re
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from backend.memory.database import db_session
from backend.security.security_ledger import SecurityLedger

SHELL_ALLOWLIST = frozenset({"py_compile", "pytest", "git_status", "git_diff"})

_HARD_DENY_TOOLS = frozenset(
    {
        "registry_edit",
        "reg_edit",
        "defender_disable",
        "av_tamper",
        "startup_persistence",
        "scheduled_task",
        "arbitrary_shell",
        "raw_shell",
        "shell_exec",
        "format_disk",
        "diskpart",
        "bcdedit",
        "download_exec",
    }
)

_HARD_DENY_TEXT_RE = re.compile(
    r"(?:\b(?:regedit|reg\s+add|reg\s+delete|format\s+[a-z]:|diskpart|bcdedit|"
    r"schtasks|Set-MpPreference|Add-MpPreference|MpCmdRun|"
    r"HKLM\\|HKCU\\.*\\Run)\b)",
    re.IGNORECASE,
)

_EXECUTABLE_EXT_RE = re.compile(
    r"\.(?:exe|msi|msp|bat|cmd|ps1|vbs|vbe|js|jse|wsf|scr|dll|sys)(?:$|\?)",
    re.IGNORECASE,
)

_SENSITIVE_PATH_TOKENS = (".env", ".pem", ".key", ".ssh", "ntuser.dat", "credentials")


class SecurityBlockedError(PermissionError):
    """Raised when an action is HARD_DENY, unconfirmed, or frozen by tamper lock."""


class SecurityManager:
    """Enforces Level 1/2/3 permissions, HARD_DENY, tamper freeze, and cloud upload policy."""

    def __init__(self, ledger: SecurityLedger) -> None:
        self.ledger = ledger

    def classify(self, tool_name: str, args: dict[str, Any] | None = None) -> str:
        """Classify a tool call as LEVEL_1, LEVEL_2, LEVEL_3, or HARD_DENY."""
        a = args or {}
        name = str(tool_name or "").strip()

        if name in _HARD_DENY_TOOLS:
            return "HARD_DENY"

        # Inspect string arguments for hard-deny OS/AV/registry/disk tampering
        for v in a.values():
            if isinstance(v, str) and _HARD_DENY_TEXT_RE.search(v):
                return "HARD_DENY"

        if name == "open_url":
            url = str(a.get("url", "")).strip()
            lower_url = url.lower()
            if lower_url in {"google", "youtube", "gmail", "whatsapp_web", "tradingview"}:
                return "LEVEL_1"
            parsed = urllib.parse.urlparse(url)
            if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
                return "HARD_DENY"
            if _EXECUTABLE_EXT_RE.search(parsed.path):
                return "HARD_DENY"
            return "LEVEL_1"

        if name == "file_op":
            op = str(a.get("operation", "")).lower()
            paths = [str(a.get("path", "")), str(a.get("dest_path", ""))]
            for p in paths:
                if any(tok in p.lower() for tok in _SENSITIVE_PATH_TOKENS):
                    return "HARD_DENY"
            if any("shadow_core" in p.lower() for p in paths) and op in {
                "create",
                "write",
                "rename",
                "move",
                "copy",
                "delete",
            }:
                return "LEVEL_3"
            if op in {"read", "list", "search"}:
                return "LEVEL_1"
            if op in {"create", "write", "rename", "move", "copy", "organize", "delete"}:
                return "LEVEL_2"
            return "HARD_DENY"

        if name == "run_safe_check":
            cmd = str(a.get("command", "")).strip()
            if cmd not in SHELL_ALLOWLIST:
                return "HARD_DENY"
            return "LEVEL_3"

        if name in {
            "self_evolution_rebuild",
            "frontend_redesign",
            "core_module_edit",
        }:
            return "LEVEL_3"

        if name in {
            "analyze_screen_cloud",
            "cloud_upload_text",
            "install_approved_package",
            "rotate_api_key",
        }:
            return "LEVEL_2"

        if name == "office_report":
            op = str(a.get("operation", "")).lower()
            p = str(a.get("path", "")).lower()
            dp = str(a.get("dest_path", "")).lower()
            if any(tok in p or tok in dp for tok in _SENSITIVE_PATH_TOKENS):
                return "HARD_DENY"
            return "LEVEL_2" if op == "to_csv" else "LEVEL_1"

        if name in {
            "get_pc_stats",
            "open_app",
            "close_app",
            "window_action",
            "media_control",
            "capture_screen",
        }:
            return "LEVEL_1"

        return "HARD_DENY"

    def check_level_allowed(
        self,
        tool_name: str,
        args: dict[str, Any] | None = None,
        confirmed: bool = False,
    ) -> str:
        """Classify and enforce tamper-check + confirmation for Level 2/3 actions."""
        level = self.classify(tool_name, args)
        if level == "HARD_DENY":
            raise SecurityBlockedError(
                f"Action {tool_name!r} is HARD_DENY under SHADOW security policy."
            )

        if level in {"LEVEL_2", "LEVEL_3"}:
            status = self.ledger.verify_chain_and_files()
            if not status["ok"] or self.ledger.tamper_locked:
                raise SecurityBlockedError(
                    status.get("alert")
                    or "Boss, tampering detect hui hai — Level 2/3 actions lock hain."
                )
            if not confirmed:
                raise SecurityBlockedError(
                    f"{level} action {tool_name!r} requires explicit user confirmation."
                )

        return level

    @staticmethod
    def build_cloud_upload_prompt(provider: str, content_type: str) -> dict[str, Any]:
        """Return mandatory Level 2 cloud upload confirmation modal metadata."""
        label = "screenshot" if content_type == "image" else "file ki content"
        return {
            "requires_confirmation": True,
            "level": 2,
            "provider": provider,
            "content_type": content_type,
            "default_action": "cancel",
            "prompt": (
                f"Boss, is {label} ko {provider} pe bhejna hai? "
                "[Preview] [Send] [Cancel]"
            ),
        }

    def record_cloud_upload_decision(
        self,
        provider: str,
        content_type: str,
        content_bytes: bytes,
        approved: bool,
    ) -> dict[str, Any]:
        """Log CLOUD_UPLOAD_AUTHORIZED block with SHA-256 hash only (never content)."""
        digest = hashlib.sha256(content_bytes).hexdigest()
        decision = "approved" if approved else "denied"
        now = datetime.now(timezone.utc).isoformat()
        with db_session(self.ledger._db_path) as conn:
            conn.execute(
                """
                INSERT INTO cloud_upload_logs (
                    timestamp_utc, provider, content_type, content_sha256, decision
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (now, provider, content_type, digest, decision),
            )
        block_idx = self.ledger.log_event(
            "CLOUD_UPLOAD_AUTHORIZED",
            provider,
            {
                "provider": provider,
                "content_type": content_type,
                "content_sha256": digest,
                "decision": decision,
            },
        )
        return {
            "ok": True,
            "provider": provider,
            "content_type": content_type,
            "content_sha256": digest,
            "decision": decision,
            "block_index": block_idx,
        }
