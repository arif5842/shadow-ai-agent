"""Unified AI provider adapters for Gemini, NVIDIA NIM, Groq, and local Ollama."""

from __future__ import annotations

import asyncio
import json
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, AsyncIterator

import httpx

from backend.ai.ollama_manager import CHAT_MODEL_PRIMARY, OllamaManager, is_model_size_allowed
from backend.ai.tool_schema import ToolValidationError, gate1_parse_react
from backend.recovery.logger import get_logger

logger = get_logger("shadow.adapters")


@dataclass
class RawToolCall:
    """Unvalidated tool call emitted by an AI provider before Gate 1-6 pipeline."""

    tool_name: str
    arguments: str | dict[str, Any]
    raw_format: str = "native_json"  # "native_json" | "react_xml"


@dataclass
class AdapterResponse:
    """Normalized response returned by every ProviderAdapter."""

    provider: str
    model: str
    text: str = ""
    tool_calls: list[RawToolCall] = field(default_factory=list)
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    react_parse_error: str | None = None


class ProviderError(RuntimeError):
    """Structured provider failure used by Brain failover logic."""

    def __init__(
        self,
        provider: str,
        kind: str,
        message: str,
        status_code: int | None = None,
        retryable: bool = False,
    ) -> None:
        super().__init__(message)
        self.provider = provider
        self.kind = kind  # auth | quota | rate_limit | timeout | server | network | unavailable
        self.status_code = status_code
        self.retryable = retryable


def classify_http_error(provider: str, status_code: int, body: str = "") -> ProviderError:
    """Map HTTP status codes into structured ProviderError kinds."""
    lower = body.lower()
    if status_code in (401, 403):
        return ProviderError(
            provider, "auth", f"HTTP {status_code} authentication error.", status_code, False
        )
    if status_code == 429:
        if "quota" in lower or "exhausted" in lower or "insufficient" in lower:
            return ProviderError(
                provider, "quota", "Provider quota exhausted (HTTP 429).", status_code, False
            )
        return ProviderError(
            provider, "rate_limit", "Rate limit hit (HTTP 429).", status_code, True
        )
    if 500 <= status_code < 600:
        return ProviderError(
            provider, "server", f"Server error HTTP {status_code}.", status_code, True
        )
    return ProviderError(
        provider, "unavailable", f"HTTP {status_code} request failed.", status_code, False
    )


class ProviderAdapter(ABC):
    """Abstract interface implemented by all SHADOW AI providers."""

    name: str

    @abstractmethod
    async def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        temperature: float = 0.4,
        model: str | None = None,
    ) -> AdapterResponse:
        """Send a non-streaming chat completion request."""

    @abstractmethod
    async def chat_stream(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        temperature: float = 0.4,
        model: str | None = None,
    ) -> AsyncIterator[str]:
        """Yield incremental text chunks from a streaming chat request."""

    @abstractmethod
    async def health_check(self) -> bool:
        """Return True if the provider is configured and reachable."""

    @abstractmethod
    def supports_tools(self) -> bool:
        """Return True if the provider supports native JSON tool calling."""

    @abstractmethod
    def context_window(self) -> int:
        """Return maximum context window in tokens."""


