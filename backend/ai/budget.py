"""Daily token budget enforcement, SQLite response cache, and vision image downscaling."""

from __future__ import annotations

import hashlib
import io
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from PIL import Image

from backend.memory.database import DEFAULT_DB_PATH, db_session, init_db
from backend.recovery.logger import get_logger

DEFAULT_DAILY_CAPS: dict[str, int] = {
    "gemini": 500_000,
    "nvidia": 200_000,
    "groq": 200_000,
}

logger = get_logger("shadow.budget")


class BudgetExceededError(RuntimeError):
    """Raised when a provider reaches or exceeds its daily token cap."""

    def __init__(self, provider: str, used: int, cap: int) -> None:
        self.provider = provider
        self.used = used
        self.cap = cap
        self.hinglish_message = (
            f"Boss, {provider} ka daily token budget ({cap:,}) poora ho gaya hai "
            f"(used: {used:,}). Next provider pe switch kar raha hoon."
        )
        super().__init__(self.hinglish_message)


class BudgetManager:
    """SQLite-backed daily token caps and 24h prompt response cache."""

    def __init__(
        self,
        db_path: Path | None = None,
        caps: dict[str, int] | None = None,
        cache_ttl_hours: int = 24,
    ) -> None:
        self._db_path = Path(db_path) if db_path else DEFAULT_DB_PATH
        init_db(self._db_path)
        self._caps = dict(DEFAULT_DAILY_CAPS)
        if caps:
            for key, val in caps.items():
                self._caps[key.lower()] = int(val)
        self._cache_ttl_hours = max(1, int(cache_ttl_hours))

    @staticmethod
    def _today_utc() -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%d")

    def get_cap(self, provider: str) -> int | None:
        """Return configured daily token cap for a cloud provider, or None if uncapped."""
        return self._caps.get(provider.lower())

    def get_usage_today(self, provider: str, date_utc: str | None = None) -> int:
        """Return total tokens consumed today for the given provider."""
        day = date_utc or self._today_utc()
        with db_session(self._db_path) as conn:
            row = conn.execute(
                """
                SELECT COALESCE(SUM(total_tokens), 0) AS total
                FROM cost_ledger
                WHERE date_utc = ? AND provider = ?
                """,
                (day, provider.lower()),
            ).fetchone()
            return int(row["total"]) if row else 0

    def get_all_usage_today(self) -> dict[str, dict[str, Any]]:
        """Return daily usage and cap summary for all configured providers."""
        summary: dict[str, dict[str, Any]] = {}
        for provider, cap in self._caps.items():
            used = self.get_usage_today(provider)
            summary[provider] = {
                "used": used,
                "cap": cap,
                "remaining": max(0, cap - used),
            }
        return summary

    def check_budget(self, provider: str, estimated_tokens: int = 0) -> None:
        """Raise BudgetExceededError if provider is at or would exceed daily cap."""
        cap = self.get_cap(provider)
        if cap is None:
            return
        used = self.get_usage_today(provider)
        if used >= cap or (estimated_tokens > 0 and used + estimated_tokens > cap):
            raise BudgetExceededError(provider, used, cap)

    def is_near_cap(
        self,
        provider: str,
        estimated_tokens: int = 1500,
        near_cap_ratio: float = 0.90,
    ) -> bool:
        """Return True when provider is at/near daily cap or lacks headroom for estimated_tokens."""
        cap = self.get_cap(provider)
        if cap is None or cap <= 0:
            return False
        used = self.get_usage_today(provider)
        remaining = max(0, cap - used)
        return (used / float(cap)) >= near_cap_ratio or remaining < max(0, int(estimated_tokens))

    def assess_plan_review_budget(
        self,
        providers: list[str] | tuple[str, ...],
        estimated_tokens_per_check: int = 1500,
        num_llm_checks: int = 3,
        near_cap_ratio: float = 0.90,
    ) -> dict[str, Any]:
        """Determine whether cloud LLM plan-review checks fit daily token caps.

        Returns usable providers, any near-cap providers, deterministic_only flag,
        and a HUD warning when daily token budget is near-hit or exhausted.
        """
        usable: list[str] = []
        uncapped: list[str] = []
        near_cap: list[str] = []
        seen: set[str] = set()
        cloud_checked = 0
        per_check = max(1, int(estimated_tokens_per_check))
        slots_needed = max(1, int(num_llm_checks))

        for raw in providers:
            prov = str(raw).lower().strip()
            if not prov or prov in seen:
                continue
            seen.add(prov)
            if self.get_cap(prov) is None:
                uncapped.append(prov)
                continue
            cloud_checked += 1
            if self.is_near_cap(
                prov,
                estimated_tokens=per_check,
                near_cap_ratio=near_cap_ratio,
            ):
                near_cap.append(prov)
            else:
                usable.append(prov)

        # Assign each LLM review slot individually so no provider exceeds its remaining capacity.
        remaining_map: dict[str, float] = {
            p: float(max(0, (self.get_cap(p) or 0) - self.get_usage_today(p)))
            for p in usable
        }
        for p in uncapped:
            remaining_map[p] = float("inf")

        eligible_pool = [*usable, *uncapped]
        assigned_slots: list[str] = []
        cursor = 0
        for _ in range(slots_needed):
            chosen: str | None = None
            for offset in range(len(eligible_pool)):
                cand = eligible_pool[(cursor + offset) % len(eligible_pool)]
                if remaining_map[cand] >= per_check:
                    chosen = cand
                    cursor = (cursor + offset + 1) % len(eligible_pool)
                    break
            if chosen is None:
                break
            assigned_slots.append(chosen)
            if remaining_map[chosen] != float("inf"):
                remaining_map[chosen] -= per_check

        total_needed = slots_needed * per_check
        deterministic_only = (cloud_checked > 0 and len(usable) == 0 and len(uncapped) == 0) or (
            bool(eligible_pool) and len(assigned_slots) < slots_needed
        )
        if cloud_checked == 1 and near_cap and not uncapped:
            deterministic_only = True

        hud_warning: str | None = None
        if deterministic_only or near_cap:
            flagged = ", ".join(near_cap) if near_cap else ", ".join(providers)
            hud_warning = (
                f"Boss, token budget near-hit ({flagged}) — "
                "Plan Review deterministic-only fallback active hai."
            )

        return {
            "allow_llm_checks": not deterministic_only,
            "deterministic_only": deterministic_only,
            "usable_providers": usable,
            "uncapped_providers": uncapped,
            "assigned_providers": assigned_slots,
            "near_cap_providers": near_cap,
            "estimated_total_tokens": total_needed,
            "hud_warning": hud_warning,
        }

    def record_usage(
        self,
        provider: str,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        total_tokens: int | None = None,
    ) -> int:
        """Persist token consumption for today and return total_tokens recorded."""
        pt = max(0, int(prompt_tokens))
        ct = max(0, int(completion_tokens))
        tt = max(0, int(total_tokens)) if total_tokens is not None else (pt + ct)
        now = datetime.now(timezone.utc)
        with db_session(self._db_path) as conn:
            conn.execute(
                """
                INSERT INTO cost_ledger (
                    date_utc, provider, prompt_tokens, completion_tokens,
                    total_tokens, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (now.strftime("%Y-%m-%d"), provider.lower(), pt, ct, tt, now.isoformat()),
            )
        return tt

    @staticmethod
    def build_cache_key(prompt: str, provider: str, temperature: float) -> str:
        """Compute SHA-256(normalized prompt + provider + temperature)."""
        normalized = " ".join(prompt.strip().split())
        raw = f"{normalized}|{provider.lower()}|{float(temperature):.3f}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def get_cached_response(
        self,
        prompt: str,
        provider: str,
        temperature: float,
        has_tools: bool = False,
    ) -> str | None:
        """Fetch cached response if valid and not expired; bypass on tool turns."""
        if has_tools:
            return None
        key = self.build_cache_key(prompt, provider, temperature)
        now_iso = datetime.now(timezone.utc).isoformat()
        with db_session(self._db_path) as conn:
            row = conn.execute(
                """
                SELECT response_text, expires_at_utc
                FROM response_cache
                WHERE cache_key = ?
                """,
                (key,),
            ).fetchone()
            if row is None:
                return None
            if row["expires_at_utc"] <= now_iso:
                conn.execute("DELETE FROM response_cache WHERE cache_key = ?", (key,))
                return None
            return str(row["response_text"])

    def set_cached_response(
        self,
        prompt: str,
        provider: str,
        temperature: float,
        response_text: str,
        has_tools: bool = False,
    ) -> None:
        """Cache a non-tool response for configured TTL (default 24h)."""
        if has_tools or not response_text:
            return
        key = self.build_cache_key(prompt, provider, temperature)
        now = datetime.now(timezone.utc)
        expires = now + timedelta(hours=self._cache_ttl_hours)
        with db_session(self._db_path) as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO response_cache (
                    cache_key, provider, response_text, expires_at_utc, created_at_utc
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (key, provider.lower(), response_text, expires.isoformat(), now.isoformat()),
            )


def downscale_image_bytes(
    image_bytes: bytes,
    max_longest_side: int = 1024,
    output_format: str = "PNG",
) -> bytes:
    """Downscale image so its longest side is <= max_longest_side pixels before cloud upload."""
    with Image.open(io.BytesIO(image_bytes)) as img:
        w, h = img.size
        longest = max(w, h)
        if longest > max_longest_side:
            scale = max_longest_side / float(longest)
            new_size = (max(1, int(round(w * scale))), max(1, int(round(h * scale))))
            resized = img.resize(new_size, Image.Resampling.LANCZOS)
        else:
            resized = img.copy()
        buf = io.BytesIO()
        if output_format.upper() == "JPEG" and resized.mode not in ("RGB", "L"):
            resized = resized.convert("RGB")
        resized.save(buf, format=output_format)
        return buf.getvalue()
