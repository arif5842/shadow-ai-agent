"""Deterministic <200ms local fast-path intent matcher (bypasses LLM)."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import Any

import psutil

from config.config_manager import load_apps

_POLITE_PREFIX_RE = re.compile(
    r"^(?:hey\s+|hi\s+)?(?:shadow|boss|please|plz|zara|bhai)[,\s]+",
    re.IGNORECASE,
)
_AMBIGUOUS_JOINER_RE = re.compile(r"\b(?:and|then|aur|phir|also|plus)\b|&&|;", re.IGNORECASE)

_OPEN_APP_RE = re.compile(
    r"^(?:open|launch|start|run|kholo|khol\s+do|chalao|shuru\s+karo)\s+(.+)$",
    re.IGNORECASE,
)
_OPEN_APP_SUFFIX_RE = re.compile(
    r"^(.+?)\s+(?:kholo|khol\s+do|chalao|open\s+karo|launch\s+karo)$",
    re.IGNORECASE,
)
_CLOSE_APP_RE = re.compile(
    r"^(?:close|quit|exit|stop|band\s+karo|band\s+kar\s+do)\s+(.+)$",
    re.IGNORECASE,
)
_CLOSE_APP_SUFFIX_RE = re.compile(
    r"^(.+?)\s+(?:band\s+karo|band\s+kar\s+do|close\s+karo)$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class FastPathMatch:
    """Deterministic local command intent resolved without calling an LLM."""

    intent: str
    tool_name: str
    arguments: dict[str, Any]
    permission_level: int = 1  # Level 1 SAFE (reclassified via Gate 4 in Phase 5)
    matched_ms: float = 0.0


class FastPathMatcher:
    """Regex + keyword table matcher for routine, unambiguous PC commands."""

    def __init__(self, apps_map: dict[str, Any] | None = None) -> None:
        self._apps = apps_map if apps_map is not None else load_apps()
        self._alias_to_app: dict[str, str] = {}
        for app_key, spec in self._apps.items():
            self._alias_to_app[app_key.lower()] = app_key
            display = str(spec.get("display_name", "")).lower().strip()
            if display:
                self._alias_to_app[display] = app_key
            for alias in spec.get("aliases", []):
                self._alias_to_app[str(alias).lower().strip()] = app_key

    def _clean_text(self, text: str) -> str:
        cleaned = " ".join((text or "").strip().split())
        while True:
            updated = _POLITE_PREFIX_RE.sub("", cleaned).strip()
            if updated == cleaned:
                break
            cleaned = updated
        return cleaned.rstrip(".!").strip()

    def _resolve_app(self, candidate: str) -> str | None:
        key = " ".join(candidate.lower().split())
        for prefix in ("the ", "app ", "application "):
            if key.startswith(prefix):
                key = key[len(prefix) :].strip()
        for suffix in (" app", " application"):
            if key.endswith(suffix):
                key = key[: -len(suffix)].strip()
        return self._alias_to_app.get(key)

    def match(self, raw_text: str) -> FastPathMatch | None:
        """Match deterministic local commands; return None if ambiguous or non-local."""
        t0 = time.perf_counter()
        cleaned = self._clean_text(raw_text)
        if not cleaned or len(cleaned) > 96:
            return None
        if _AMBIGUOUS_JOINER_RE.search(cleaned):
            return None

        lower = cleaned.lower()

        def _done(intent: str, tool_name: str, args: dict[str, Any]) -> FastPathMatch:
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            return FastPathMatch(
                intent=intent,
                tool_name=tool_name,
                arguments=args,
                permission_level=1,
                matched_ms=elapsed_ms,
            )

        # 0. SHADOW lifecycle intents (self-only: show/open, hide HUD, graceful self-shutdown)
        if re.fullmatch(
            r"(?:(?:start|open|show|wake(?:\s+up)?|come(?:\s+back)?)\s+shadow"
            r"|come\s+shaow"
            r"|shadow\s+(?:aao|kholo|chalu\s+karo|dikhao|open|start)"
            r"|(?:wapas\s+aao|hud\s+dikhao|aao|haazir\s+ho))",
            lower,
        ):
            return _done("show_shadow", "shadow_lifecycle", {"action": "show"})

        if re.fullmatch(
            r"(?:(?:close|hide|minimize|sleep)\s+shadow"
            r"|close\s+shadoe"
            r"|shadow\s+(?:hide|minimize|sleep|chhupao)"
            r"|hud\s+(?:band\s+karo|chhupao|hide\s+karo))",
            lower,
        ):
            return _done("close_shadow", "shadow_lifecycle", {"action": "hide_hud"})

        if re.fullmatch(
            r"(?:(?:shut\s*down|exit|quit|stop|terminate)\s+shadow"
            r"|shadow\s+(?:shut\s*down|exit|quit|stop|band\s+karo|band\s+kar\s+do)"
            r"|(?:khud\s+ko\s+band\s+karo|band\s+ho\s+jao|band\s+karo|band\s+kar\s+do))",
            lower,
        ):
            return _done("shutdown_shadow", "shadow_lifecycle", {"action": "shutdown"})

        # 1. Lock PC
        if re.fullmatch(
            r"(?:lock\s+(?:pc|computer|screen|laptop|system)|pc\s+lock\s+karo|screen\s+lock\s+karo)",
            lower,
        ):
            return _done("lock_pc", "media_control", {"action": "lock_pc"})

        # 2. Local screenshot capture ONLY (never cloud upload)
        if re.fullmatch(
            r"(?:(?:take|capture)\s+(?:a\s+)?(?:full\s+(?:screen|window)\s+)?)?screenshot"
            r"(?:\s+(?:full\s+(?:screen|window)\s*(?:ka|kaa)?|of\s+screen))?"
            r"(?:\s+(?:lo|lelo|capture\s+karo|save\s+karo|nikalo))?"
            r"(?:\s+(?:full\s+(?:screen|window)\s*(?:ka|kaa)?))?"
            r"|capture\s+(?:full\s+)?screen"
            r"|(?:full\s+(?:screen|window)\s+(?:ka|kaa)\s+)?screenshot\s+(?:lo|lelo|save\s+karo)",
            lower,
        ):
            save_local = "save" in lower
            return _done(
                "screenshot_local",
                "capture_screen",
                {"monitor_index": 1, "save_to_workspace": save_local},
            )

        # 3. PC Stats (CPU / RAM / Disk / Battery)
        if re.fullmatch(
            r"(?:(?:show|get|check)\s+)?(?:pc\s+stats|system\s+stats|cpu\s+ram|pc\s+stats\s+dikhao|system\s+status|battery\s+status)",
            lower,
        ):
            return _done("pc_stats", "get_pc_stats", {})

        # 3b. Daily Token Budget / Remaining Quota Summary
        if re.search(
            r"(?:kitne\s+(?:points|tokens|token|credits?|limit)\s+(?:baki|remaining)|"
            r"(?:token|points|quota|api)\s+(?:budget|balance|limit|usage)\b)",
            lower,
        ):
            return _done("token_budget", "token_budget", {})

        # 3c. Voice On / Off toggle ("sirf text karo" vs "bol kar batao")
        if re.fullmatch(
            r"(?:(?:abhi\s+)?(?:sirf|only)\s+text(?:\s+mein)?(?:\s+(?:karo|reply\s+karo|message\s+karo|batao))?"
            r"|text\s+only(?:\s+mode)?"
            r"|(?:voice|tts|bolna|audio|sound)\s+(?:band|off|mute|stop)(?:\s+karo|\s+kar\s+do)?"
            r"|(?:mute|disable)\s+(?:voice|tts|audio)|chup\s+raho)",
            lower,
        ):
            return _done("voice_off", "voice_control", {"enabled": False})

        if re.fullmatch(
            r"(?:(?:voice|tts|audio|sound)\s+(?:on|start|chalu|enable)(?:\s+karo|\s+kar\s+do)?"
            r"|(?:unmute|enable)\s+(?:voice|tts|audio)"
            r"|(?:bol\s+(?:kar|ke)|speak(?:\s+mode)?)\s*(?:batao|answer\s+karo|reply\s+karo|bolo|on\s+karo)?)",
            lower,
        ):
            return _done("voice_on", "voice_control", {"enabled": True})

        # 3d. Voice / mic hearing & speaking capability check
        cleaned_q = lower.rstrip("?।!.").strip()
        if re.fullmatch(
            r"(?:(?:kya\s+)?(?:tumhe|tumko|aapko|tujhe)?\s*meri\s+(?:aawaz|awaz|awaaz|voice)\s+"
            r"(?:aa\s+rahi\s+hai|sunai\s+de\s+rahi\s+hai|sun\s+sakte\s+ho|mil\s+rahi\s+hai)"
            r"|(?:kya\s+)?(?:tum|aap)\s+(?:meri\s+)?(?:aawaz|awaz|awaaz|voice|mujhe)\s+"
            r"(?:sun\s+sakte\s+ho|sun\s+rahe\s+ho|bol\s+sakte\s+ho)"
            r"|क्या\s+(?:तुम्हें|तुमको|आपको)\s+(?:मेरी\s+)?(?:आवाज|आवाज़)\s+(?:आ\s+रही\s+है|सुनाई\s+दे\s+रही\s+है)"
            r"|क्या\s+तुम\s+(?:सुन|बोल)\s+सकते\s+हो"
            r"|मेरी\s+(?:आवाज|आवाज़)\s+आ\s+रही\s+है"
            r"|(?:can|do)\s+you\s+(?:hear\s+me|speak|listen)"
            r"|(?:are\s+you\s+listening|(?:voice|mic)\s+(?:check|status|test)))",
            cleaned_q,
        ):
            return _done("voice_status", "voice_control", {"action": "status"})

        # 4. Volume up / down / mute
        if re.fullmatch(
            r"(?:volume\s+up|increase\s+volume|awaaz\s+badhao|volume\s+badhao|louder)",
            lower,
        ):
            return _done("volume_up", "media_control", {"action": "volume_up", "steps": 2})

        if re.fullmatch(
            r"(?:volume\s+down|decrease\s+volume|awaaz\s+kam\s+karo|volume\s+kam\s+karo|quieter)",
            lower,
        ):
            return _done("volume_down", "media_control", {"action": "volume_down", "steps": 2})

        if re.fullmatch(
            r"(?:mute|unmute|mute\s+volume|awaaz\s+band\s+karo|volume\s+mute\s+karo)",
            lower,
        ):
            return _done("mute", "media_control", {"action": "mute"})

        # 5. Media play / pause / next / prev
        if re.fullmatch(
            r"(?:play|pause|play\s*/?\s*pause|resume\s+music|pause\s+music|gaana\s+(?:chalao|roko))",
            lower,
        ):
            return _done("play_pause", "media_control", {"action": "play_pause"})

        if re.fullmatch(
            r"(?:next\s+(?:track|song)|skip\s+(?:track|song)|agla\s+gaana)",
            lower,
        ):
            return _done("next_track", "media_control", {"action": "next_track"})

        if re.fullmatch(
            r"(?:prev(?:ious)?\s+(?:track|song)|pichla\s+gaana)",
            lower,
        ):
            return _done("prev_track", "media_control", {"action": "prev_track"})

        # Questions that don't match explicit stats above should go to LLM
        if "?" in raw_text:
            return None

        # 6. Open validated http/https URLs or quick web shortcuts
        _url_shortcuts = {
            "youtube": "youtube",
            "yt": "youtube",
            "google": "google",
            "gmail": "gmail",
            "whatsapp web": "whatsapp_web",
            "whatsapp_web": "whatsapp_web",
            "tradingview": "tradingview",
            "trading view": "tradingview",
        }
        for regex in (_OPEN_APP_RE, _OPEN_APP_SUFFIX_RE):
            m = regex.match(cleaned)
            if m:
                raw_target = " ".join(m.group(1).strip().split())
                lower_target = raw_target.lower()
                if lower_target in _url_shortcuts:
                    return _done("open_url", "open_url", {"url": _url_shortcuts[lower_target]})
                if lower_target.startswith(("http://", "https://")):
                    return _done("open_url", "open_url", {"url": raw_target})

        # 7. Open / Close allowlisted apps
        for regex in (_OPEN_APP_RE, _OPEN_APP_SUFFIX_RE):
            m = regex.match(cleaned)
            if m:
                app_key = self._resolve_app(m.group(1))
                if app_key:
                    return _done("open_app", "open_app", {"app_name": app_key})

        for regex in (_CLOSE_APP_RE, _CLOSE_APP_SUFFIX_RE):
            m = regex.match(cleaned)
            if m:
                app_key = self._resolve_app(m.group(1))
                if app_key:
                    return _done("close_app", "close_app", {"app_name": app_key})

        return None


def get_local_pc_stats_summary() -> tuple[dict[str, Any], str]:
    """Read live CPU/RAM/disk/battery metrics in milliseconds without an LLM."""
    vm = psutil.virtual_memory()
    disk = psutil.disk_usage("C:\\")
    battery = psutil.sensors_battery()
    cpu = psutil.cpu_percent(interval=None)
    stats = {
        "cpu_percent": cpu,
        "ram_used_mb": round(vm.used / (1024 * 1024), 1),
        "ram_available_mb": round(vm.available / (1024 * 1024), 1),
        "ram_percent": vm.percent,
        "disk_free_gb": round(disk.free / (1024 ** 3), 2),
        "battery_percent": battery.percent if battery else None,
    }
    bat_txt = f", Battery {round(battery.percent)}%" if battery else ""
    reply = (
        f"Boss, CPU {cpu}% aur RAM {vm.percent}% "
        f"({round(vm.available / (1024 ** 3), 2)} GB free), "
        f"C: drive {stats['disk_free_gb']} GB free{bat_txt}."
    )
    return stats, reply
