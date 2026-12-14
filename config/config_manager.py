"""Configuration management for SHADOW."""

from __future__ import annotations

import json
import os
import threading
from copy import deepcopy
from pathlib import Path
from typing import Any

SHADOW_ROOT: Path = Path(__file__).resolve().parent.parent
CONFIG_DIR: Path = Path(__file__).resolve().parent
CONFIG_PATH: Path = CONFIG_DIR / "config.json"
APPS_PATH: Path = CONFIG_DIR / "apps.json"
PACKAGES_PATH: Path = CONFIG_DIR / "packages.json"

VALID_MODES = frozenset({"ONLINE", "OFFLINE", "AUTOMATIC"})
VALID_LANGUAGES = frozenset({"hindi", "english", "hinglish", "urdu"})

DEFAULT_CONFIG: dict[str, Any] = {
    "app": {
        "name": "SHADOW",
        "version": "0.1.0",
        "host": "127.0.0.1",
        "port": 8765,
    },
    "mode": "OFFLINE",
    "language": "hinglish",
    "ai": {
        "provider_priority": ["gemini", "nvidia", "groq", "ollama"],
        "budgets": {
            "gemini": 500000,
            "nvidia": 200000,
            "groq": 200000,
        },
        "cache_ttl_hours": 24,
        "swarm_min_free_ram_gb": 3.0,
        "ollama": {
            "base_url": "http://127.0.0.1:11434",
            "idle_unload_seconds": 300,
            "max_param_billions": 3,
        },
    },
    "voice": {
        "enabled": True,
        "online_tts_enabled": True,
        "wake_word_enabled": False,
        "rate": 1.0,
        "pitch": 1.0,
        "volume": 1.0,
    },
    "automation": {
        "target_monitor": 1,
        "blur_taskbar_notifications": False,
        "telemetry_poll_seconds": 3,
        "approved_user_dirs": ["Desktop", "Downloads", "Documents"],
    },
    "security": {
        "require_cloud_upload_confirmation": True,
        "backup_retention_count": 5,
    },
}


class ConfigError(ValueError):
    """Raised when SHADOW configuration is missing or invalid."""


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Return a new dict merging override onto base without mutating inputs."""
    merged = deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = deepcopy(value)
    return merged


def validate_config(cfg: dict[str, Any]) -> dict[str, Any]:
    """Validate critical invariants in a SHADOW configuration dictionary."""
    if not isinstance(cfg, dict):
        raise ConfigError("Config root must be a JSON object.")

    app_cfg = cfg.get("app", {})
    host = app_cfg.get("host")
    if host not in {"127.0.0.1", "::1", "localhost"}:
        raise ConfigError(f"Unsafe host binding {host!r}; localhost only is allowed.")

    port = app_cfg.get("port")
    if not isinstance(port, int) or not (1024 <= port <= 65535):
        raise ConfigError(f"Invalid server port: {port!r}")

    mode = cfg.get("mode")
    if mode not in VALID_MODES:
        raise ConfigError(f"Invalid mode {mode!r}; expected one of {sorted(VALID_MODES)}")

    language = cfg.get("language")
    if language not in VALID_LANGUAGES:
        raise ConfigError(
            f"Invalid language {language!r}; expected one of {sorted(VALID_LANGUAGES)}"
        )

    ai_cfg = cfg.get("ai", {})
    max_params = ai_cfg.get("ollama", {}).get("max_param_billions", 3)
    if not isinstance(max_params, (int, float)) or max_params > 3:
        raise ConfigError("Ollama max_param_billions must be <= 3 for 8 GB RAM safety.")

    swarm_ram = ai_cfg.get("swarm_min_free_ram_gb", 3.0)
    if not isinstance(swarm_ram, (int, float)) or swarm_ram < 3.0:
        raise ConfigError("swarm_min_free_ram_gb must be >= 3.0 GB.")

    return cfg


class ConfigManager:
    """Thread-safe loader and staged updater for SHADOW JSON configuration."""

    def __init__(self, config_path: Path | None = None) -> None:
        self._path = Path(config_path) if config_path else CONFIG_PATH
        self._lock = threading.RLock()
        self._config: dict[str, Any] = {}
        self.reload()

    @property
    def path(self) -> Path:
        return self._path

    def reload(self) -> dict[str, Any]:
        """Load and validate configuration from disk."""
        with self._lock:
            if not self._path.exists():
                raise ConfigError(f"Configuration file not found: {self._path}")
            try:
                raw = json.loads(self._path.read_text(encoding="utf-8"))
            except json.JSONDecodeError as exc:
                raise ConfigError(f"Malformed JSON in {self._path}: {exc}") from exc

            merged = _deep_merge(DEFAULT_CONFIG, raw)
            self._config = validate_config(merged)
            return deepcopy(self._config)

    def get_all(self) -> dict[str, Any]:
        """Return a deep copy of the active configuration."""
        with self._lock:
            return deepcopy(self._config)

    def get(self, dotted_key: str, default: Any = None) -> Any:
        """Read a nested configuration value using dot-separated keys."""
        with self._lock:
            node: Any = self._config
            for part in dotted_key.split("."):
                if not isinstance(node, dict) or part not in node:
                    return default
                node = node[part]
            return deepcopy(node)

    def update(self, patch: dict[str, Any]) -> dict[str, Any]:
        """Merge a patch into config, validate it, and stage-write to disk."""
        with self._lock:
            candidate = validate_config(_deep_merge(self._config, patch))
            tmp_path = self._path.with_suffix(".json.tmp")
            tmp_path.write_text(
                json.dumps(candidate, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            os.replace(tmp_path, self._path)
            self._config = candidate
            return deepcopy(self._config)


def load_apps(apps_path: Path | None = None) -> dict[str, Any]:
    """Load the allowlisted Windows application map."""
    target = Path(apps_path) if apps_path else APPS_PATH
    data = json.loads(target.read_text(encoding="utf-8"))
    apps = data.get("apps")
    if not isinstance(apps, dict):
        raise ConfigError("apps.json must contain an 'apps' object.")
    return apps


def load_approved_packages(packages_path: Path | None = None) -> dict[str, Any]:
    """Load the hash-pinned approved Python package allowlist."""
    target = Path(packages_path) if packages_path else PACKAGES_PATH
    data = json.loads(target.read_text(encoding="utf-8"))
    pkgs = data.get("approved_packages")
    if not isinstance(pkgs, dict):
        raise ConfigError("packages.json must contain an 'approved_packages' object.")
    return pkgs