class GeminiAdapter(ProviderAdapter):
    """Google Gemini adapter using google-genai SDK (the only permitted vendor SDK)."""

    name = "gemini"

    def __init__(
        self,
        api_key: str = "",
        primary_model: str = "gemini-3.5-flash-lite",
        fallback_model: str = "gemini-3.1-flash-lite",
        timeout_s: float = 30.0,
    ) -> None:
        self._api_key = api_key
        self.primary_model = primary_model
        self.fallback_model = fallback_model
        self.timeout_s = timeout_s

    def set_api_key(self, api_key: str) -> None:
        self._api_key = api_key

    def supports_tools(self) -> bool:
        return True

    def context_window(self) -> int:
        return 1_000_000

    async def health_check(self) -> bool:
        return bool(self._api_key.strip())

    def _build_client(self) -> Any:
        if not self._api_key.strip():
            raise ProviderError(self.name, "auth", "Gemini API key not configured.", 401, False)
        from google import genai

        return genai.Client(api_key=self._api_key)

    @staticmethod
    def _convert_messages(
        messages: list[dict[str, Any]],
    ) -> tuple[str | None, list[Any]]:
        from google.genai import types

        system_parts: list[str] = []
        contents: list[Any] = []
        for msg in messages:
            role = msg.get("role", "user")
            content = str(msg.get("content", ""))
            if role == "system":
                system_parts.append(content)
            else:
                mapped_role = "model" if role == "assistant" else "user"
                contents.append(
                    types.Content(
                        role=mapped_role,
                        parts=[types.Part.from_text(text=content)],
                    )
                )
        return ("\n\n".join(system_parts) if system_parts else None), contents

    @staticmethod
    def _strip_additional_properties(schema: Any) -> Any:
        if isinstance(schema, dict):
            return {
                k: GeminiAdapter._strip_additional_properties(v)
                for k, v in schema.items()
                if k != "additionalProperties"
            }
        if isinstance(schema, list):
            return [GeminiAdapter._strip_additional_properties(v) for v in schema]
        return schema

    @staticmethod
    def _convert_tools(tools: list[dict[str, Any]] | None) -> list[Any] | None:
        if not tools:
            return None
        from google.genai import types

        declarations: list[Any] = []
        for item in tools:
            fn = item.get("function", {})
            raw_params = fn.get("parameters", {"type": "object", "properties": {}})
            clean_params = GeminiAdapter._strip_additional_properties(raw_params)
            declarations.append(
                types.FunctionDeclaration(
                    name=fn["name"],
                    description=fn.get("description", ""),
                    parameters=clean_params,
                )
            )
        return [types.Tool(function_declarations=declarations)]

    def _sync_generate(
        self,
        model_id: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
        temperature: float,
    ) -> AdapterResponse:
        from google.genai import types

        client = self._build_client()
        sys_instruction, contents = self._convert_messages(messages)
        gem_tools = self._convert_tools(tools)
        cfg = types.GenerateContentConfig(
            temperature=temperature,
            system_instruction=sys_instruction,
            tools=gem_tools,
        )
        resp = client.models.generate_content(
            model=model_id,
            contents=contents,
            config=cfg,
        )

        text_parts: list[str] = []
        tool_calls: list[RawToolCall] = []
        candidates = getattr(resp, "candidates", None) or []
        if candidates and getattr(candidates[0], "content", None):
            for part in candidates[0].content.parts or []:
                if getattr(part, "text", None):
                    text_parts.append(part.text)
                fc = getattr(part, "function_call", None)
                if fc is not None:
                    args = dict(getattr(fc, "args", {}) or {})
                    tool_calls.append(
                        RawToolCall(
                            tool_name=str(fc.name),
                            arguments=args,
                            raw_format="native_json",
                        )
                    )

        usage = getattr(resp, "usage_metadata", None)
        pt = int(getattr(usage, "prompt_token_count", 0) or 0)
        ct = int(getattr(usage, "candidates_token_count", 0) or 0)
        tt = int(getattr(usage, "total_token_count", pt + ct) or (pt + ct))
        return AdapterResponse(
            provider=self.name,
            model=model_id,
            text="\n".join(text_parts).strip(),
            tool_calls=tool_calls,
            prompt_tokens=pt,
            completion_tokens=ct,
            total_tokens=tt,
        )

    def _classify_sdk_exception(self, exc: Exception) -> ProviderError:
        msg = str(exc)
        lower = msg.lower()
        if "401" in msg or "403" in msg or "api key" in lower or "permission" in lower:
            return ProviderError(self.name, "auth", "Gemini authentication failed.", 401, False)
        if "quota" in lower or "resource_exhausted" in lower:
            return ProviderError(self.name, "quota", "Gemini quota exhausted.", 429, False)
        if "429" in msg or "rate" in lower:
            return ProviderError(self.name, "rate_limit", "Gemini rate limited.", 429, True)
        if "404" in msg or "not_found" in lower:
            return ProviderError(self.name, "unavailable", "Gemini model not found (404).", 404, False)
        if "400" in msg or "invalid_argument" in lower:
            return ProviderError(self.name, "unavailable", "Gemini rejected request schema (400).", 400, False)
        if "timeout" in lower or "timed out" in lower:
            return ProviderError(self.name, "timeout", "Gemini request timed out.", None, True)
        if any(code in msg for code in ("500", "502", "503", "504")):
            return ProviderError(self.name, "server", "Gemini server error.", 503, True)
        return ProviderError(self.name, "network", f"Gemini error: {type(exc).__name__}", None, True)

    async def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        temperature: float = 0.4,
        model: str | None = None,
    ) -> AdapterResponse:
        target_model = model or self.primary_model
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(self._sync_generate, target_model, messages, tools, temperature),
                timeout=self.timeout_s,
            )
        except asyncio.TimeoutError as exc:
            raise ProviderError(self.name, "timeout", "Gemini request timed out.", None, True) from exc
        except ProviderError:
            raise
        except Exception as exc:
            err = self._classify_sdk_exception(exc)
            if err.kind in ("quota", "server", "unavailable") and target_model == self.primary_model and self.fallback_model:
                logger.info("Trying Gemini fallback model %s", self.fallback_model)
                try:
                    return await asyncio.wait_for(
                        asyncio.to_thread(
                            self._sync_generate, self.fallback_model, messages, tools, temperature
                        ),
                        timeout=self.timeout_s,
                    )
                except Exception:
                    pass
            raise err from exc

    async def chat_stream(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        temperature: float = 0.4,
        model: str | None = None,
    ) -> AsyncIterator[str]:
        """True incremental token streaming via google-genai generate_content_stream."""
        from google.genai import types

        target_model = model or self.primary_model
        client = self._build_client()
        sys_instruction, contents = self._convert_messages(messages)
        gem_tools = self._convert_tools(tools)
        cfg = types.GenerateContentConfig(
            temperature=temperature,
            system_instruction=sys_instruction,
            tools=gem_tools,
        )

        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()
        cancelled = False

        def _producer(model_id: str) -> None:
            emitted = False
            try:
                for chunk in client.models.generate_content_stream(
                    model=model_id,
                    contents=contents,
                    config=cfg,
                ):
                    if cancelled:
                        break
                    txt = getattr(chunk, "text", None)
                    if txt:
                        emitted = True
                        loop.call_soon_threadsafe(queue.put_nowait, ("chunk", str(txt)))
                loop.call_soon_threadsafe(queue.put_nowait, ("done", None))
            except Exception as exc:
                err = self._classify_sdk_exception(exc)
                if (
                    not emitted
                    and err.kind in ("quota", "server", "unavailable")
                    and model_id == self.primary_model
                    and self.fallback_model
                ):
                    logger.info("Stream trying Gemini fallback model %s", self.fallback_model)
                    try:
                        for chunk in client.models.generate_content_stream(
                            model=self.fallback_model,
                            contents=contents,
                            config=cfg,
                        ):
                            if cancelled:
                                break
                            txt = getattr(chunk, "text", None)
                            if txt:
                                loop.call_soon_threadsafe(queue.put_nowait, ("chunk", str(txt)))
                        loop.call_soon_threadsafe(queue.put_nowait, ("done", None))
                        return
                    except Exception as fb_exc:
                        err = self._classify_sdk_exception(fb_exc)
                loop.call_soon_threadsafe(queue.put_nowait, ("error", err))

        worker = asyncio.create_task(asyncio.to_thread(_producer, target_model))
        try:
            while True:
                kind, val = await asyncio.wait_for(queue.get(), timeout=self.timeout_s)
                if kind == "chunk":
                    yield str(val)
                elif kind == "done":
                    break
                elif kind == "error":
                    raise val
        except asyncio.TimeoutError as exc:
            cancelled = True
            raise ProviderError(self.name, "timeout", "Gemini stream timed out.", None, True) from exc
        finally:
            cancelled = True
            if not worker.done():
                worker.cancel()


