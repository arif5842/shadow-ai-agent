"""Tool allowlist registry and mandatory 6-gate validation pipeline for SHADOW."""

from __future__ import annotations

import hashlib
import inspect
from dataclasses import dataclass
from typing import Any, Callable

from backend.ai.tool_schema import (
    ParsedToolCall,
    ToolValidationError,
    error_envelope,
    register_dynamic_tool_schema,
    success_envelope,
    unregister_dynamic_tool_schema,
    validate_tool_call_gates_1_2,
)
from backend.automation.office_tools import OfficeTools
from backend.automation.pc_controller import PCController
from backend.automation.screen_vision import ScreenVisionEngine
from backend.recovery.logger import get_logger, redact_secrets
from backend.security.security_manager import _HARD_DENY_TEXT_RE, _SENSITIVE_PATH_TOKENS

logger = get_logger("shadow.tool_registry")

SENSITIVE_ARG_KEYS = frozenset(
    {"content", "api_key", "secret", "password", "token", "auth_secret"}
)

PermissionClassifier = Callable[[str, dict[str, Any]], str]  # "LEVEL_1" | "LEVEL_2" | "LEVEL_3" | "HARD_DENY"
ConfirmationHandler = Callable[[str, dict[str, Any], str], bool]
AuditHook = Callable[[str, str, dict[str, Any]], None]


@dataclass
class RegisteredTool:
    """Allowlisted tool entry inside ToolRegistry."""

    name: str
    handler: Callable[[dict[str, Any]], Any]
    allowed_modes: frozenset[str]
    default_permission: str = "LEVEL_1"


def sanitize_args_for_audit(args: dict[str, Any]) -> dict[str, Any]:
    """Strip secrets and private content before Gate 5 audit logging."""
    clean: dict[str, Any] = {}
    for k, v in args.items():
        if k.lower() in SENSITIVE_ARG_KEYS:
            raw = str(v).encode("utf-8", errors="replace")
            clean[k] = {
                "redacted": True,
                "sha256": hashlib.sha256(raw).hexdigest(),
                "length": len(raw),
            }
        elif isinstance(v, str):
            clean[k] = redact_secrets(v)[:200]
        else:
            clean[k] = v
    return clean


def default_permission_classifier(tool_name: str, args: dict[str, Any]) -> str:
    """Fail-closed baseline Gate 4 classifier (upgraded by SecurityManager in Phase 5)."""
    if tool_name == "file_op":
        op = str(args.get("operation", "")).lower()
        path = str(args.get("path", "")).lower()
        if any(bad in path for bad in (".env", ".pem", ".key", ".ssh", "ntuser.dat", "credentials")):
            return "HARD_DENY"
        if "shadow_core" in path and op in {"create", "write", "delete", "move", "rename"}:
            return "LEVEL_3"
        if op in {"read", "list", "search"}:
            return "LEVEL_1"
        if op in {"create", "write", "rename", "move", "copy", "organize", "delete"}:
            return "LEVEL_2"
        return "HARD_DENY"

    if tool_name == "analyze_screen_cloud":
        return "LEVEL_2"

    if tool_name == "run_safe_check":
        return "LEVEL_3"

    if tool_name == "office_report":
        op = str(args.get("operation", "")).lower()
        return "LEVEL_2" if op == "to_csv" else "LEVEL_1"

    if tool_name in {
        "open_app",
        "close_app",
        "window_action",
        "open_url",
        "media_control",
        "get_pc_stats",
        "capture_screen",
    }:
        return "LEVEL_1"

    if tool_name.startswith("skill__"):
        for v in args.values():
            sval = str(v)
            if _HARD_DENY_TEXT_RE.search(sval) or any(
                tok in sval.lower() for tok in _SENSITIVE_PATH_TOKENS
            ):
                return "HARD_DENY"
        return "LEVEL_2"

    return "HARD_DENY"


