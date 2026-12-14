"""RAM-aware local Ollama lifecycle manager for SHADOW (8 GB RAM safe)."""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import httpx
import psutil

from backend.recovery.logger import get_logger

OLLAMA_INSTALL_CMD = "winget install Ollama.Ollama"
DEFAULT_OLLAMA_URL = "http://127.0.0.1:11434"
MIN_RAM_LOAD_BYTES = 1 * 1024 * 1024 * 1024  # 1 GB
MIN_RAM_3B_BYTES = 4 * 1024 * 1024 * 1024  # 4 GB
MAX_PARAM_BILLIONS = 3.0

# Live-verified Ollama registry tags (<= 3B)
CHAT_MODEL_PRIMARY = "llama3.2:1b"
CODING_MODEL_PRIMARY = "qwen2.5-coder:1.5b"
FALLBACK_MODEL_3B = "qwen2.5:3b"

_PARAM_TAG_RE = re.compile(r":(\d+(?:\.\d+)?)b\b", re.IGNORECASE)

logger = get_logger("shadow.ollama")


def find_ollama_binary() -> str | None:
    """Locate ollama executable on PATH or standard Windows install paths (never installs)."""
    on_path = shutil.which("ollama")
    if on_path:
        return on_path
    if os.name == "nt":
        candidates = (
            Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Ollama" / "ollama.exe",
            Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Ollama" / "ollama.exe",
        )
        for candidate in candidates:
            if candidate.is_file():
                return str(candidate)
    return None


def parse_param_billions(model_name: str) -> float | None:
    """Extract parameter size in billions from an Ollama model tag, if present."""
    match = _PARAM_TAG_RE.search(model_name or "")
    if not match:
        return None
    return float(match.group(1))


def is_model_size_allowed(model_name: str, max_billions: float = MAX_PARAM_BILLIONS) -> bool:
    """Reject models known to exceed the strict <=3B parameter cap."""
    params = parse_param_billions(model_name)
    if params is None:
        return model_name in {CHAT_MODEL_PRIMARY, CODING_MODEL_PRIMARY, FALLBACK_MODEL_3B}
    return params <= max_billions


