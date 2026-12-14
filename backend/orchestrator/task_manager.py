"""Dual-mode task orchestrator: Chain Mode, RAM-guarded Group Swarm DAG, and File Conflict HALT."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

import psutil

from backend.ai.brain import ShadowBrain
from backend.orchestrator.task_state_manager import TaskStateManager
from backend.orchestrator.tool_registry import ToolRegistry
from backend.recovery.logger import get_logger

logger = get_logger("shadow.task_manager")

SWARM_MIN_RAM_BYTES = 3 * 1024 * 1024 * 1024  # 3 GB
OLLAMA_HELPER_MIN_RAM_BYTES = 2 * 1024 * 1024 * 1024  # 2 GB

_ACTION_INTENT_KEYWORDS = (
    "build",
    "create",
    "generate",
    "implement",
    "refactor",
    "redesign",
    "rebuild",
    "develop",
    "fix",
    "banao",
    "likho",
    "karo",
)

AuditHook = Callable[[str, str, dict[str, Any]], None]
PlannerFn = Callable[[str, list[dict[str, Any]]], Awaitable[dict[str, Any]]]


@dataclass
class FileConflictHalt:
    """Represents a halted file-write collision awaiting explicit user selection."""

    conflict_id: str
    file_path: str
    task_a_id: str
    task_a_preview: str
    task_b_id: str
    task_b_preview: str
    modal_prompt: str
    resolution: str | None = None  # "task_a" | "task_b" | "cancel_both"


class FileConflictError(RuntimeError):
    """Raised when two roles or concurrent tasks attempt to modify the same file."""

    def __init__(self, conflict: FileConflictHalt) -> None:
        self.conflict = conflict
        super().__init__(conflict.modal_prompt)


@dataclass
class TaskExecutionReport:
    """Outcome summary returned by TaskManager."""

    task_id: str
    ok: bool
    mode: str  # "CHAIN" | "SWARM"
    state: str
    results: list[dict[str, Any]] = field(default_factory=list)
    notices: list[str] = field(default_factory=list)
    conflict: FileConflictHalt | None = None


def is_creation_action_intent(
    prompt: str,
    llm_yes_no: Callable[[str], bool] | None = None,
) -> bool:
    """Heuristic + optional LLM yes/no classifier for creation/action tasks."""
    lower = (prompt or "").lower()
    if "shadow, group mode mein kaam karo" in lower:
        return True
    heuristic_hit = any(kw in lower for kw in _ACTION_INTENT_KEYWORDS)
    if not heuristic_hit:
        return False
    if llm_yes_no is not None:
        return bool(llm_yes_no(prompt))
    return True


def _topological_sort_nodes(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Sort DAG nodes sequentially in dependency order; raise on cycles."""
    by_id = {str(n["id"]): n for n in nodes}
    visited: dict[str, int] = {}  # 0=unvisited, 1=visiting, 2=done
    ordered: list[dict[str, Any]] = []

    def _visit(node_id: str) -> None:
        state = visited.get(node_id, 0)
        if state == 1:
            raise ValueError(f"Cycle detected in swarm DAG at node {node_id!r}.")
        if state == 2:
            return
        visited[node_id] = 1
        node = by_id[node_id]
        for dep in node.get("depends_on", []):
            dep_id = str(dep)
            if dep_id in by_id:
                _visit(dep_id)
        visited[node_id] = 2
        ordered.append(node)

    for nid in by_id:
        if visited.get(nid, 0) == 0:
            _visit(nid)
    return ordered


