"""Secret-redacting rotating logger for SHADOW."""

from __future__ import annotations

import logging
import re
from logging.handlers import RotatingFileHandler
from pathlib import Path

SHADOW_ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_LOG_PATH = SHADOW_ROOT / "logs" / "shadow.log"

MAX_BYTES = 5 * 1024 * 1024  # 5 MB
BACKUP_COUNT = 5
REDACTED_PLACEHOLDER = "***REDACTED***"

SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"AIza[A-Za-z0-9_-]{35}"),
    re.compile(r"nvapi-[A-Za-z0-9_-]{60,}"),
    re.compile(r"gsk_[A-Za-z0-9]{50,}"),
    re.compile(r"Bearer\s+[A-Za-z0-9._-]+"),
    re.compile(r"SHADOW_AUTH_SECRET\s*=\s*\S+"),
)


def redact_secrets(text: str) -> str:
    """Replace all matching secret substrings with ***REDACTED***."""
    if not text:
        return text
    sanitized = text
    for pattern in SECRET_PATTERNS:
        sanitized = pattern.sub(REDACTED_PLACEHOLDER, sanitized)
    return sanitized


class RedactingFormatter(logging.Formatter):
    """Formatter that redacts secrets across message, args, and tracebacks."""

    def format(self, record: logging.LogRecord) -> str:
        formatted = super().format(record)
        return redact_secrets(formatted)


def get_logger(
    name: str = "shadow",
    log_path: Path | None = None,
    level: int = logging.INFO,
) -> logging.Logger:
    """Configure and return a rotating secret-safe logger."""
    target = Path(log_path) if log_path else DEFAULT_LOG_PATH
    target.parent.mkdir(parents=True, exist_ok=True)

    logger = logging.getLogger(name)
    logger.setLevel(level)
    logger.propagate = False

    target_resolved = str(target.resolve())
    for existing in logger.handlers:
        if isinstance(existing, RotatingFileHandler) and existing.baseFilename == target_resolved:
            return logger

    formatter = RedactingFormatter(
        fmt="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
    )

    file_handler = RotatingFileHandler(
        filename=target_resolved,
        maxBytes=MAX_BYTES,
        backupCount=BACKUP_COUNT,
        encoding="utf-8",
    )
    file_handler.setLevel(level)
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)

    if not any(
        type(h) is logging.StreamHandler for h in logger.handlers
    ):
        stream_handler = logging.StreamHandler()
        stream_handler.setLevel(level)
        stream_handler.setFormatter(formatter)
        logger.addHandler(stream_handler)

    return logger
