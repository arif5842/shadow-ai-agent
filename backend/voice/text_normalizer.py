"""Natural spoken-text normalization for SHADOW TTS output."""

from __future__ import annotations

import re
from urllib.parse import urlparse

from backend.recovery.logger import redact_secrets

_KNOWN_SITE_NAMES: dict[str, str] = {
    "youtube.com": "YouTube",
    "youtu.be": "YouTube",
    "google.com": "Google",
    "mail.google.com": "Gmail",
    "github.com": "GitHub",
    "web.whatsapp.com": "WhatsApp Web",
    "tradingview.com": "TradingView",
    "wikipedia.org": "Wikipedia",
    "stackoverflow.com": "Stack Overflow",
}

_URL_RE = re.compile(r"https?://[^\s<>\"')]+", re.IGNORECASE)
_LOCALHOST_PORT_RE = re.compile(r"\b(?:https?://)?(?:127\.0\.0\.1|localhost)(?::(\d{2,5}))?(?:/[^\s]*)?", re.IGNORECASE)
_WIN_PATH_RE = re.compile(r"\b[A-Za-z]:\\(?:[^\\\s/:*?\"<>|\r\n]+\\)*[^\\\s/:*?\"<>|\r\n]+")
_POSIX_REL_PATH_RE = re.compile(r"\b(?:backend|frontend|config|docs|tests|workspace|database|backups)/[A-Za-z0-9_./-]+")
_MARKDOWN_RE = re.compile(r"[`*#_~]+")
_ARROW_RE = re.compile(r"\s*(?:->|=>|→)\s*")
_PERCENT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*%")
_AMP_RE = re.compile(r"\s*&\s*")
_BULLET_PREFIX_RE = re.compile(r"(?m)^\s*[-*•]\s+")
_EMOJI_RE = re.compile(
    "["
    "\U0001F300-\U0001F9FF"
    "\U00002600-\U000027BF"
    "\U0001FA70-\U0001FAFF"
    "]+",
    flags=re.UNICODE,
)


def _friendly_url(match: re.Match[str]) -> str:
    raw_url = match.group(0).rstrip(".,;:!?")
    try:
        parsed = urlparse(raw_url)
        host = (parsed.netloc or "").lower().split(":")[0]
        if host.startswith("www."):
            host = host[4:]
        if host in {"127.0.0.1", "localhost"}:
            port = parsed.port
            return f"localhost port {port}" if port else "localhost"
        for domain, label in _KNOWN_SITE_NAMES.items():
            if host == domain or host.endswith("." + domain):
                return label
        if host:
            # Speak top domain label cleanly without reading slashes/query strings
            core = host.split(".")[0]
            return core.replace("-", " ").title() if len(core) > 2 else host.replace(".", " dot ")
    except Exception:
        pass
    return "website link"


def _friendly_win_path(match: re.Match[str]) -> str:
    path_str = match.group(0).rstrip(".,;:!?")
    parts = [p for p in path_str.split("\\") if p]
    name = parts[-1] if parts else path_str
    return f"{name.replace('_', ' ')} file" if "." in name else f"{name.replace('_', ' ')} folder"


def _friendly_rel_path(match: re.Match[str]) -> str:
    path_str = match.group(0).rstrip(".,;:!?")
    name = path_str.rsplit("/", 1)[-1]
    return name.replace("_", " ")


def normalize_for_tts(text: str) -> str:
    """Convert URLs, file paths, symbols, percentages, and markdown into natural spoken text."""
    if not text:
        return ""

    out = redact_secrets(str(text))
    out = _EMOJI_RE.sub(" ", out)
    out = _BULLET_PREFIX_RE.sub("", out)
    out = _LOCALHOST_PORT_RE.sub(
        lambda m: f"localhost port {m.group(1)}" if m.group(1) else "localhost",
        out,
    )
    out = _URL_RE.sub(_friendly_url, out)
    out = _WIN_PATH_RE.sub(_friendly_win_path, out)
    out = _POSIX_REL_PATH_RE.sub(_friendly_rel_path, out)
    out = _PERCENT_RE.sub(r"\1 percent", out)
    out = _ARROW_RE.sub(" se ", out)
    out = _AMP_RE.sub(" aur ", out)
    out = out.replace("·", ", ").replace("|", ", ")
    out = _MARKDOWN_RE.sub(" ", out)
    # Collapse stray slashes inside prose ("A/B" -> "A ya B") while keeping clean punctuation
    out = re.sub(r"(?<=\w)/(?=\w)", " ya ", out)
    out = re.sub(r"\s+", " ", out).strip()
    return out


__all__ = ["normalize_for_tts"]
