"""Windows Credential Manager (DPAPI) API key manager with zero .env writeback."""

from __future__ import annotations

import asyncio
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Protocol

import httpx
from dotenv import dotenv_values

from backend.recovery.logger import get_logger
from backend.security.security_ledger import SecurityLedger
from config.config_manager import SHADOW_ROOT

logger = get_logger("shadow.key_manager")

KEYRING_API_SERVICE = "SHADOW_API_KEYS"
PROVIDER_ENV_MAP: dict[str, str] = {
    "gemini": "GEMINI_API_KEY",
    "nvidia": "NVIDIA_API_KEY",
    "groq": "GROQ_API_KEY",
}

KEY_ROTATE_CMD_RE = re.compile(
    r"shadow[,\s]+apni\s+(gemini|nvidia|groq)\s+api\s+key\s+change\s+karo",
    re.IGNORECASE,
)

LiveValidatorFn = Callable[[str, str], Awaitable[tuple[bool, str]]]
HotReloadFn = Callable[[str, str], None]


class CredentialStore(Protocol):
    """Protocol abstracting Windows Credential Manager (keyring) for testability."""

    def get_password(self, service: str, username: str) -> str | None: ...
    def set_password(self, service: str, username: str, password: str) -> None: ...


class WindowsKeyringStore:
    """Default Windows Credential Manager (DPAPI) backend via keyring."""

    def get_password(self, service: str, username: str) -> str | None:
        import keyring

        return keyring.get_password(service, username)

    def set_password(self, service: str, username: str, password: str) -> None:
        import keyring

        keyring.set_password(service, username, password)


async def validate_provider_key_live(provider: str, api_key: str) -> tuple[bool, str]:
    """Live-validate a new API key against the target provider before replacing."""
    p = provider.lower().strip()
    key = api_key.strip()
    if not key:
        return False, "Empty API key."

    if p == "gemini":
        def _check_gem() -> tuple[bool, str]:
            from google import genai

            client = genai.Client(api_key=key)
            # Lightweight model list call verifies key validity without generating tokens
            models = list(client.models.list())
            return (True, f"Verified ({len(models)} models accessible)") if models is not None else (False, "Empty response")

        try:
            return await asyncio.wait_for(asyncio.to_thread(_check_gem), timeout=15.0)
        except Exception as exc:
            return False, f"Gemini validation failed: {type(exc).__name__}"

    if p == "nvidia":
        url = "https://integrate.api.nvidia.com/v1/models"
    elif p == "groq":
        url = "https://api.groq.com/openai/v1/models"
    else:
        return False, f"Unsupported provider: {provider}"

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(url, headers={"Authorization": f"Bearer {key}"})
        if resp.status_code == 200:
            return True, "Verified (HTTP 200)"
        return False, f"Provider returned HTTP {resp.status_code}"
    except Exception as exc:
        return False, f"Validation request failed: {type(exc).__name__}"


