"""SHADOW AI brain: mode routing, exponential-backoff failover, and context handoff."""

from __future__ import annotations

import asyncio
import json
import random
import re
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from backend.ai.adapters import (
    AdapterResponse,
    GeminiAdapter,
    GroqAdapter,
    NvidiaAdapter,
    OllamaAdapter,
    ProviderAdapter,
    ProviderError,
)
from backend.ai.budget import BudgetExceededError, BudgetManager
from backend.ai.ollama_manager import OllamaManager
from backend.ai.prompts import build_system_prompt
from backend.ai.tool_schema import (
    ParsedToolCall,
    ToolValidationError,
    error_envelope,
    format_react_catalog,
    get_openai_tools,
    validate_tool_call_gates_1_2,
)
from backend.recovery.logger import get_logger
from config.config_manager import ConfigManager

logger = get_logger("shadow.brain")

CLOUD_PROVIDERS = ("gemini", "nvidia", "groq")
SleepFn = Callable[[float], Awaitable[None]]
StepCallback = Callable[[dict[str, Any]], Awaitable[None] | None]

PLAN_STEP_START = "PLAN_STEP_START"
PLAN_STEP_VERIFIED = "PLAN_STEP_VERIFIED"
PLAN_STEP_FAILED = "PLAN_STEP_FAILED"
MAX_SILENT_RETRIES = 2

_COMPLETION_CLAIM_RE = re.compile(
    r"\b(done|completed|finished|fixed|ho\s+gaya|complete\s+ho\s+gaya)\b",
    re.IGNORECASE,
)


@dataclass
class BrainResult:
    """Result of a Brain turn including provider metadata and switch notices."""

    ok: bool
    provider: str
    model: str
    mode: str
    text: str
    cached: bool = False
    switch_notices: list[str] = field(default_factory=list)
    validated_tool_calls: list[ParsedToolCall] = field(default_factory=list)
    tool_errors: list[dict[str, Any]] = field(default_factory=list)
    context_snapshot: list[dict[str, Any]] = field(default_factory=list)
    plan_steps: list[str] = field(default_factory=list)


@dataclass
class HumanLoopResult:
    """Result of Section 20 sequential THINK->PLAN->ACT->OBSERVE->VERIFY->REPORT execution."""

    ok: bool
    status: str
    plan: list[str]
    plan_emitted_before_act: bool
    steps: list[dict[str, Any]]
    events: list[dict[str, Any]]
    retries_used: int
    stopped_on_step: str | None
    self_check: dict[str, Any]
    report_text: str