class OllamaManager:
    """Manage Ollama availability, RAM guards, model selection, and keep_alive=0 unloading."""

    def __init__(
        self,
        base_url: str = DEFAULT_OLLAMA_URL,
        idle_unload_seconds: int = 300,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.idle_unload_seconds = max(30, int(idle_unload_seconds))
        self._active_model: str | None = None
        self._last_used_monotonic: float = 0.0

    @staticmethod
    def is_binary_installed() -> bool:
        """Return True if ollama binary exists on PATH or standard install path (never auto-installs)."""
        return find_ollama_binary() is not None

    @staticmethod
    def available_ram_bytes() -> int:
        return int(psutil.virtual_memory().available)

    async def is_daemon_running(self) -> bool:
        """Check if local Ollama HTTP server responds on 127.0.0.1:11434."""
        try:
            async with httpx.AsyncClient(timeout=2.0) as client:
                resp = await client.get(f"{self.base_url}/api/tags")
                return resp.status_code == 200
        except Exception:
            return False

    async def ensure_daemon_running(self, timeout_s: float = 5.0) -> bool:
        """Start local Ollama service if already installed and RAM allows (never installs)."""
        if await self.is_daemon_running():
            return True
        binary = find_ollama_binary()
        if not binary or self.available_ram_bytes() < MIN_RAM_LOAD_BYTES:
            return False
        try:
            kwargs: dict[str, Any] = {
                "stdin": subprocess.DEVNULL,
                "stdout": subprocess.DEVNULL,
                "stderr": subprocess.DEVNULL,
                "shell": False,
            }
            if sys.platform == "win32":
                kwargs["creationflags"] = (
                    getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
                    | getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
                )
            subprocess.Popen([binary, "serve"], **kwargs)
        except Exception as exc:
            logger.warning("Could not auto-start local Ollama daemon: %s", exc)
            return False

        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            await asyncio.sleep(0.25)
            if await self.is_daemon_running():
                logger.info("Started local Ollama daemon on %s.", self.base_url)
                return True
        return False

    async def list_installed_models(self) -> list[str]:
        """Return locally installed Ollama model names."""
        try:
            async with httpx.AsyncClient(timeout=3.0) as client:
                resp = await client.get(f"{self.base_url}/api/tags")
                if resp.status_code != 200:
                    return []
                data = resp.json()
                return [
                    str(m.get("name"))
                    for m in data.get("models", [])
                    if isinstance(m, dict) and m.get("name")
                ]
        except Exception as exc:
            logger.debug("Ollama list_installed_models failed: %s", exc)
            return []

    async def list_running_models(self) -> list[str]:
        """Return currently memory-resident Ollama model names from /api/ps."""
        try:
            async with httpx.AsyncClient(timeout=2.0) as client:
                resp = await client.get(f"{self.base_url}/api/ps")
                if resp.status_code != 200:
                    return []
                data = resp.json()
                return [
                    str(m.get("name"))
                    for m in data.get("models", [])
                    if isinstance(m, dict) and m.get("name")
                ]
        except Exception as exc:
            logger.debug("Ollama list_running_models failed: %s", exc)
            return []

    def select_model(
        self,
        task_kind: str = "chat",
        installed_models: list[str] | None = None,
        running_models: list[str] | None = None,
    ) -> tuple[str | None, str | None]:
        """Select a <=3B model respecting RAM guards. Returns (model, warning_message)."""
        if not self.is_binary_installed():
            return (
                None,
                f"Boss, Ollama available nahi hai — text-only mode. Optional install: {OLLAMA_INSTALL_CMD}",
            )

        avail = self.available_ram_bytes()
        if avail < MIN_RAM_LOAD_BYTES:
            for loaded in running_models or []:
                if is_model_size_allowed(loaded):
                    return loaded, None
            avail_mb = round(avail / (1024 * 1024))
            need_mb = max(50, 1024 - avail_mb)
            return (
                None,
                f"Boss, available RAM sirf {avail_mb} MB hai (< 1 GB) — Ollama load nahi kar raha. "
                f"Kuch heavy apps/tabs band karke ~{need_mb} MB RAM free karein.",
            )

        installed = set(installed_models or [])
        preferred = (
            [CODING_MODEL_PRIMARY, CHAT_MODEL_PRIMARY]
            if task_kind == "coding"
            else [CHAT_MODEL_PRIMARY, CODING_MODEL_PRIMARY]
        )
        if avail >= MIN_RAM_3B_BYTES:
            preferred.append(FALLBACK_MODEL_3B)

        if installed:
            for candidate in preferred:
                if candidate in installed and is_model_size_allowed(candidate):
                    return candidate, None
            for candidate in installed:
                if is_model_size_allowed(candidate):
                    if parse_param_billions(candidate) == 3.0 and avail < MIN_RAM_3B_BYTES:
                        continue
                    return candidate, None
            return (
                None,
                "Boss, Ollama installed hai par koi <=3B model pull nahi hai "
                "(e.g., ollama pull llama3.2:1b).",
            )

        # Fallback if caller didn't pre-fetch installed tags
        return preferred[0], None

    def mark_used(self, model_name: str) -> None:
        """Record active model usage timestamp for idle-unload tracking."""
        if not is_model_size_allowed(model_name):
            raise ValueError(f"Model {model_name!r} exceeds strict <=3B parameter limit.")
        self._active_model = model_name
        self._last_used_monotonic = time.monotonic()

    async def unload_model(self, model_name: str | None = None) -> bool:
        """Unload model from RAM immediately via Ollama keep_alive=0."""
        target = model_name or self._active_model
        if not target:
            return False
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                resp = await client.post(
                    f"{self.base_url}/api/chat",
                    json={"model": target, "messages": [], "keep_alive": 0},
                )
            if resp.status_code == 200:
                if target == self._active_model:
                    self._active_model = None
                logger.info("Unloaded Ollama model %s from RAM (keep_alive=0).", target)
                return True
        except Exception as exc:
            logger.debug("Ollama unload_model skipped: %s", exc)
        return False

    async def maybe_unload_if_idle(self) -> bool:
        """Unload active model if idle longer than idle_unload_seconds (default 5 min)."""
        if not self._active_model or self._last_used_monotonic <= 0:
            return False
        if (time.monotonic() - self._last_used_monotonic) > self.idle_unload_seconds:
            return await self.unload_model(self._active_model)
        return False

    def status_snapshot(self) -> dict[str, Any]:
        """Return non-blocking Ollama lifecycle status."""
        avail_gb = round(self.available_ram_bytes() / (1024 ** 3), 2)
        return {
            "binary_installed": self.is_binary_installed(),
            "install_command": OLLAMA_INSTALL_CMD,
            "active_model": self._active_model,
            "available_ram_gb": avail_gb,
            "max_param_billions": MAX_PARAM_BILLIONS,
        }
