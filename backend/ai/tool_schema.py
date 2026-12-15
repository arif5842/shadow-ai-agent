"""OpenAI-style JSON tool schemas and Gate 1 / Gate 2 validation for SHADOW."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

import jsonschema

TOOL_NAME_PATTERN = re.compile(r"^[a-z][a-z0-9_]{1,48}$")
SKILL_TOOL_NAME_PATTERN = re.compile(r"^skill__[a-z0-9_-]{2,40}$")
REACT_TOOL_ATTR_PATTERN = re.compile(
    r'<tool\s+name=["\']([a-z][a-z0-9_-]{1,48})["\']\s*>(.*?)</tool>',
    re.DOTALL,
)
REACT_TOOL_BODY_PATTERN = re.compile(r"<tool>(.*?)</tool>", re.DOTALL)


class ToolValidationError(ValueError):
    """Raised when Gate 1 (strict parsing) or Gate 2 (schema validation) fails."""

    def __init__(self, gate: str, tool_name: str, message: str) -> None:
        super().__init__(message)
        self.gate = gate
        self.tool_name = tool_name
        self.message = message


@dataclass(frozen=True)
class ParsedToolCall:
    """Validated structure produced after Gate 1 and Gate 2."""

    tool_name: str
    arguments: dict[str, Any]
    raw_format: str  # "native_json" | "react_xml"


def success_envelope(tool_name: str, result: Any) -> dict[str, Any]:
    """Return standardized tool success envelope."""
    return {"tool": tool_name, "ok": True, "result": result, "error": None}


def error_envelope(tool_name: str, error: str) -> dict[str, Any]:
    """Return standardized tool failure envelope."""
    return {"tool": tool_name, "ok": False, "result": None, "error": error}


TOOL_SCHEMAS: dict[str, dict[str, Any]] = {
    "open_app": {
        "description": "Open an allowlisted Windows desktop application.",
        "parameters": {
            "type": "object",
            "properties": {
                "app_name": {"type": "string", "minLength": 1, "maxLength": 64},
            },
            "required": ["app_name"],
            "additionalProperties": False,
        },
    },
    "close_app": {
        "description": "Close a running allowlisted Windows desktop application.",
        "parameters": {
            "type": "object",
            "properties": {
                "app_name": {"type": "string", "minLength": 1, "maxLength": 64},
            },
            "required": ["app_name"],
            "additionalProperties": False,
        },
    },
    "window_action": {
        "description": "Switch, minimize, or maximize a window by title substring.",
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["focus", "minimize", "maximize", "list"],
                },
                "title_query": {"type": "string", "maxLength": 128},
            },
            "required": ["action"],
            "additionalProperties": False,
        },
    },
    "open_url": {
        "description": "Open a validated http/https URL or quick web shortcut.",
        "parameters": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "minLength": 8, "maxLength": 2048},
            },
            "required": ["url"],
            "additionalProperties": False,
        },
    },
    "media_control": {
        "description": "Control system volume, media playback, or screen lock.",
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "play_pause",
                        "next_track",
                        "prev_track",
                        "volume_up",
                        "volume_down",
                        "mute",
                        "minimize_all",
                        "alt_tab",
                        "lock_pc",
                    ],
                },
                "steps": {"type": "integer", "minimum": 1, "maximum": 20},
            },
            "required": ["action"],
            "additionalProperties": False,
        },
    },
    "get_pc_stats": {
        "description": "Read local CPU, RAM, disk, battery, and active window stats.",
        "parameters": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    "file_op": {
        "description": "Perform safe file or folder operations within approved roots.",
        "parameters": {
            "type": "object",
            "properties": {
                "operation": {
                    "type": "string",
                    "enum": [
                        "read",
                        "list",
                        "search",
                        "create",
                        "write",
                        "rename",
                        "move",
                        "copy",
                        "organize",
                        "delete",
                    ],
                },
                "path": {"type": "string", "minLength": 1, "maxLength": 1024},
                "dest_path": {"type": "string", "minLength": 1, "maxLength": 1024},
                "content": {"type": "string", "maxLength": 500000},
                "query": {"type": "string", "minLength": 1, "maxLength": 256},
                "confirm_destructive": {"type": "boolean"},
            },
            "required": ["operation", "path"],
            "additionalProperties": False,
        },
    },
    "capture_screen": {
        "description": "Capture selected monitor locally into RAM (Level 1, no upload).",
        "parameters": {
            "type": "object",
            "properties": {
                "monitor_index": {"type": "integer", "minimum": 1, "maximum": 8},
                "save_to_workspace": {"type": "boolean"},
            },
            "additionalProperties": False,
        },
    },
    "analyze_screen_cloud": {
        "description": "Upload captured screen image to Gemini Vision (Level 2 confirmation required).",
        "parameters": {
            "type": "object",
            "properties": {
                "question": {"type": "string", "minLength": 1, "maxLength": 512},
                "monitor_index": {"type": "integer", "minimum": 1, "maximum": 8},
                "user_confirmed": {"type": "boolean"},
            },
            "required": ["question"],
            "additionalProperties": False,
        },
    },
    "office_report": {
        "description": "Inspect or summarize CSV/Excel spreadsheets in approved paths.",
        "parameters": {
            "type": "object",
            "properties": {
                "operation": {"type": "string", "enum": ["inspect", "summary", "to_csv"]},
                "path": {"type": "string", "minLength": 1, "maxLength": 1024},
                "dest_path": {"type": "string", "minLength": 1, "maxLength": 1024},
            },
            "required": ["operation", "path"],
            "additionalProperties": False,
        },
    },
    "run_safe_check": {
        "description": "Run allowlisted sandbox verification command (py_compile, pytest, git status, git diff).",
        "parameters": {
            "type": "object",
            "properties": {
                "command": {
                    "type": "string",
                    "enum": ["py_compile", "pytest", "git_status", "git_diff"],
                },
                "target": {"type": "string", "maxLength": 512},
            },
            "required": ["command"],
            "additionalProperties": False,
        },
    },
}


def get_openai_tools() -> list[dict[str, Any]]:
    """Return OpenAI-compatible function tool definitions."""
    tools: list[dict[str, Any]] = []
    for name, spec in TOOL_SCHEMAS.items():
        tools.append(
            {
                "type": "function",
                "function": {
                    "name": name,
                    "description": spec["description"],
                    "parameters": spec["parameters"],
                },
            }
        )
    return tools


def format_react_catalog() -> str:
    """Return compact human-readable tool list for small local Ollama models."""
    lines: list[str] = []
    for name, spec in TOOL_SCHEMAS.items():
        req = spec["parameters"].get("required", [])
        props = list(spec["parameters"].get("properties", {}).keys())
        lines.append(f"- {name}({', '.join(props)}; required={req}): {spec['description']}")
    return "\n".join(lines)


def register_dynamic_tool_schema(
    name: str,
    description: str,
    parameters: dict[str, Any],
) -> None:
    """Register or update a dynamic skill__<name> JSON Schema in TOOL_SCHEMAS."""
    valid_name = _validate_tool_name(name)
    TOOL_SCHEMAS[valid_name] = {
        "description": str(description or f"Installed skill {valid_name}"),
        "parameters": dict(parameters or {"type": "object", "properties": {}}),
    }


def unregister_dynamic_tool_schema(name: str) -> None:
    """Remove a dynamic skill tool schema when disabled or uninstalled."""
    if name.startswith("skill__"):
        TOOL_SCHEMAS.pop(name, None)


def _validate_tool_name(tool_name: str) -> str:
    if not isinstance(tool_name, str) or not (
        TOOL_NAME_PATTERN.fullmatch(tool_name)
        or SKILL_TOOL_NAME_PATTERN.fullmatch(tool_name)
    ):
        raise ToolValidationError(
            "gate1",
            str(tool_name),
            f"Invalid tool name {tool_name!r}: outside allowed identifier pattern.",
        )
    return tool_name


def _strict_parse_json_object(raw: str, tool_name: str) -> dict[str, Any]:
    """Parse JSON strictly, rejecting trailing garbage or non-object payloads."""
    decoder = json.JSONDecoder()
    stripped = raw.strip()
    try:
        obj, end_idx = decoder.raw_decode(stripped)
    except json.JSONDecodeError as exc:
        raise ToolValidationError("gate1", tool_name, f"Malformed JSON args: {exc}") from exc

    if end_idx != len(stripped):
        raise ToolValidationError(
            "gate1", tool_name, "Trailing garbage detected after JSON payload."
        )
    if not isinstance(obj, dict):
        raise ToolValidationError(
            "gate1", tool_name, "Tool arguments must be a JSON object."
        )
    return obj


def gate1_parse_native(
    tool_name: str,
    raw_arguments: str | dict[str, Any],
) -> ParsedToolCall:
    """Gate 1 strict parser for native JSON function calls."""
    valid_name = _validate_tool_name(tool_name)
    if isinstance(raw_arguments, dict):
        args = raw_arguments
    elif isinstance(raw_arguments, str):
        args = _strict_parse_json_object(raw_arguments, valid_name)
    else:
        raise ToolValidationError(
            "gate1", valid_name, "Arguments must be a JSON string or dict."
        )
    return ParsedToolCall(tool_name=valid_name, arguments=args, raw_format="native_json")


def gate1_parse_react(text: str) -> ParsedToolCall | None:
    """Gate 1 strict parser for ReAct-style <tool>...</tool> XML fallback."""
    if "<tool" not in text:
        return None

    open_count = len(re.findall(r"<tool\b", text))
    close_count = len(re.findall(r"</tool>", text))
    if open_count != 1 or close_count != 1:
        raise ToolValidationError(
            "gate1",
            "unknown",
            "Nested, unclosed, or multiple <tool> tags are rejected.",
        )

    attr_match = REACT_TOOL_ATTR_PATTERN.search(text)
    if attr_match:
        tool_name = _validate_tool_name(attr_match.group(1))
        body = attr_match.group(2).strip()
        if "<tool" in body or "</tool>" in body:
            raise ToolValidationError("gate1", tool_name, "Nested <tool> tag rejected.")
        args = _strict_parse_json_object(body or "{}", tool_name)
        return ParsedToolCall(tool_name=tool_name, arguments=args, raw_format="react_xml")

    body_match = REACT_TOOL_BODY_PATTERN.search(text)
    if not body_match:
        raise ToolValidationError("gate1", "unknown", "Malformed <tool> XML syntax.")

    body = body_match.group(1).strip()
    if "<tool" in body or "</tool>" in body:
        raise ToolValidationError("gate1", "unknown", "Nested <tool> tag rejected.")

    payload = _strict_parse_json_object(body, "unknown")
    if set(payload.keys()) - {"name", "tool", "arguments", "args"}:
        raise ToolValidationError(
            "gate1", "unknown", "Unexpected wrapper keys in <tool> JSON payload."
        )
    raw_name = payload.get("name") or payload.get("tool")
    valid_name = _validate_tool_name(str(raw_name))
    raw_args = payload.get("arguments", payload.get("args", {}))
    if not isinstance(raw_args, dict):
        raise ToolValidationError("gate1", valid_name, "Tool arguments must be an object.")
    return ParsedToolCall(tool_name=valid_name, arguments=raw_args, raw_format="react_xml")


def gate2_validate_schema(parsed: ParsedToolCall) -> ParsedToolCall:
    """Gate 2 JSON Schema validation against TOOL_SCHEMAS."""
    spec = TOOL_SCHEMAS.get(parsed.tool_name)
    if spec is None:
        raise ToolValidationError(
            "gate2",
            parsed.tool_name,
            f"Unknown tool schema for {parsed.tool_name!r}.",
        )
    try:
        jsonschema.validate(instance=parsed.arguments, schema=spec["parameters"])
    except jsonschema.ValidationError as exc:
        raise ToolValidationError(
            "gate2",
            parsed.tool_name,
            f"Schema validation failed: {exc.message}",
        ) from exc
    return parsed


def validate_tool_call_gates_1_2(
    tool_name: str | None = None,
    raw_arguments: str | dict[str, Any] | None = None,
    react_text: str | None = None,
) -> ParsedToolCall:
    """Run Gate 1 (strict parsing) and Gate 2 (schema validation) in order."""
    if react_text is not None:
        parsed = gate1_parse_react(react_text)
        if parsed is None:
            raise ToolValidationError("gate1", "unknown", "No <tool> call found in text.")
    elif tool_name is not None:
        parsed = gate1_parse_native(tool_name, {} if raw_arguments is None else raw_arguments)
    else:
        raise ToolValidationError("gate1", "unknown", "No tool call input provided.")
    return gate2_validate_schema(parsed)