class KeyManager:
    """Manages API keys strictly in Windows Credential Manager (DPAPI)."""

    def __init__(
        self,
        ledger: SecurityLedger,
        env_path: Path | None = None,
        store: CredentialStore | None = None,
    ) -> None:
        self.ledger = ledger
        self.env_path = Path(env_path) if env_path else (SHADOW_ROOT / ".env")
        self.store: CredentialStore = store or WindowsKeyringStore()

    @staticmethod
    def _cred_user(provider: str) -> str:
        p = provider.lower().strip()
        if p not in PROVIDER_ENV_MAP:
            raise ValueError(f"Unsupported provider {provider!r}; use gemini, nvidia, or groq.")
        return f"{p}_api_key"

    def get_key(self, provider: str) -> str | None:
        """Read provider API key exclusively from Credential Manager."""
        user = self._cred_user(provider)
        val = self.store.get_password(KEYRING_API_SERVICE, user)
        return val.strip() if val and val.strip() else None

    def get_configured_status(self) -> dict[str, bool]:
        """Return non-secret boolean availability per provider (no key fragments or hashes)."""
        status: dict[str, bool] = {}
        for p in PROVIDER_ENV_MAP:
            try:
                status[p] = self.get_key(p) is not None
            except Exception:
                status[p] = False
        return status

    def _blank_env_fields(self, keys_to_blank: set[str]) -> None:
        if not self.env_path.exists() or not keys_to_blank:
            return
        lines = self.env_path.read_text(encoding="utf-8").splitlines()
        out_lines: list[str] = []
        for line in lines:
            replaced = False
            for env_key in keys_to_blank:
                if line.startswith(f"{env_key}="):
                    out_lines.append(f"{env_key}=")
                    replaced = True
                    break
            if not replaced:
                out_lines.append(line)
        self.env_path.write_text("\n".join(out_lines) + "\n", encoding="utf-8")

    def import_from_env_on_startup(self) -> list[dict[str, str]]:
        """Import any .env API keys into Credential Manager and clear .env fields."""
        if not self.env_path.exists():
            return []
        vals = dotenv_values(self.env_path)
        imported_events: list[dict[str, str]] = []
        to_blank: set[str] = set()

        for provider, env_key in PROVIDER_ENV_MAP.items():
            env_val = (vals.get(env_key) or "").strip()
            if not env_val:
                continue

            existing_cred = self.get_key(provider)
            if existing_cred is None:
                self.store.set_password(
                    KEYRING_API_SERVICE, self._cred_user(provider), env_val
                )
                outcome = "imported_to_credential_manager"
            else:
                outcome = "credential_manager_kept_env_cleared"

            to_blank.add(env_key)
            event = {"provider": provider, "outcome": outcome}
            imported_events.append(event)
            self.ledger.log_event("ENV_IMPORTED", "key_manager.py", event)

        if to_blank:
            self._blank_env_fields(to_blank)
        return imported_events

    async def rotate_key(
        self,
        provider: str,
        new_key: str,
        *,
        validator_fn: LiveValidatorFn | None = None,
        hot_reload_fn: HotReloadFn | None = None,
    ) -> dict[str, Any]:
        """Live-validate new key, store ONLY in Credential Manager, hot-reload, log KEY_ROTATED."""
        p = provider.lower().strip()
        if p not in PROVIDER_ENV_MAP:
            return {
                "ok": False,
                "provider": provider,
                "message": f"Boss, unsupported provider {provider!r}.",
            }
        cleaned = (new_key or "").strip()
        if not cleaned:
            return {
                "ok": False,
                "provider": p,
                "message": f"Boss, {p} ki empty API key reject kar di — purani key safe hai.",
            }

        validator = validator_fn or validate_provider_key_live
        valid, reason = await validator(p, cleaned)
        if not valid:
            return {
                "ok": False,
                "provider": p,
                "message": (
                    f"Boss, {p} ki nayi API key validation fail hui ({reason}) — "
                    "purani key safe rakhi hai."
                ),
            }

        # Store ONLY in Windows Credential Manager (NEVER write back to .env)
        self.store.set_password(KEYRING_API_SERVICE, self._cred_user(p), cleaned)
        if hot_reload_fn is not None:
            hot_reload_fn(p, cleaned)

        ts = datetime.now(timezone.utc).isoformat()
        # Log ONLY provider + timestamp (NEVER key, fragment, or key hash)
        block_index = self.ledger.log_event(
            "KEY_ROTATED",
            p,
            {"provider": p, "timestamp_utc": ts},
        )
        logger.info("KEY_ROTATED for provider=%s at block=%d", p, block_index)
        return {
            "ok": True,
            "provider": p,
            "timestamp_utc": ts,
            "block_index": block_index,
            "message": f"Boss, {p} API key Credential Manager mein rotate aur hot-reload ho gayi.",
        }