class TaskManager:
    """Coordinates Chain vs RAM-guarded Group Swarm execution and File Conflict HALT."""

    def __init__(
        self,
        state_manager: TaskStateManager | None = None,
        tool_registry: ToolRegistry | None = None,
        brain: ShadowBrain | None = None,
        audit_hook: AuditHook | None = None,
        ram_bytes_fn: Callable[[], int] | None = None,
    ) -> None:
        self.state_mgr = state_manager or TaskStateManager()
        self.tools = tool_registry or ToolRegistry()
        self.brain = brain
        self._audit = audit_hook
        self._ram_bytes_fn = ram_bytes_fn or (lambda: int(psutil.virtual_memory().available))
        self.swarm_disabled_by_user = False

        # Active file modification claims: canonical_path_lower -> (task_id, role_or_preview)
        self._active_file_claims: dict[str, tuple[str, str]] = {}
        self.pending_conflicts: dict[str, FileConflictHalt] = {}

    def _emit_audit(self, action_type: str, target: str, payload: dict[str, Any]) -> None:
        if self._audit is not None:
            self._audit(action_type, target, payload)
        else:
            logger.info("TASK_AUDIT %s | target=%s | %s", action_type, target, payload)

    def available_ram_bytes(self) -> int:
        return int(self._ram_bytes_fn())

    def should_use_swarm(
        self,
        prompt: str,
        *,
        estimated_files: int = 1,
        estimated_lines: int = 0,
        distinct_module_tools: int = 1,
        is_self_evolution_or_redesign: bool = False,
        llm_yes_no: Callable[[str], bool] | None = None,
    ) -> tuple[bool, str]:
        """Evaluate all 3 mandatory Group Swarm gates."""
        lower = (prompt or "").lower()
        if "shadow, group mode band karo" in lower:
            self.swarm_disabled_by_user = True
            return False, "Group mode user command se band kiya gaya."
        if "shadow, group mode mein kaam karo" in lower:
            self.swarm_disabled_by_user = False

        if self.swarm_disabled_by_user:
            return False, "Group mode user ne band rakha hai — Chain Mode active."

        if not is_creation_action_intent(prompt, llm_yes_no=llm_yes_no):
            return False, "Creation/action intent false — Chain Mode."

        heavy_signal = (
            estimated_files > 5
            or estimated_lines > 2000
            or is_self_evolution_or_redesign
            or distinct_module_tools >= 3
            or ("shadow, group mode mein kaam karo" in lower)
        )
        if not heavy_signal:
            return False, "Task lightweight hai — Chain Mode."

        avail = self.available_ram_bytes()
        if avail < SWARM_MIN_RAM_BYTES:
            avail_gb = round(avail / (1024 ** 3), 2)
            return (
                False,
                f"Available RAM {avail_gb} GB < 3.0 GB guard — Chain Mode fallback.",
            )

        return True, "All Group Swarm criteria satisfied (>=3 GB RAM & heavy creation task)."

    @staticmethod
    def _canonical_claim_key(file_path: str) -> str:
        return str(Path(file_path).resolve(strict=False)).lower()

    def claim_file_for_modification(
        self,
        task_id: str,
        file_path: str,
        preview: str,
    ) -> None:
        """Register an advisory file claim; IMMEDIATELY HALT on concurrent collision."""
        key = self._canonical_claim_key(file_path)
        existing = self._active_file_claims.get(key)
        if existing is not None:
            other_task_id, other_preview = existing
            conflict_id = str(uuid.uuid4())
            modal = (
                f"Boss, do tasks/roles same file {file_path} ko modify kar rahe hain. "
                f"Kaunsa version rakhein? [{other_preview}] [{preview}] [Cancel both]"
            )
            conflict = FileConflictHalt(
                conflict_id=conflict_id,
                file_path=file_path,
                task_a_id=other_task_id,
                task_a_preview=other_preview,
                task_b_id=task_id,
                task_b_preview=preview,
                modal_prompt=modal,
            )
            self.pending_conflicts[conflict_id] = conflict
            # Immediately halt both offending operations
            for tid in {other_task_id, task_id}:
                if self.state_mgr.get_task(tid) is not None:
                    self.state_mgr.transition_state(
                        tid,
                        "PAUSED",
                        error_text=f"FILE_CONFLICT_HALT: {file_path}",
                    )
            self._emit_audit(
                "FILE_CONFLICT_HALT",
                file_path,
                {
                    "conflict_id": conflict_id,
                    "task_a_id": other_task_id,
                    "task_b_id": task_id,
                },
            )
            raise FileConflictError(conflict)

        self._active_file_claims[key] = (task_id, preview)

    def release_file_claim(self, task_id: str, file_path: str) -> None:
        key = self._canonical_claim_key(file_path)
        existing = self._active_file_claims.get(key)
        if existing is not None and existing[0] == task_id:
            self._active_file_claims.pop(key, None)

    def resolve_file_conflict(self, conflict_id: str, choice: str) -> dict[str, Any]:
        """Require explicit user selection: 'task_a', 'task_b', or 'cancel_both'."""
        conflict = self.pending_conflicts.get(conflict_id)
        if conflict is None:
            raise KeyError(f"Unknown conflict_id: {conflict_id}")
        norm_choice = choice.lower().strip()
        if norm_choice not in {"task_a", "task_b", "cancel_both"}:
            raise ValueError("Choice must be 'task_a', 'task_b', or 'cancel_both'.")

        conflict.resolution = norm_choice
        key = self._canonical_claim_key(conflict.file_path)
        self._active_file_claims.pop(key, None)

        if norm_choice == "cancel_both":
            for tid in {conflict.task_a_id, conflict.task_b_id}:
                if self.state_mgr.get_task(tid) is not None:
                    self.state_mgr.cancel_task(tid)
        elif norm_choice == "task_a":
            if self.state_mgr.get_task(conflict.task_b_id) is not None:
                self.state_mgr.cancel_task(conflict.task_b_id)
            if self.state_mgr.get_task(conflict.task_a_id) is not None:
                self.state_mgr.transition_state(conflict.task_a_id, "RUNNING")
            self._active_file_claims[key] = (conflict.task_a_id, conflict.task_a_preview)
        else:
            if self.state_mgr.get_task(conflict.task_a_id) is not None:
                self.state_mgr.cancel_task(conflict.task_a_id)
            if self.state_mgr.get_task(conflict.task_b_id) is not None:
                self.state_mgr.transition_state(conflict.task_b_id, "RUNNING")
            self._active_file_claims[key] = (conflict.task_b_id, conflict.task_b_preview)

        self.pending_conflicts.pop(conflict_id, None)
        return {"ok": True, "conflict_id": conflict_id, "resolution": norm_choice}

    def _assign_role_provider(self, role: str) -> str:
        role_map = {
            "planner": "gemini",
            "code_builder": "nvidia",
            "auditor": "groq",
            "local_helper": "ollama",
        }
        if role == "local_helper" and self.available_ram_bytes() < OLLAMA_HELPER_MIN_RAM_BYTES:
            return "groq"
        return role_map.get(role, "gemini")

    async def execute_task(
        self,
        title: str,
        steps: list[dict[str, Any]],
        *,
        mode_execution: str = "OFFLINE",
        confirmed: bool = False,
        estimated_files: int = 1,
        estimated_lines: int = 0,
        distinct_module_tools: int = 1,
        is_self_evolution_or_redesign: bool = False,
        planner_fn: PlannerFn | None = None,
        task_id: str | None = None,
    ) -> TaskExecutionReport:
        """Execute a task via Chain Mode or Group Swarm DAG with checkpointing."""
        use_swarm, reason = self.should_use_swarm(
            title,
            estimated_files=estimated_files,
            estimated_lines=estimated_lines,
            distinct_module_tools=distinct_module_tools,
            is_self_evolution_or_redesign=is_self_evolution_or_redesign,
        )
        notices: list[str] = [reason]

        # Create or resume task
        existing = self.state_mgr.get_task(task_id) if task_id else None
        if existing is None:
            tid = self.state_mgr.create_task(
                title=title,
                mode="SWARM" if use_swarm else "CHAIN",
                pending_steps=steps,
                task_id=task_id,
            )
        else:
            tid = existing["task_id"]
            self.state_mgr.transition_state(tid, "RECOVERING")

        exec_mode = "SWARM" if use_swarm else "CHAIN"
        dag_nodes: list[dict[str, Any]] = []

        if use_swarm:
            self.state_mgr.transition_state(tid, "PLANNING", mode="SWARM")
            if planner_fn is not None:
                try:
                    dag = await planner_fn(title, steps)
                    dag_nodes = list(dag.get("nodes", []))
                    self.state_mgr.transition_state(
                        tid, "SWARM_EXECUTING", mode="SWARM", swarm_graph={"nodes": dag_nodes}
                    )
                except Exception as exc:
                    # Planner dropped -> degrade cleanly to Chain Mode
                    exec_mode = "CHAIN"
                    self._emit_audit(
                        "SWARM_DEGRADED",
                        tid,
                        {"reason": f"Planner dropped: {exc}"},
                    )
                    notices.append(
                        f"Boss, Planner drop hua ({exc}) — SWARM_DEGRADED, Chain Mode mein continue kar raha hoon."
                    )
            if not dag_nodes:
                dag_nodes = [
                    {
                        "id": str(s.get("step_id", f"step_{i+1}")),
                        "role": s.get("role", "code_builder"),
                        "tool_name": s["tool_name"],
                        "arguments": s.get("arguments", {}),
                        "idempotency_key": s.get("idempotency_key", f"{tid}:step_{i+1}"),
                        "depends_on": [f"step_{i}"] if i > 0 and "id" not in s else s.get("depends_on", []),
                    }
                    for i, s in enumerate(steps)
                ]
                if exec_mode == "SWARM":
                    self.state_mgr.transition_state(
                        tid, "SWARM_EXECUTING", mode="SWARM", swarm_graph={"nodes": dag_nodes}
                    )

        if exec_mode == "CHAIN":
            self.state_mgr.transition_state(tid, "RUNNING", mode="CHAIN")
            if not dag_nodes:
                dag_nodes = [
                    {
                        "id": str(s.get("step_id", f"step_{i+1}")),
                        "role": "chain",
                        "tool_name": s["tool_name"],
                        "arguments": s.get("arguments", {}),
                        "idempotency_key": s.get("idempotency_key", f"{tid}:step_{i+1}"),
                        "depends_on": [],
                    }
                    for i, s in enumerate(steps)
                ]
        else:
            dag_nodes = _topological_sort_nodes(dag_nodes)

        results: list[dict[str, Any]] = []
        claimed_files_this_task: set[tuple[str, str]] = set()
        try:
            for node in dag_nodes:
                # Re-check 3 GB RAM guard mid-swarm
                if exec_mode == "SWARM" and self.available_ram_bytes() < SWARM_MIN_RAM_BYTES:
                    exec_mode = "CHAIN"
                    self._emit_audit("SWARM_DEGRADED", tid, {"reason": "RAM dropped below 3 GB"})
                    self.state_mgr.transition_state(tid, "RUNNING", mode="CHAIN")
                    notices.append("Boss, free RAM 3 GB se kam hui — Chain Mode pe degrade kiya.")

                step_id = str(node["id"])
                idem_key = str(node.get("idempotency_key") or f"{tid}:{step_id}")

                # Crash recovery: skip already-completed idempotency keys
                if self.state_mgr.has_completed_idempotency_key(tid, idem_key):
                    task_snap = self.state_mgr.get_task(tid) or {}
                    prev_res = (
                        task_snap.get("checkpoints", {})
                        .get("step_results", {})
                        .get(step_id, {"skipped_replay": True})
                    )
                    results.append({"step_id": step_id, "replayed": False, "resumed": True, "envelope": prev_res})
                    continue

                tool_name = str(node["tool_name"])
                args = dict(node.get("arguments", {}))
                role = str(node.get("role", "chain"))
                assigned_provider = self._assign_role_provider(role) if exec_mode == "SWARM" else "chain"

                # File Conflict HALT check for mutating file operations
                conflict_paths: list[str] = []
                if tool_name == "file_op" and str(args.get("operation", "")).lower() in {
                    "create",
                    "write",
                    "rename",
                    "move",
                    "delete",
                }:
                    if args.get("path"):
                        conflict_paths.append(str(args["path"]))
                    if args.get("dest_path"):
                        conflict_paths.append(str(args["dest_path"]))

                for cpath in conflict_paths:
                    # Within the same swarm, distinct role-workers touching same file ALSO triggers HALT
                    claim_owner = f"{tid}:{role}" if exec_mode == "SWARM" else tid
                    self.claim_file_for_modification(
                        claim_owner, cpath, f"{role} -> {step_id}"
                    )
                    claimed_files_this_task.add((claim_owner, cpath))

                envelope = await self.tools.execute_validated_pipeline(
                    tool_name=tool_name,
                    raw_arguments=args,
                    mode=mode_execution,
                    confirmed=confirmed,
                )
                self.state_mgr.record_step_checkpoint(tid, step_id, idem_key, envelope)
                results.append(
                    {
                        "step_id": step_id,
                        "role": role,
                        "provider": assigned_provider,
                        "envelope": envelope,
                    }
                )
                if not envelope.get("ok"):
                    self.state_mgr.transition_state(
                        tid, "FAILED", error_text=str(envelope.get("error"))
                    )
                    return TaskExecutionReport(
                        task_id=tid,
                        ok=False,
                        mode=exec_mode,
                        state="FAILED",
                        results=results,
                        notices=notices,
                    )

            self.state_mgr.transition_state(tid, "COMPLETED", mode=exec_mode)
            return TaskExecutionReport(
                task_id=tid,
                ok=True,
                mode=exec_mode,
                state="COMPLETED",
                results=results,
                notices=notices,
            )
        except FileConflictError as exc:
            return TaskExecutionReport(
                task_id=tid,
                ok=False,
                mode=exec_mode,
                state="PAUSED",
                results=results,
                notices=notices,
                conflict=exc.conflict,
            )
        finally:
            for owner, cpath in claimed_files_this_task:
                self.release_file_claim(owner, cpath)