class ToolRegistry:
    """Enforces Gate 1-6 validation sequentially for every AI tool call."""

    def __init__(
        self,
        pc_controller: PCController | None = None,
        screen_vision: ScreenVisionEngine | None = None,
        office_tools: OfficeTools | None = None,
        permission_classifier: PermissionClassifier | None = None,
        confirmation_handler: ConfirmationHandler | None = None,
        audit_hook: AuditHook | None = None,
    ) -> None:
        self.pc = pc_controller or PCController()
        self.vision = screen_vision or ScreenVisionEngine()
        self.office = office_tools or OfficeTools(controller=self.pc)
        self._classifier = permission_classifier or default_permission_classifier
        self._confirm = confirmation_handler
        self._audit = audit_hook
        self._tools: dict[str, RegisteredTool] = {}
        self._register_defaults()

    def set_security_hooks(
        self,
        permission_classifier: PermissionClassifier | None = None,
        confirmation_handler: ConfirmationHandler | None = None,
        audit_hook: AuditHook | None = None,
    ) -> None:
        """Attach Phase 5 SecurityManager / SecurityLedger hooks."""
        if permission_classifier is not None:
            self._classifier = permission_classifier
        if confirmation_handler is not None:
            self._confirm = confirmation_handler
        if audit_hook is not None:
            self._audit = audit_hook

    def register(
        self,
        name: str,
        handler: Callable[[dict[str, Any]], Any],
        allowed_modes: frozenset[str] = frozenset({"ONLINE", "OFFLINE", "AUTOMATIC"}),
        default_permission: str = "LEVEL_1",
    ) -> None:
        self._tools[name] = RegisteredTool(
            name=name,
            handler=handler,
            allowed_modes=allowed_modes,
            default_permission=default_permission,
        )

    def is_registered(self, name: str) -> bool:
        return name in self._tools

    def list_tools(self, mode: str | None = None) -> list[str]:
        if mode is None:
            return sorted(self._tools.keys())
        m = mode.upper()
        return sorted(k for k, v in self._tools.items() if m in v.allowed_modes)

    def register_skill_tool(
        self,
        skill_name: str,
        *,
        description: str,
        input_schema: dict[str, Any],
        level: int,
        skill_manager: Any,
        offline_capable: bool = True,
    ) -> str:
        """Auto-register an installed skill as 'skill__<name>' with 6-gate schema enforcement."""
        tool_name = f"skill__{skill_name}"
        lvl_num = int(level)
        perm = "LEVEL_1" if lvl_num <= 1 else ("LEVEL_3" if lvl_num >= 3 else "LEVEL_2")
        modes = (
            frozenset({"ONLINE", "OFFLINE", "AUTOMATIC"})
            if offline_capable
            else frozenset({"ONLINE", "AUTOMATIC"})
        )
        register_dynamic_tool_schema(tool_name, description, input_schema)

        async def _skill_handler(args: dict[str, Any]) -> Any:
            # Gate 4 already enforced user confirmation when perm is LEVEL_2/LEVEL_3.
            out = await skill_manager.execute_skill(
                skill_name,
                args,
                confirmed=(perm in {"LEVEL_2", "LEVEL_3"}),
            )
            if not out.get("ok"):
                raise RuntimeError(str(out.get("error") or "Skill execution failed."))
            return out

        self.register(
            tool_name,
            _skill_handler,
            allowed_modes=modes,
            default_permission=perm,
        )
        return tool_name

    def unregister_skill_tool(self, skill_name: str) -> None:
        """Remove dynamic 'skill__<name>' registration when disabled or uninstalled."""
        tool_name = f"skill__{skill_name}"
        self._tools.pop(tool_name, None)
        unregister_dynamic_tool_schema(tool_name)

    def sync_skills_from_manager(self, skill_manager: Any) -> list[str]:
        """Synchronize all enabled installed skills into ToolRegistry & TOOL_SCHEMAS."""
        for existing_name in [k for k in list(self._tools.keys()) if k.startswith("skill__")]:
            self.unregister_skill_tool(existing_name[len("skill__") :])
        registered: list[str] = []
        for sk in skill_manager.list_skills(enabled_only=True):
            manifest = sk["manifest"]
            registered.append(
                self.register_skill_tool(
                    sk["name"],
                    description=manifest["description"],
                    input_schema=manifest["input_schema"],
                    level=int(sk["level"]),
                    skill_manager=skill_manager,
                    offline_capable=bool(manifest.get("offline_capable", True)),
                )
            )
        return registered

    def _register_defaults(self) -> None:
        all_modes = frozenset({"ONLINE", "OFFLINE", "AUTOMATIC"})
        online_modes = frozenset({"ONLINE", "AUTOMATIC"})

        self.register("open_app", lambda a: self.pc.open_app(a["app_name"]), all_modes, "LEVEL_1")
        self.register("close_app", lambda a: self.pc.close_app(a["app_name"]), all_modes, "LEVEL_1")
        self.register(
            "window_action",
            lambda a: self.pc.window_action(a["action"], a.get("title_query", "")),
            all_modes,
            "LEVEL_1",
        )
        self.register("open_url", lambda a: self.pc.open_url(a["url"]), all_modes, "LEVEL_1")
        self.register(
            "media_control",
            lambda a: self.pc.media_control(a["action"], steps=int(a.get("steps", 1))),
            all_modes,
            "LEVEL_1",
        )
        self.register("get_pc_stats", lambda _a: self.pc.get_pc_stats(), all_modes, "LEVEL_1")
        self.register(
            "file_op",
            lambda a: self.pc.file_op(
                operation=a["operation"],
                path=a["path"],
                dest_path=a.get("dest_path"),
                content=a.get("content"),
                query=a.get("query"),
                confirm_destructive=bool(a.get("confirm_destructive", False)),
            ),
            all_modes,
            "LEVEL_2",
        )
        self.register(
            "capture_screen",
            lambda a: {
                k: v
                for k, v in self.vision.capture_local(
                    monitor_index=int(a.get("monitor_index", 1)),
                    save_to_workspace=bool(a.get("save_to_workspace", False)),
                ).items()
                if k != "image_bytes"
            },
            all_modes,
            "LEVEL_1",
        )
        self.register(
            "analyze_screen_cloud",
            lambda a: self.vision.analyze_screen_cloud(
                question=a["question"],
                mode="ONLINE",
                monitor_index=int(a.get("monitor_index", 1)),
            ),
            online_modes,
            "LEVEL_2",
        )
        self.register(
            "office_report",
            lambda a: self.office.run(
                operation=a["operation"],
                path=a["path"],
                dest_path=a.get("dest_path"),
            ),
            all_modes,
            "LEVEL_1",
        )
        self.register(
            "run_safe_check",
            lambda a: self.pc.run_safe_check(a["command"], a.get("target", "")),
            all_modes,
            "LEVEL_3",
        )

    def _emit_audit(self, action_type: str, tool_name: str, payload: dict[str, Any]) -> None:
        if self._audit is not None:
            self._audit(action_type, tool_name, payload)
        else:
            logger.info("AUDIT %s | tool=%s | %s", action_type, tool_name, payload)

    async def execute_validated_pipeline(
        self,
        *,
        tool_name: str | None = None,
        raw_arguments: str | dict[str, Any] | None = None,
        react_text: str | None = None,
        mode: str = "OFFLINE",
        confirmed: bool = False,
    ) -> dict[str, Any]:
        """Run Gates 1 through 6 strictly in order and return standardized envelope."""
        # Gates 1 & 2: Strict parsing + JSON Schema validation
        try:
            parsed: ParsedToolCall = validate_tool_call_gates_1_2(
                tool_name=tool_name,
                raw_arguments=raw_arguments,
                react_text=react_text,
            )
        except ToolValidationError as exc:
            return error_envelope(exc.tool_name, f"{exc.gate} rejected: {exc.message}")

        # Gate 3: Allowlist & active mode verification
        reg = self._tools.get(parsed.tool_name)
        if reg is None:
            return error_envelope(
                parsed.tool_name, f"gate3 rejected: {parsed.tool_name!r} is not in tool registry."
            )
        active_mode = mode.upper()
        if active_mode not in reg.allowed_modes:
            return error_envelope(
                parsed.tool_name,
                f"gate3 rejected: {parsed.tool_name!r} is disabled in {active_mode} mode.",
            )

        return await self._run_gates_4_to_6(
            tool_name=parsed.tool_name,
            args=parsed.arguments,
            reg=reg,
            confirmed=confirmed,
        )

    async def execute_fast_path(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        confirmed: bool = False,
    ) -> dict[str, Any]:
        """Fast-path hits enter at Gate 4 & Gate 5 before Gate 6 execution."""
        reg = self._tools.get(tool_name)
        if reg is None:
            return error_envelope(tool_name, f"fast-path target {tool_name!r} not registered.")
        return await self._run_gates_4_to_6(
            tool_name=tool_name,
            args=arguments,
            reg=reg,
            confirmed=confirmed,
        )

    async def _run_gates_4_to_6(
        self,
        tool_name: str,
        args: dict[str, Any],
        reg: RegisteredTool,
        confirmed: bool,
    ) -> dict[str, Any]:
        # Gate 4: Permission classification
        level = self._classifier(tool_name, args)
        if tool_name.startswith("skill__"):
            # Inspect args for hard-deny / sensitive tokens; allow registered skill level otherwise.
            arg_bad = any(
                isinstance(v, str)
                and (
                    _HARD_DENY_TEXT_RE.search(v)
                    or any(tok in v.lower() for tok in _SENSITIVE_PATH_TOKENS)
                )
                for v in args.values()
            )
            if arg_bad:
                level = "HARD_DENY"
            else:
                level = reg.default_permission
        if level == "HARD_DENY":
            return error_envelope(
                tool_name, f"gate4 rejected: {tool_name!r} is HARD_DENY under security policy."
            )
        if level in {"LEVEL_2", "LEVEL_3"}:
            is_approved = confirmed
            if not is_approved and self._confirm is not None:
                is_approved = bool(self._confirm(tool_name, sanitize_args_for_audit(args), level))
            if not is_approved:
                return error_envelope(
                    tool_name,
                    f"gate4 rejected: {level} action {tool_name!r} requires explicit user confirmation.",
                )

        # Gate 5: Audit logging BEFORE execution (sanitized args only)
        safe_args = sanitize_args_for_audit(args)
        try:
            self._emit_audit("TOOL_CALL_REQUESTED", tool_name, {"level": level, "args": safe_args})
        except Exception as exc:
            return error_envelope(tool_name, f"gate5 audit pre-log failed: {exc}")

        # Gate 6: Wrapped execution
        try:
            exec_args = dict(args)
            if tool_name == "file_op" and exec_args.get("operation") == "delete" and level == "LEVEL_2":
                exec_args["confirm_destructive"] = True
            raw_res = reg.handler(exec_args)
            if inspect.isawaitable(raw_res):
                raw_res = await raw_res
            self._emit_audit(
                "TOOL_CALL_RESULT",
                tool_name,
                {"ok": True, "summary": redact_secrets(str(raw_res))[:160]},
            )
            return success_envelope(tool_name, raw_res)
        except Exception as exc:
            err_msg = redact_secrets(str(exc))
            try:
                self._emit_audit(
                    "TOOL_CALL_RESULT",
                    tool_name,
                    {"ok": False, "error": err_msg[:160]},
                )
            except Exception:
                pass
            return error_envelope(tool_name, err_msg)
