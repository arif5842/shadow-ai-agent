"""Phase 8 strict static hygiene & zero-placeholder grep verification tests."""

from __future__ import annotations

import re
from pathlib import Path

from config.config_manager import SHADOW_ROOT

_SCAN_DIRS = ("backend", "config", "frontend", "docs")
_SCAN_ROOT_FILES = (
    "server.py",
    "setup.py",
    "Start_Shadow.bat",
    "Stop_Shadow.bat",
    "README.md",
    "CHANGELOG.md",
)

# Intentional security/self-check definitions allowed by spec; all other files/lines fail.
_ALLOWED_PLACEHOLDER_PATHS = frozenset(
    {
        "backend/ai/brain.py",         # self-check unverified_steps guard
        "backend/ai/plan_reviewer.py", # _UNVERIFIED_MARKERS detector
        "backend/ai/prompts.py",       # honesty rule ("if any required step is unverified")
        "backend/recovery/logger.py",  # REDACTED_PLACEHOLDER constant
        "docs/SYSTEM_PROMPT.md",       # mirrors prompts.py honesty rule
        "docs/MASTER_PROMPT.md",       # specification text
        "docs/OFFLINE_SETUP.md",       # explicit test-blocked / optional Vosk SHA notice if unbundled
        "docs/PRIVACY.md",             # explicit "verify at install time" external URL note
    }
)

_FORBIDDEN_MARKER_RE = re.compile(
    r"\b(?:TODO|FIXME|PLACEHOLDER|XXX)\b|\bunverified\b"
)
_JARVIS_RE = re.compile(r"jarvis", re.IGNORECASE)
_MOBILE_RE = re.compile(
    r"touch-action|touchstart|touchmove|touchend|width\s*=\s*device-width|@media[^{]*max-device-width",
    re.IGNORECASE,
)
_EXTERNAL_URL_RE = re.compile(r"https?://(?!(?:127\.0\.0\.1|localhost)\b)", re.IGNORECASE)


def _iter_project_files() -> list[Path]:
    files: list[Path] = []
    for d in _SCAN_DIRS:
        base = SHADOW_ROOT / d
        if not base.exists():
            continue
        for p in base.rglob("*"):
            if not p.is_file():
                continue
            if "__pycache__" in p.parts or "models" in p.parts or p.suffix in {".pyc", ".bak", ".png", ".ico"}:
                continue
            files.append(p)
    for name in _SCAN_ROOT_FILES:
        fp = SHADOW_ROOT / name
        if fp.is_file():
            files.append(fp)
    return files


def test_no_unmarked_placeholders_todo_fixme_xxx() -> None:
    violations: list[str] = []
    for fp in _iter_project_files():
        rel = fp.relative_to(SHADOW_ROOT).as_posix()
        if rel == "frontend/vendor/three.min.js" or rel in _ALLOWED_PLACEHOLDER_PATHS:
            continue
        text = fp.read_text(encoding="utf-8", errors="ignore")
        for lineno, line in enumerate(text.splitlines(), start=1):
            if "test-blocked" in line.lower():
                continue
            if _FORBIDDEN_MARKER_RE.search(line):
                violations.append(f"{rel}:{lineno}: {line.strip()[:80]}")
    assert violations == [], f"Forbidden placeholder/TODO/unverified markers found: {violations}"


def test_no_mobile_css_or_touch_handlers_in_frontend() -> None:
    violations: list[str] = []
    fe_dir = SHADOW_ROOT / "frontend"
    for fp in fe_dir.rglob("*"):
        if not fp.is_file():
            continue
        rel = fp.relative_to(SHADOW_ROOT).as_posix()
        if rel == "frontend/vendor/three.min.js":
            continue
        if fp.suffix not in {".html", ".css", ".js"}:
            continue
        text = fp.read_text(encoding="utf-8", errors="ignore")
        for lineno, line in enumerate(text.splitlines(), start=1):
            if _MOBILE_RE.search(line):
                violations.append(f"{rel}:{lineno}: {line.strip()[:80]}")
    assert violations == [], f"Mobile/touch/viewport-device-width violations in frontend: {violations}"


def test_no_external_cdn_urls_in_frontend() -> None:
    violations: list[str] = []
    fe_dir = SHADOW_ROOT / "frontend"
    for fp in fe_dir.rglob("*"):
        if not fp.is_file():
            continue
        rel = fp.relative_to(SHADOW_ROOT).as_posix()
        if rel == "frontend/vendor/three.min.js":
            continue
        if fp.suffix not in {".html", ".css", ".js", ".json"}:
            continue
        text = fp.read_text(encoding="utf-8", errors="ignore")
        for lineno, line in enumerate(text.splitlines(), start=1):
            if _EXTERNAL_URL_RE.search(line):
                violations.append(f"{rel}:{lineno}: {line.strip()[:80]}")
    assert violations == [], f"External non-localhost URLs found in frontend: {violations}"


def test_zero_jarvis_references_across_repo() -> None:
    violations: list[str] = []
    for fp in _iter_project_files():
        rel = fp.relative_to(SHADOW_ROOT).as_posix()
        text = fp.read_text(encoding="utf-8", errors="ignore")
        for lineno, line in enumerate(text.splitlines(), start=1):
            if rel == "docs/MASTER_PROMPT.md" and 'Never use the word "JARVIS"' in line:
                continue
            if _JARVIS_RE.search(line):
                violations.append(f"{rel}:{lineno}: {line.strip()[:80]}")
    assert violations == [], f"Forbidden legacy assistant reference found: {violations}"
