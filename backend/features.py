"""Phase flags.

Every phase ships behind a flag in `config/features.json`. A flag that is `false` must
leave the previous behaviour exactly as it was, so a bad phase can be peeled back by
editing one JSON value instead of reverting commits.

Deliberately NOT behind a flag (they already work and must keep working):
chat, fast path, PC automation, voice, skills, storage cleanup.

Read cost: the file is read once and cached. `reload_flags()` exists for the HUD
settings path and for tests.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

from backend.recovery.logger import get_logger
from config.config_manager import SHADOW_ROOT

logger = get_logger("shadow.features")

FEATURES_PATH: Path = SHADOW_ROOT / "config" / "features.json"

# Missing file -> everything off. A typo must never enable an unbuilt phase.
DEFAULT_FLAGS: dict[str, bool] = {
    "provider_registry": False,
    "key_pool": False,
    "dev_tools": False,
    "run_command": False,
    "agent_loop": False,
    "context_pack": False,
    "learning_journal": False,
    "declarative_skills": False,
}

_lock = threading.Lock()
_cache: dict[str, bool] | None = None


def _coerce(value: Any) -> bool:
    """Only literal true enables a phase. "true"/"yes" strings are rejected on purpose."""
    return value is True


def load_flags(path: Path | None = None) -> dict[str, bool]:
    """Full flag map: known defaults overlaid with whatever the file says."""
    target = Path(path) if path else FEATURES_PATH
    flags = dict(DEFAULT_FLAGS)
    if not target.exists():
        logger.warning("features.json missing at %s - all phase flags off", target)
        return flags
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.error("features.json unreadable (%s) - keeping previous values", type(exc).__name__)
        return dict(_cache) if _cache else flags
    if not isinstance(raw, dict):
        logger.error("features.json must be a JSON object - keeping defaults")
        return flags
    for key, value in raw.items():
        if key not in DEFAULT_FLAGS:
            logger.warning("unknown feature flag %r ignored", key)
            continue
        flags[key] = _coerce(value)
    return flags


def reload_flags(path: Path | None = None) -> dict[str, bool]:
    global _cache
    with _lock:
        _cache = load_flags(path)
    return dict(_cache)


def is_enabled(name: str, path: Path | None = None) -> bool:
    """True only if the phase is explicitly enabled. Unknown names are False."""
    if name not in DEFAULT_FLAGS:
        logger.warning("is_enabled(%r) - unknown flag, treating as disabled", name)
        return False
    global _cache
    if path is not None:
        return load_flags(path).get(name, False)
    with _lock:
        if _cache is None:
            _cache = load_flags()
        return _cache.get(name, False)


def enabled_flags() -> list[str]:
    return sorted(name for name in DEFAULT_FLAGS if is_enabled(name))


def reset_cache() -> None:
    """Tests only."""
    global _cache
    with _lock:
        _cache = None