class OpenAICompatHttpxAdapter(ProviderAdapter):
    """Base httpx-only adapter for OpenAI-compatible REST endpoints (NVIDIA NIM, Groq)."""

    def __init__(
        self,
        name: str,
        base_url: str,
        api_key: str = "",
        default_model: str = "",
        context_tokens: int = 128_000,
        timeout_s: float = 30.0,
    ) -> None:
        self.name = name
        self.base_url = base_url.rstrip("/")
        self._api_key = api_key
        self.default_model = default_model
        self._context_tokens = context_tokens
        self.timeout_s = timeout_s

    def set_api_key(self, api_key: str) -> None:
        self._api_key = api_key

    def supports_tools(self) -> bool:
        return True

    def context_window(self) -> int:
        return self._context_tokens

    async def health_check(self) -> bool:
        return bool(self._api_key.strip())

    def _headers(self) -> dict[str, str]:
        if not self._api_key.strip():
            raise ProviderError(
                self.name, "auth", f"{self.name} API key not configured.", 401, False
            )
        return {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }

    async def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        temperature: float = 0.4,
        model: str | None = None,
    ) -> AdapterResponse:
        target_model = model or self.default_model
        payload: dict[str, Any] = {
            "model": target_model,
            "messages": messages,
            "temperature": temperature,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"

        try:
            async with httpx.AsyncClient(timeout=self.timeout_s) as client:
                resp = await client.post(
                    f"{self.base_url}/chat/completions",
                    headers=self._headers(),
                    json=payload,
                )
        except httpx.TimeoutException as exc:
            raise ProviderError(self.name, "timeout", "Request timed out.", None, True) from exc
        except httpx.RequestError as exc:
            raise ProviderError(
                self.name, "network", f"Network error: {type(exc).__name__}", None, True
            ) from exc

        if resp.status_code != 200:
            raise classify_http_error(self.name, resp.status_code, resp.text[:300])

        data = resp.json()
        choices = data.get("choices", [])
        msg = choices[0].get("message", {}) if choices else {}
        text = str(msg.get("content") or "").strip()

        raw_calls: list[RawToolCall] = []
        for tc in msg.get("tool_calls") or []:
            fn = tc.get("function", {})
            raw_calls.append(
                RawToolCall(
                    tool_name=str(fn.get("name", "")),
                    arguments=fn.get("arguments", "{}"),
                    raw_format="native_json",
                )
            )

        usage = data.get("usage") or {}
        pt = int(usage.get("prompt_tokens", 0) or 0)
        ct = int(usage.get("completion_tokens", 0) or 0)
        tt = int(usage.get("total_tokens", pt + ct) or (pt + ct))
        return AdapterResponse(
            provider=self.name,
            model=target_model,
            text=text,
            tool_calls=raw_calls,
            prompt_tokens=pt,
            completion_tokens=ct,
            total_tokens=tt,
        )

    async def chat_stream(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        temperature: float = 0.4,
        model: str | None = None,
    ) -> AsyncIterator[str]:
        target_model = model or self.default_model
        payload: dict[str, Any] = {
            "model": target_model,
            "messages": messages,
            "temperature": temperature,
            "stream": True,
        }
        try:
            async with httpx.AsyncClient(timeout=self.timeout_s) as client:
                async with client.stream(
                    "POST",
                    f"{self.base_url}/chat/completions",
                    headers=self._headers(),
                    json=payload,
                ) as resp:
                    if resp.status_code != 200:
                        body = await resp.aread()
                        raise classify_http_error(
                            self.name, resp.status_code, body.decode("utf-8", "ignore")[:300]
                        )
                    async for line in resp.aiter_lines():
                        if not line.startswith("data:"):
                            continue
                        chunk_raw = line[5:].strip()
                        if chunk_raw == "[DONE]":
                            break
                        try:
                            chunk = json.loads(chunk_raw)
                        except json.JSONDecodeError:
                            continue
                        delta = (
                            chunk.get("choices", [{}])[0]
                            .get("delta", {})
                            .get("content")
                        )
                        if delta:
                            yield str(delta)
        except httpx.TimeoutException as exc:
            raise ProviderError(self.name, "timeout", "Stream timed out.", None, True) from exc
        except httpx.RequestError as exc:
            raise ProviderError(
                self.name, "network", f"Stream error: {type(exc).__name__}", None, True
            ) from exc


class NvidiaAdapter(OpenAICompatHttpxAdapter):
    """NVIDIA NIM adapter via httpx."""

    def __init__(
        self,
        api_key: str = "",
        default_model: str = "nvidia/nemotron-3.5-lightning-30b-a3b",
        timeout_s: float = 30.0,
    ) -> None:
        super().__init__(
            name="nvidia",
            base_url="https://integrate.api.nvidia.com/v1",
            api_key=api_key,
            default_model=default_model,
            context_tokens=128_000,
            timeout_s=timeout_s,
        )


class GroqAdapter(OpenAICompatHttpxAdapter):
    """Groq OpenAI-compatible adapter via httpx."""

    def __init__(
        self,
        api_key: str = "",
        default_model: str = "qwen/qwen3.8-27b",
        timeout_s: float = 30.0,
    ) -> None:
        super().__init__(
            name="groq",
            base_url="https://api.groq.com/openai/v1",
            api_key=api_key,
            default_model=default_model,
            context_tokens=128_000,
            timeout_s=timeout_s,
        )


class OllamaAdapter(ProviderAdapter):
    """Local Ollama adapter: native /api/chat primary, /v1 backup, ReAct XML parser."""

    name = "ollama"

    def __init__(
        self,
        ollama_manager: OllamaManager | None = None,
        base_url: str = "http://127.0.0.1:11434",
        default_model: str = CHAT_MODEL_PRIMARY,
        timeout_s: float = 60.0,
    ) -> None:
        self.manager = ollama_manager or OllamaManager(base_url=base_url)
        self.base_url = base_url.rstrip("/")
        self.default_model = default_model
        self.timeout_s = timeout_s

    def supports_tools(self) -> bool:
        # 1B/1.5B models use ReAct XML fallback rather than reliable native function calling
        return False

    def context_window(self) -> int:
        return 8192

    async def health_check(self) -> bool:
        return await self.manager.is_daemon_running()

    @staticmethod
    def parse_react_tool_calls(text: str) -> tuple[list[RawToolCall], str | None]:
        """Extract ReAct <tool>...</tool> call if present; return (calls, parse_error)."""
        if "<tool" not in text:
            return [], None
        try:
            parsed = gate1_parse_react(text)
            if parsed is None:
                return [], None
            return [
                RawToolCall(
                    tool_name=parsed.tool_name,
                    arguments=parsed.arguments,
                    raw_format="react_xml",
                )
            ], None
        except ToolValidationError as exc:
            return [], exc.message

    async def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        temperature: float = 0.4,
        model: str | None = None,
    ) -> AdapterResponse:
        if not await self.manager.is_daemon_running():
            await self.manager.ensure_daemon_running()
        installed = await self.manager.list_installed_models()
        running = await self.manager.list_running_models()
        selected, warn = self.manager.select_model(
            task_kind="chat", installed_models=installed, running_models=running
        )
        target_model = model or selected or self.default_model
        if warn and not model:
            raise ProviderError(self.name, "unavailable", warn, None, False)
        if not is_model_size_allowed(target_model):
            raise ProviderError(
                self.name,
                "unavailable",
                f"Model {target_model!r} exceeds <=3B parameter limit.",
                None,
                False,
            )

        payload = {
            "model": target_model,
            "messages": messages,
            "stream": False,
            "options": {"temperature": temperature},
        }
        try:
            async with httpx.AsyncClient(timeout=self.timeout_s) as client:
                resp = await client.post(f"{self.base_url}/api/chat", json=payload)
                if resp.status_code == 404:
                    # /v1 OpenAI-compat backup path only
                    resp = await client.post(
                        f"{self.base_url}/v1/chat/completions",
                        json={"model": target_model, "messages": messages, "temperature": temperature},
                    )
        except httpx.TimeoutException as exc:
            raise ProviderError(self.name, "timeout", "Ollama timed out.", None, True) from exc
        except httpx.RequestError as exc:
            raise ProviderError(
                self.name, "unavailable", f"Ollama unreachable: {type(exc).__name__}", None, False
            ) from exc

        if resp.status_code != 200:
            raise classify_http_error(self.name, resp.status_code, resp.text[:300])

        self.manager.mark_used(target_model)
        data = resp.json()
        if "message" in data:
            text = str((data.get("message") or {}).get("content") or "").strip()
            pt = int(data.get("prompt_eval_count", 0) or 0)
            ct = int(data.get("eval_count", 0) or 0)
        else:
            choices = data.get("choices", [])
            text = str((choices[0].get("message") or {}).get("content") or "").strip() if choices else ""
            usage = data.get("usage") or {}
            pt = int(usage.get("prompt_tokens", 0) or 0)
            ct = int(usage.get("completion_tokens", 0) or 0)

        react_calls, react_err = self.parse_react_tool_calls(text)
        return AdapterResponse(
            provider=self.name,
            model=target_model,
            text=text,
            tool_calls=react_calls,
            prompt_tokens=pt,
            completion_tokens=ct,
            total_tokens=pt + ct,
            react_parse_error=react_err,
        )

    async def chat_stream(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        temperature: float = 0.4,
        model: str | None = None,
    ) -> AsyncIterator[str]:
        if not await self.manager.is_daemon_running():
            await self.manager.ensure_daemon_running()
        installed = await self.manager.list_installed_models()
        running = await self.manager.list_running_models()
        selected, warn = self.manager.select_model(
            task_kind="chat", installed_models=installed, running_models=running
        )
        target_model = model or selected or self.default_model
        if warn and not model:
            raise ProviderError(self.name, "unavailable", warn, None, False)

        payload = {
            "model": target_model,
            "messages": messages,
            "stream": True,
            "options": {"temperature": temperature},
        }
        try:
            async with httpx.AsyncClient(timeout=self.timeout_s) as client:
                async with client.stream(
                    "POST", f"{self.base_url}/api/chat", json=payload
                ) as resp:
                    if resp.status_code != 200:
                        body = await resp.aread()
                        raise classify_http_error(
                            self.name, resp.status_code, body.decode("utf-8", "ignore")[:300]
                        )
                    self.manager.mark_used(target_model)
                    async for line in resp.aiter_lines():
                        if not line.strip():
                            continue
                        try:
                            chunk = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        delta = (chunk.get("message") or {}).get("content")
                        if delta:
                            yield str(delta)
                        if chunk.get("done"):
                            break
        except httpx.TimeoutException as exc:
            raise ProviderError(self.name, "timeout", "Ollama stream timed out.", None, True) from exc
        except httpx.RequestError as exc:
            raise ProviderError(
                self.name, "unavailable", f"Ollama stream failed: {type(exc).__name__}", None, False
            ) from exc