class ShadowBrain:
    """Orchestrates AI provider selection, retries, failover, and budget/cache enforcement."""

    def __init__(
        self,
        config_manager: ConfigManager | None = None,
        budget_manager: BudgetManager | None = None,
        adapters: dict[str, ProviderAdapter] | None = None,
        sleep_fn: SleepFn | None = None,
        rng: random.Random | None = None,
        step_callback: StepCallback | None = None,
    ) -> None:
        self.config_manager = config_manager or ConfigManager()
        caps = self.config_manager.get("ai.budgets", {})
        ttl = int(self.config_manager.get("ai.cache_ttl_hours", 24))
        self.budget = budget_manager or BudgetManager(caps=caps, cache_ttl_hours=ttl)

        if adapters is not None:
            self.adapters = dict(adapters)
        else:
            ollama_url = str(
                self.config_manager.get("ai.ollama.base_url", "http://127.0.0.1:11434")
            )
            idle_s = int(self.config_manager.get("ai.ollama.idle_unload_seconds", 300))
            ollama_mgr = OllamaManager(base_url=ollama_url, idle_unload_seconds=idle_s)
            models_cfg = self.config_manager.get("ai.models", {}) or {}
            gem_cfg = models_cfg.get("gemini", {})
            nvi_cfg = models_cfg.get("nvidia", {})
            groq_cfg = models_cfg.get("groq", {})
            self.adapters = {
                "gemini": GeminiAdapter(
                    primary_model=gem_cfg.get("primary", "gemini-2.5-flash"),
                    fallback_model=gem_cfg.get("fallback", "gemini-2.5-flash-lite"),
                ),
                "nvidia": NvidiaAdapter(
                    default_model=nvi_cfg.get(
                        "primary", "nvidia/nemotron-3.5-lightning-30b-a3b"
                    )
                ),
                "groq": GroqAdapter(
                    default_model=groq_cfg.get("primary", "llama-3.3-70b-versatile")
                ),
                "ollama": OllamaAdapter(ollama_manager=ollama_mgr, base_url=ollama_url),
            }

        self._sleep: SleepFn = sleep_fn or asyncio.sleep
        self._rng = rng or random.Random()
        self._auth_failures: dict[str, int] = {}
        self._session_skipped: set[str] = set()
        self.switch_history: list[dict[str, str]] = []
        self._step_callback: StepCallback | None = step_callback

    def set_step_callback(self, callback: StepCallback | None) -> None:
        """Attach or clear the WebSocket step-event callback."""
        self._step_callback = callback

    async def emit_step_event(
        self,
        event_type: str,
        step_index: int,
        step_id: str,
        title: str,
        status: str,
        detail: str = "",
        plan: list[str] | None = None,
        step_callback: StepCallback | None = None,
    ) -> dict[str, Any]:
        """Emit PLAN_STEP_START / PLAN_STEP_VERIFIED / PLAN_STEP_FAILED event payload."""
        payload: dict[str, Any] = {
            "type": event_type,
            "event": event_type,
            "step_index": step_index,
            "step_id": step_id,
            "title": title,
            "status": status,
            "detail": detail,
        }
        if plan is not None:
            payload["plan"] = list(plan)

        cb = step_callback or self._step_callback
        if cb is not None:
            try:
                maybe_coro = cb(payload)
                if asyncio.iscoroutine(maybe_coro) or hasattr(maybe_coro, "__await__"):
                    await maybe_coro
            except Exception as exc:
                logger.warning("Step callback delivery error for %s: %s", event_type, exc)
        return payload

    @staticmethod
    def extract_plan_steps(
        response_text: str,
        tool_calls: list[ParsedToolCall] | None = None,
    ) -> list[str]:
        """Extract numbered plan lines from text, or derive ordered tool step titles."""
        steps: list[str] = []
        for match in re.finditer(r"(?:^|\s)(\d+)\)\s*([^\n]+)", response_text or ""):
            item = match.group(2).strip()
            if item:
                steps.append(item)
        if not steps and tool_calls:
            for tc in tool_calls:
                steps.append(f"Run {tc.tool_name}")
        return steps

    @staticmethod
    def self_check_report(
        claimed_reply: str,
        step_records: list[dict[str, Any]] | dict[str, str],
    ) -> dict[str, Any]:
        """Block reporting 'done'/'completed'/'fixed' if any required plan step is unverified."""
        if isinstance(step_records, dict):
            unverified = [
                sid for sid, st in step_records.items() if str(st).upper() != "VERIFIED"
            ]
        else:
            unverified = [
                str(s.get("step_id", idx + 1))
                for idx, s in enumerate(step_records)
                if str(s.get("status", "PENDING")).upper() != "VERIFIED"
            ]

        claims_done = bool(_COMPLETION_CLAIM_RE.search(claimed_reply or ""))
        if unverified and claims_done:
            reason = (
                "Self-check blocked 'done' claim because unverified steps remain: "
                + ", ".join(unverified)
            )
            return {
                "ok": False,
                "blocked": True,
                "unverified_steps": unverified,
                "reason": reason,
                "safe_reply": (
                    f"Status: Partial\n"
                    f"Boss, task abhi complete nahi maana ja sakta kyunki steps "
                    f"[{', '.join(unverified)}] VERIFIED nahi hain."
                ),
            }
        return {
            "ok": True,
            "blocked": False,
            "unverified_steps": unverified,
            "reason": "",
            "safe_reply": claimed_reply,
        }

    async def execute_human_loop(
        self,
        plan_steps: list[dict[str, Any]],
        step_executor: Callable[[dict[str, Any]], Awaitable[Any] | Any],
        verify_fn: Callable[[dict[str, Any], Any], Awaitable[bool] | bool] | None = None,
        plan_emitter: Callable[[list[str]], Awaitable[None] | None] | None = None,
        step_callback: StepCallback | None = None,
        state_manager: Any = None,
        task_id: str | None = None,
        max_silent_retries: int = MAX_SILENT_RETRIES,
    ) -> HumanLoopResult:
        """Run Section 20 sequential THINK->PLAN->ACT->OBSERVE->VERIFY->REPORT execution."""
        if not plan_steps:
            report = (
                "Status: Blocked\n"
                "What I did: None\n"
                "Result: Plan empty hai — koi step execute nahi kiya.\n"
                "Next: Boss, clear step plan confirm karein."
            )
            self_check = self.self_check_report(report, [{"step_id": "plan", "status": "PENDING"}])
            return HumanLoopResult(
                ok=False,
                status="Blocked",
                plan=[],
                plan_emitted_before_act=False,
                steps=[],
                events=[],
                retries_used=0,
                stopped_on_step=None,
                self_check=self_check,
                report_text=self_check["safe_reply"],
            )

        effective_retries = min(max(0, int(max_silent_retries)), MAX_SILENT_RETRIES)
        plan_titles = [
            str(s.get("title") or s.get("step_id") or f"Step {i + 1}")
            for i, s in enumerate(plan_steps)
        ]

        # Stage 2 (PLAN): Emit full numbered plan BEFORE the first tool call.
        if plan_emitter is not None:
            emitted = plan_emitter(list(plan_titles))
            if asyncio.iscoroutine(emitted) or hasattr(emitted, "__await__"):
                await emitted

        events: list[dict[str, Any]] = []
        step_results: list[dict[str, Any]] = [
            {
                "step_id": str(s.get("step_id") or f"step_{idx + 1}"),
                "title": str(s.get("title") or f"Step {idx + 1}"),
                "status": "PENDING",
                "attempts": 0,
                "error": None,
            }
            for idx, s in enumerate(plan_steps)
        ]
        total_retries = 0
        stopped_on_step: str | None = None

        for idx, raw_step in enumerate(plan_steps):
            step_id = step_results[idx]["step_id"]
            title = step_results[idx]["title"]
            idem_key = str(raw_step.get("idempotency_key") or f"{task_id or 'loop'}:{step_id}")

            if state_manager is not None and task_id:
                state_manager.set_step_status(
                    task_id, step_id, "ATTEMPTED", idempotency_key=idem_key
                )

            start_ev = await self.emit_step_event(
                PLAN_STEP_START,
                step_index=idx + 1,
                step_id=step_id,
                title=title,
                status="ATTEMPTED",
                detail=f"Step {idx + 1} shuru: {title}",
                plan=plan_titles if idx == 0 else None,
                step_callback=step_callback,
            )
            events.append(start_ev)
            step_results[idx]["status"] = "ATTEMPTED"

            verified = False
            last_error = ""
            last_outcome: Any = None
            action_completed = False
            attempts_allowed = 1 + effective_retries  # 1 initial + max 2 silent retries

            for attempt_idx in range(attempts_allowed):
                step_results[idx]["attempts"] = attempt_idx + 1
                if attempt_idx > 0:
                    total_retries += 1
                try:
                    # Do not repeat an already-completed side-effecting action when only verification failed
                    if not action_completed or bool(raw_step.get("idempotent_replay")):
                        out = step_executor(raw_step)
                        if asyncio.iscoroutine(out) or hasattr(out, "__await__"):
                            out = await out
                        last_outcome = out
                        if isinstance(out, dict):
                            if out.get("ok") is True and not out.get("error"):
                                action_completed = True
                        elif out is not None and out is not False:
                            action_completed = True

                    if verify_fn is not None:
                        v = verify_fn(raw_step, last_outcome)
                        if asyncio.iscoroutine(v) or hasattr(v, "__await__"):
                            v = await v
                        verified = bool(v)
                    elif isinstance(last_outcome, dict):
                        verified = (last_outcome.get("ok") is True) and not last_outcome.get("error")
                    else:
                        verified = bool(last_outcome)

                    if verified:
                        break
                    last_error = (
                        str(last_outcome.get("error") or "verification failed")
                        if isinstance(last_outcome, dict)
                        else "verification returned False"
                    )
                except Exception as exc:
                    last_error = str(exc) or type(exc).__name__
                    verified = False

            if verified:
                step_results[idx]["status"] = "VERIFIED"
                step_results[idx]["result"] = last_outcome
                if state_manager is not None and task_id:
                    state_manager.set_step_status(
                        task_id,
                        step_id,
                        "VERIFIED",
                        idempotency_key=idem_key,
                        result=last_outcome,
                    )
                ok_ev = await self.emit_step_event(
                    PLAN_STEP_VERIFIED,
                    step_index=idx + 1,
                    step_id=step_id,
                    title=title,
                    status="VERIFIED",
                    detail=f"Step {idx + 1} done: {title}",
                    step_callback=step_callback,
                )
                events.append(ok_ev)
            else:
                step_results[idx]["status"] = "FAILED"
                step_results[idx]["error"] = last_error or "unknown failure"
                stopped_on_step = step_id
                if state_manager is not None and task_id:
                    state_manager.set_step_status(
                        task_id,
                        step_id,
                        "FAILED",
                        idempotency_key=idem_key,
                        error=step_results[idx]["error"],
                    )
                fail_ev = await self.emit_step_event(
                    PLAN_STEP_FAILED,
                    step_index=idx + 1,
                    step_id=step_id,
                    title=title,
                    status="FAILED",
                    detail=f"Step {idx + 1} failed: {step_results[idx]['error']}",
                    step_callback=step_callback,
                )
                events.append(fail_ev)
                # Strict sequential gating: Step N+1 MUST NOT run if Step N is not VERIFIED.
                break

        all_verified = all(s["status"] == "VERIFIED" for s in step_results)
        status_label = "Done" if all_verified else ("Partial" if any(s["status"] == "VERIFIED" for s in step_results) else "Blocked")
        verified_lines = [
            f"{i + 1}) {s['title']}"
            for i, s in enumerate(step_results)
            if s["status"] == "VERIFIED"
        ]
        if all_verified:
            raw_report = (
                f"Status: Done\n"
                f"What I did: {'; '.join(verified_lines)}\n"
                f"Result: All {len(step_results)} steps VERIFIED.\n"
                f"Next: Awaiting Boss's next command."
            )
        else:
            failed_step = next((s for s in step_results if s["status"] == "FAILED"), None)
            err_detail = failed_step["error"] if failed_step else "step verification incomplete"
            raw_report = (
                f"Status: {status_label}\n"
                f"What I did: {'; '.join(verified_lines) if verified_lines else 'None'}\n"
                f"Result: Step '{stopped_on_step}' failed after {effective_retries} retries: {err_detail}\n"
                f"Next: Boss, error check karke batayein kaise proceed karein."
            )

        self_check = self.self_check_report(raw_report, step_results)
        return HumanLoopResult(
            ok=all_verified and self_check["ok"],
            status=status_label,
            plan=plan_titles,
            plan_emitted_before_act=True,
            steps=step_results,
            events=events,
            retries_used=total_retries,
            stopped_on_step=stopped_on_step,
            self_check=self_check,
            report_text=self_check["safe_reply"],
        )

    def update_provider_key(self, provider: str, api_key: str) -> None:
        """Hot-reload API key on an adapter and clear session auth-skip state."""
        adapter = self.adapters.get(provider)
        if adapter is not None and hasattr(adapter, "set_api_key"):
            adapter.set_api_key(api_key)
        self._auth_failures[provider] = 0
        self._session_skipped.discard(provider)

    async def maybe_unload_idle_ollama(self) -> bool:
        """Unload local Ollama model via keep_alive=0 if idle > 5 min."""
        ollama_adapter = self.adapters.get("ollama")
        if ollama_adapter is not None and hasattr(ollama_adapter, "manager"):
            return await ollama_adapter.manager.maybe_unload_if_idle()
        return False

    async def unload_ollama_now(self) -> bool:
        """Immediately unload local Ollama model via keep_alive=0 (on task completion/exit)."""
        ollama_adapter = self.adapters.get("ollama")
        if ollama_adapter is not None and hasattr(ollama_adapter, "manager"):
            return await ollama_adapter.manager.unload_model()
        return False

    def _candidate_chain(self, mode: str) -> list[str]:
        priority = list(
            self.config_manager.get(
                "ai.provider_priority", ["gemini", "nvidia", "groq", "ollama"]
            )
        )
        if mode == "ONLINE":
            chain = [p for p in priority if p in CLOUD_PROVIDERS]
        elif mode == "OFFLINE":
            chain = ["ollama"]
        else:  # AUTOMATIC
            chain = priority
        return [p for p in chain if p in self.adapters and p not in self._session_skipped]

    def _compute_backoff(self, attempt: int, base: float = 1.0, cap: float = 30.0) -> float:
        exp = min(cap, base * (2 ** attempt))
        jitter = self._rng.uniform(0.0, exp * 0.25)
        return min(cap, exp + jitter)

    @staticmethod
    def _serialize_context(
        history: list[dict[str, Any]],
        user_message: str,
        system_prompt: str,
    ) -> list[dict[str, Any]]:
        """Serialize normalized conversation + tool history for lossless provider handoff."""
        ctx: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}]
        for item in history:
            role = str(item.get("role", "user"))
            content = item.get("content", "")
            if not isinstance(content, str):
                content = json.dumps(content, ensure_ascii=False)
            ctx.append({"role": role, "content": content})
        ctx.append({"role": "user", "content": user_message})
        return deepcopy(ctx)

    def _validate_response_tools(
        self, resp: AdapterResponse
    ) -> tuple[list[ParsedToolCall], list[dict[str, Any]]]:
        validated: list[ParsedToolCall] = []
        errors: list[dict[str, Any]] = []

        if resp.react_parse_error:
            errors.append(error_envelope("unknown", f"Gate 1 failed: {resp.react_parse_error}"))

        for raw_tc in resp.tool_calls:
            try:
                parsed = validate_tool_call_gates_1_2(
                    tool_name=raw_tc.tool_name,
                    raw_arguments=raw_tc.arguments,
                )
                validated.append(parsed)
            except ToolValidationError as exc:
                errors.append(error_envelope(exc.tool_name, f"{exc.gate} failed: {exc.message}"))
        return validated, errors

    async def generate(
        self,
        user_message: str,
        history: list[dict[str, Any]] | None = None,
        enable_tools: bool = False,
        temperature: float = 0.4,
    ) -> BrainResult:
        """Route a turn across configured providers with retry, budget, and failover."""
        mode = str(self.config_manager.get("mode", "OFFLINE")).upper()
        language = str(self.config_manager.get("language", "hinglish"))
        candidates = self._candidate_chain(mode)
        conv_history = list(history or [])

        if not candidates:
            if mode == "ONLINE":
                empty_msg = (
                    "Boss, ONLINE mode mein cloud API keys configured nahi hain "
                    "(Phase 5 mein set hongi) — offline AI chat ke liye OFFLINE mode select karo. "
                    "Text-only mode active hai."
                )
            else:
                empty_msg = "Boss, koi AI provider available nahi hai — text-only mode active hai."
            return BrainResult(
                ok=False,
                provider="local-text-only",
                model="none",
                mode=mode,
                text=empty_msg,
            )

        switch_notices: list[str] = []
        last_failure_reason = ""
        previous_provider: str | None = None

        for idx, provider_name in enumerate(candidates):
            adapter = self.adapters[provider_name]
            is_react = not adapter.supports_tools()
            sys_prompt = build_system_prompt(
                language=language,
                mode=mode,
                include_react_tools=(enable_tools and is_react),
                tool_catalog_text=format_react_catalog() if (enable_tools and is_react) else "",
            )
            messages = self._serialize_context(conv_history, user_message, sys_prompt)
            native_tools = get_openai_tools() if (enable_tools and not is_react) else None

            if previous_provider is not None and last_failure_reason:
                notice = (
                    f"Boss, {previous_provider} se {provider_name} pe switch kar raha hoon "
                    f"kyunki {last_failure_reason}."
                )
                switch_notices.append(notice)
                self.switch_history.append(
                    {"from": previous_provider, "to": provider_name, "reason": last_failure_reason}
                )
                logger.warning(
                    "Provider switch %s -> %s: %s",
                    previous_provider,
                    provider_name,
                    last_failure_reason,
                )

            # Skip unconfigured cloud adapters cleanly before hitting 401/403
            if provider_name in CLOUD_PROVIDERS and not await adapter.health_check():
                previous_provider = provider_name
                last_failure_reason = (
                    "API key abhi load nahi hai (Phase 5 Credential Manager mein activate hogi)"
                )
                continue

            # Check daily token budget before calling cloud provider
            if provider_name in CLOUD_PROVIDERS:
                try:
                    self.budget.check_budget(provider_name)
                except BudgetExceededError as exc:
                    switch_notices.append(exc.hinglish_message)
                    previous_provider = provider_name
                    last_failure_reason = "daily token budget poora ho gaya"
                    continue

            # Check 24h response cache (bypassed when tools are enabled)
            cache_prompt = json.dumps(messages, ensure_ascii=False)
            cached_text = self.budget.get_cached_response(
                prompt=cache_prompt,
                provider=provider_name,
                temperature=temperature,
                has_tools=enable_tools,
            )
            if cached_text is not None:
                return BrainResult(
                    ok=True,
                    provider=provider_name,
                    model="cached",
                    mode=mode,
                    text=cached_text,
                    cached=True,
                    switch_notices=switch_notices,
                    context_snapshot=messages,
                )

            # Transient retry loop: base 1s, cap 30s, max 3 attempts
            max_attempts = 3
            provider_failed = False
            for attempt in range(max_attempts):
                try:
                    resp = await adapter.chat(
                        messages=messages,
                        tools=native_tools,
                        temperature=temperature,
                    )
                    self._auth_failures[provider_name] = 0
                    if provider_name in CLOUD_PROVIDERS:
                        self.budget.record_usage(
                            provider=provider_name,
                            prompt_tokens=resp.prompt_tokens,
                            completion_tokens=resp.completion_tokens,
                            total_tokens=resp.total_tokens,
                        )
                    validated_calls, tool_errors = self._validate_response_tools(resp)
                    extracted_plan = self.extract_plan_steps(resp.text, validated_calls)
                    if not enable_tools and resp.text:
                        self.budget.set_cached_response(
                            prompt=cache_prompt,
                            provider=provider_name,
                            temperature=temperature,
                            response_text=resp.text,
                            has_tools=False,
                        )
                    return BrainResult(
                        ok=True,
                        provider=provider_name,
                        model=resp.model,
                        mode=mode,
                        text=resp.text,
                        cached=False,
                        switch_notices=switch_notices,
                        validated_tool_calls=validated_calls,
                        tool_errors=tool_errors,
                        context_snapshot=messages,
                        plan_steps=extracted_plan,
                    )
                except ProviderError as err:
                    if err.kind == "auth":
                        fails = self._auth_failures.get(provider_name, 0) + 1
                        self._auth_failures[provider_name] = fails
                        if fails >= 2:
                            self._session_skipped.add(provider_name)
                            logger.error(
                                "Skipping provider %s for session after 2 consecutive auth failures.",
                                provider_name,
                            )
                        previous_provider = provider_name
                        last_failure_reason = "authentication fail hui (401/403)"
                        provider_failed = True
                        break
                    if err.kind == "quota":
                        previous_provider = provider_name
                        last_failure_reason = "quota khatam ho gaya"
                        provider_failed = True
                        break
                    if err.kind == "unavailable":
                        previous_provider = provider_name
                        last_failure_reason = str(err)
                        provider_failed = True
                        break
                    if err.retryable and attempt < max_attempts - 1:
                        delay = self._compute_backoff(attempt)
                        logger.info(
                            "Retrying %s (attempt %d/%d) after %.2fs (%s)",
                            provider_name,
                            attempt + 1,
                            max_attempts,
                            delay,
                            err.kind,
                        )
                        await self._sleep(delay)
                        continue
                    previous_provider = provider_name
                    last_failure_reason = f"repeated {err.kind} error"
                    provider_failed = True
                    break

            if provider_failed and idx == len(candidates) - 1:
                break

        if mode == "OFFLINE":
            msg = f"Boss, Ollama available nahi hai — text-only mode. ({last_failure_reason})"
        else:
            msg = (
                "Boss, sabhi configured AI providers abhi fail ho gaye "
                f"({last_failure_reason or 'unavailable'}). Offline text-only mode active hai."
            )
        return BrainResult(
            ok=False,
            provider="local-text-only",
            model="none",
            mode=mode,
            text=msg,
            switch_notices=switch_notices,
        )
