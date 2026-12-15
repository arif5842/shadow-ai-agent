"""Authenticated WebSocket endpoint for SHADOW HUD."""

from __future__ import annotations

import asyncio
import hmac
import json
from typing import Any

import psutil
from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from backend.ai.brain import ShadowBrain
from backend.ai.budget import BudgetManager
from backend.api.routes import (
    LOCAL_CLIENTS,
    SESSION_COOKIE_NAME,
    _execute_fast_path_action,
    _format_budget_summary,
    _handle_shadow_lifecycle,
    _run_brain_with_tools,
    get_memory_manager_from_state,
    get_storage_manager_from_state,
    get_voice_engine_from_state,
    handle_storage_chat_command,
    handle_voice_control_fast_path,
    record_chat_exchange,
    sign_session_token,
    stream_conversational_brain,
)
from backend.voice.voice_engine import split_sentences
from backend.automation.pc_controller import PCController
from backend.automation.screen_vision import ScreenVisionEngine
from backend.memory.memory_manager import MEMORY_CLEAR_PHRASES, MemoryManager
from backend.orchestrator.fast_path import FastPathMatcher
from backend.orchestrator.task_manager import TaskManager
from backend.orchestrator.task_state_manager import TaskStateManager
from backend.orchestrator.tool_registry import ToolRegistry
from backend.recovery.logger import get_logger
from backend.security.key_manager import KEY_ROTATE_CMD_RE

ws_router = APIRouter()
logger = get_logger("shadow.ws")


def _validate_ws_auth(websocket: WebSocket) -> bool:
    """Verify loopback client, strict 127.0.0.1 Origin, and valid session cookie."""
    client_host = websocket.client.host if websocket.client else ""
    if client_host not in LOCAL_CLIENTS:
        return False

    port = int(websocket.app.state.config_manager.get("app.port", 8765))
    expected_origin = f"http://127.0.0.1:{port}"
    origin = websocket.headers.get("origin", "")
    if origin != expected_origin:
        return False

    cookie_val = websocket.cookies.get(SESSION_COOKIE_NAME, "")
    secret: str = websocket.app.state.auth_secret
    expected_cookie = sign_session_token(secret)
    if not cookie_val or not hmac.compare_digest(cookie_val, expected_cookie):
        return False

    return True


def _telemetry_payload(app_state: Any) -> dict[str, Any]:
    """Collect lightweight telemetry snapshot via psutil."""
    vm = psutil.virtual_memory()
    disk = psutil.disk_usage(str(app_state.shadow_root))
    battery = psutil.sensors_battery()
    return {
        "type": "telemetry",
        "data": {
            "cpu_percent": psutil.cpu_percent(interval=None),
            "ram_used_mb": round(vm.used / (1024 * 1024), 1),
            "ram_available_mb": round(vm.available / (1024 * 1024), 1),
            "ram_total_mb": round(vm.total / (1024 * 1024), 1),
            "ram_percent": vm.percent,
            "disk_free_gb": round(disk.free / (1024 ** 3), 2),
            "disk_percent": disk.percent,
            "battery_percent": battery.percent if battery else None,
            "battery_plugged": battery.power_plugged if battery else None,
        },
    }


def _get_or_create_ws_brain(app_state: Any) -> ShadowBrain:
    brain = getattr(app_state, "shadow_brain", None)
    if brain is None:
        cfg_mgr = app_state.config_manager
        db_path = getattr(app_state, "db_path", None)
        budget = BudgetManager(
            db_path=db_path,
            caps=cfg_mgr.get("ai.budgets", {}),
            cache_ttl_hours=int(cfg_mgr.get("ai.cache_ttl_hours", 24)),
        )
        brain = ShadowBrain(config_manager=cfg_mgr, budget_manager=budget)
        km = getattr(app_state, "key_manager", None)
        if km is not None:
            for prov in ("gemini", "nvidia", "groq"):
                try:
                    k = km.get_key(prov)
                    if k:
                        brain.update_provider_key(prov, k)
                except Exception:
                    pass
        app_state.shadow_brain = brain
    return brain


def _get_or_create_ws_screen_vision(app_state: Any) -> ScreenVisionEngine:
    sv = getattr(app_state, "screen_vision", None)
    if sv is None:
        db_path = getattr(app_state, "db_path", None)
        km = getattr(app_state, "key_manager", None)
        gem_key = ""
        if km is not None:
            try:
                gem_key = km.get_key("gemini") or ""
            except Exception:
                gem_key = ""
        ledger = getattr(app_state, "security_ledger", None)
        sv = ScreenVisionEngine(
            db_path=db_path,
            gemini_api_key=gem_key,
            gemini_model=str(
                app_state.config_manager.get("ai.models.gemini.primary", "gemini-3.5-flash-lite")
            ),
            audit_callback=(
                (lambda a, t, p: ledger.log_event(a, t, p)) if ledger is not None else None
            ),
        )
        app_state.screen_vision = sv
    return sv


def _get_or_create_ws_task_manager(app_state: Any) -> TaskManager:
    tm = getattr(app_state, "task_manager", None)
    if tm is None:
        db_path = getattr(app_state, "db_path", None)
        state_mgr = TaskStateManager(db_path=db_path)
        ctrl = getattr(app_state, "pc_controller", None)
        if ctrl is None:
            ctrl = PCController()
            app_state.pc_controller = ctrl
        sv = _get_or_create_ws_screen_vision(app_state)
        registry = ToolRegistry(pc_controller=ctrl, screen_vision=sv)
        sec_mgr = getattr(app_state, "security_manager", None)
        ledger = getattr(app_state, "security_ledger", None)
        if sec_mgr is not None and ledger is not None:
            registry.set_security_hooks(
                permission_classifier=sec_mgr.classify,
                audit_hook=lambda act, tgt, pay: ledger.log_event(act, tgt, pay),
            )
        tm = TaskManager(
            state_manager=state_mgr,
            tool_registry=registry,
            brain=_get_or_create_ws_brain(app_state),
        )
        app_state.task_manager = tm
    return tm


@ws_router.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket) -> None:
    """Serve live HUD telemetry and command messages after strict auth."""
    if not _validate_ws_auth(websocket):
        await websocket.accept()
        await websocket.close(code=4401)
        logger.warning("Rejected unauthorized WebSocket connection with close code 4401.")
        return

    await websocket.accept()
    logger.info("Authenticated HUD WebSocket connected.")

    poll_interval = float(
        websocket.app.state.config_manager.get("automation.telemetry_poll_seconds", 3)
    )
    poll_interval = max(1.0, min(poll_interval, 10.0))

    async def _push_telemetry() -> None:
        while True:
            await websocket.send_text(json.dumps(_telemetry_payload(websocket.app.state)))
            try:
                sm = get_storage_manager_from_state(websocket.app.state)
                cap_state = sm.enforce_caps(sm.measure_usage(record_metric=False))
                if cap_state.get("warn"):
                    await websocket.send_text(
                        json.dumps({"type": "STORAGE_WARN", "data": cap_state})
                    )
            except Exception:
                pass
            await asyncio.sleep(poll_interval)

    telemetry_task = asyncio.create_task(_push_telemetry())
    tts_task: asyncio.Task[None] | None = None

    async def _stream_tts_over_ws(spoken_text: str) -> None:
        ve = get_voice_engine_from_state(websocket.app.state)
        if not ve.get_settings().enabled:
            return
        gen = ve._tts_generation
        sentences = split_sentences(spoken_text)[:8]
        if not sentences and spoken_text.strip():
            sentences = [spoken_text.strip()]
        tasks = [
            asyncio.create_task(ve.synthesize_sentence(sent, generation=gen))
            for sent in sentences
        ]
        try:
            for idx, tsk in enumerate(tasks):
                if gen != ve._tts_generation:
                    break
                chunk = await tsk
                if chunk.error == "Cancelled by barge-in." or gen != ve._tts_generation:
                    break
                await websocket.send_text(
                    json.dumps(
                        {
                            "type": "tts_chunk",
                            "index": idx,
                            "total": len(sentences),
                            **chunk.to_dict(),
                        }
                    )
                )
        finally:
            for tsk in tasks:
                if not tsk.done():
                    tsk.cancel()

    async def _send_reply_and_speak(payload: dict[str, Any], speak_enabled: bool) -> None:
        nonlocal tts_task
        await websocket.send_text(json.dumps(payload))
        reply_str = str(payload.get("text") or "").strip()
        if speak_enabled and reply_str:
            ve = get_voice_engine_from_state(websocket.app.state)
            if ve.get_settings().enabled:
                if tts_task is not None and not tts_task.done():
                    tts_task.cancel()
                ve.cancel_tts()
                tts_task = asyncio.create_task(_stream_tts_over_ws(reply_str))

    try:
        await websocket.send_text(
            json.dumps(
                {
                    "type": "hello",
                    "os_profile": websocket.app.state.os_profile,
                    "mode": websocket.app.state.config_manager.get("mode", "OFFLINE"),
                    "ollama_installed": websocket.app.state.ollama_installed,
                }
            )
        )
        while True:
            raw = await websocket.receive_text()
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                await websocket.send_text(
                    json.dumps({"type": "error", "error": "Invalid JSON message."})
                )
                continue

            msg_type = msg.get("type")
            if msg_type == "ping":
                await websocket.send_text(json.dumps({"type": "pong"}))
            elif msg_type == "barge_in":
                ve = get_voice_engine_from_state(websocket.app.state)
                gen = ve.cancel_tts()
                if tts_task is not None and not tts_task.done():
                    tts_task.cancel()
                await websocket.send_text(
                    json.dumps({"type": "barge_in_ack", "generation": gen})
                )
            elif msg_type == "speak":
                speak_text = str(msg.get("text", "")).strip()
                if speak_text:
                    if tts_task is not None and not tts_task.done():
                        tts_task.cancel()
                    ve = get_voice_engine_from_state(websocket.app.state)
                    ve.cancel_tts()
                    tts_task = asyncio.create_task(_stream_tts_over_ws(speak_text))
            elif msg_type == "command":
                text = str(msg.get("text", "")).strip()
                speak_requested = bool(msg.get("speak", False))
                if not text:
                    await _send_reply_and_speak(
                        {
                            "type": "reply",
                            "fast_path": False,
                            "provider": "local-foundation",
                            "text": "Boss, command khali tha.",
                        },
                        speak_requested,
                    )
                    continue

                lower_text = text.lower()
                storage_cmd = handle_storage_chat_command(text, websocket.app.state)
                if storage_cmd is not None:
                    await websocket.send_text(
                        json.dumps(
                            {
                                "type": "reply",
                                "fast_path": True,
                                "provider": "storage-manager",
                                "storage": storage_cmd.get("storage"),
                                "open_storage_wipe_modal": storage_cmd.get("open_storage_wipe_modal", False),
                                "text": storage_cmd.get("reply", ""),
                            }
                        )
                    )
                    continue

                if any(phrase in lower_text for phrase in MEMORY_CLEAR_PHRASES):
                    mm = getattr(websocket.app.state, "memory_manager", None)
                    if mm is None:
                        mm = MemoryManager(db_path=getattr(websocket.app.state, "db_path", None))
                        websocket.app.state.memory_manager = mm
                    mm.purge_all_memory()
                    await websocket.send_text(
                        json.dumps(
                            {
                                "type": "reply",
                                "fast_path": True,
                                "provider": "memory-manager",
                                "text": "Boss, meri memory clear kar di hai (audit ledger safe hai).",
                            }
                        )
                    )
                    continue

                if "shadow, group mode band karo" in lower_text:
                    tm = _get_or_create_ws_task_manager(websocket.app.state)
                    tm.swarm_disabled_by_user = True
                    await websocket.send_text(
                        json.dumps(
                            {
                                "type": "reply",
                                "fast_path": True,
                                "provider": "task-manager",
                                "text": "Boss, group mode band kar diya — ab Chain Mode mein kaam karunga.",
                            }
                        )
                    )
                    continue

                if "shadow, khud ko rebuild karo" in lower_text:
                    await websocket.send_text(
                        json.dumps(
                            {
                                "type": "reply",
                                "fast_path": True,
                                "provider": "evolution-manager",
                                "open_evolution_panel": True,
                                "text": (
                                    "Boss, Evolution & System tab khol raha hoon. "
                                    "Staged rebuild (not atomic) ke liye diff preview aur Level 3 approval zaroori hai."
                                ),
                            }
                        )
                    )
                    continue

                rot_match = KEY_ROTATE_CMD_RE.search(text)
                if rot_match:
                    prov = rot_match.group(1).lower()
                    await websocket.send_text(
                        json.dumps(
                            {
                                "type": "reply",
                                "fast_path": True,
                                "provider": "key-manager",
                                "open_key_rotation_modal": True,
                                "target_provider": prov,
                                "text": (
                                    f"Boss, Security & Keys panel mein {prov} ki nayi key daalo. "
                                    "Is window ka screen recording band kar do."
                                ),
                            }
                        )
                    )
                    continue

                matcher = getattr(websocket.app.state, "fast_path_matcher", None)
                if matcher is None:
                    matcher = FastPathMatcher()
                    websocket.app.state.fast_path_matcher = matcher

                fp_match = matcher.match(text)
                if fp_match is not None:
                    hud_action = None
                    if fp_match.tool_name == "shadow_lifecycle":
                        hud_action, reply_text = _handle_shadow_lifecycle(
                            str(fp_match.arguments.get("action", "")), websocket.app.state
                        )
                    elif fp_match.tool_name == "voice_control":
                        enabled, reply_text = handle_voice_control_fast_path(
                            fp_match.arguments, websocket.app.state
                        )
                        if not enabled and tts_task is not None and not tts_task.done():
                            tts_task.cancel()
                        await websocket.send_text(
                            json.dumps(
                                {
                                    "type": "reply",
                                    "fast_path": True,
                                    "matched_ms": fp_match.matched_ms,
                                    "voice_enabled": enabled,
                                    "provider": "fast-path-local",
                                    "text": reply_text,
                                }
                            )
                        )
                        continue
                    elif fp_match.tool_name == "token_budget":
                        brain_ws = _get_or_create_ws_brain(websocket.app.state)
                        _, reply_text = _format_budget_summary(brain_ws)
                    else:
                        ctrl = getattr(websocket.app.state, "pc_controller", None)
                        if ctrl is None:
                            ctrl = PCController()
                            websocket.app.state.pc_controller = ctrl
                        sv = _get_or_create_ws_screen_vision(websocket.app.state)
                        try:
                            _, reply_text = _execute_fast_path_action(
                                fp_match, ctrl, sv, websocket.app.state.config_manager
                            )
                        except Exception as exc:
                            reply_text = f"Boss, {fp_match.intent} failed: {exc}"
                    payload: dict[str, Any] = {
                        "type": "reply",
                        "fast_path": True,
                        "matched_ms": fp_match.matched_ms,
                        "provider": "fast-path-local",
                        "text": reply_text,
                    }
                    if hud_action:
                        payload["hud_action"] = hud_action
                    await _send_reply_and_speak(payload, speak_requested)
                    continue

                brain = _get_or_create_ws_brain(websocket.app.state)
                tm = _get_or_create_ws_task_manager(websocket.app.state)
                mm = get_memory_manager_from_state(websocket.app.state)
                history = mm.get_turns("default", limit=10)

                await websocket.send_text(json.dumps({"type": "status", "state": "thinking"}))

                async def _ws_step_callback(step_event: dict[str, Any]) -> None:
                    await websocket.send_text(json.dumps(step_event))

                brain.set_step_callback(_ws_step_callback)

                active_mode = str(
                    websocket.app.state.config_manager.get("mode", "OFFLINE")
                ).upper()
                target_mon = int(
                    websocket.app.state.config_manager.get("automation.target_monitor", 1)
                )
                blur_notif = bool(
                    websocket.app.state.config_manager.get(
                        "automation.blur_taskbar_notifications", False
                    )
                )
                ve_ws = get_voice_engine_from_state(websocket.app.state)
                can_stream_tts = speak_requested and ve_ws.get_settings().enabled
                sentence_q: asyncio.Queue[str | None] | None = None
                tts_gen_id: int | None = None
                if can_stream_tts:
                    if tts_task is not None and not tts_task.done():
                        tts_task.cancel()
                    tts_gen_id = ve_ws.cancel_tts()
                    sentence_q = asyncio.Queue()

                    async def _live_sentence_tts_worker(
                        q: asyncio.Queue[str | None], gen: int
                    ) -> None:
                        idx = 0
                        while True:
                            sent = await q.get()
                            if sent is None or gen != ve_ws._tts_generation:
                                break
                            chunk = await ve_ws.synthesize_sentence(sent, generation=gen)
                            if chunk.error == "Cancelled by barge-in." or gen != ve_ws._tts_generation:
                                break
                            await websocket.send_text(
                                json.dumps(
                                    {
                                        "type": "tts_chunk",
                                        "index": idx,
                                        **chunk.to_dict(),
                                    }
                                )
                            )
                            idx += 1

                    tts_task = asyncio.create_task(_live_sentence_tts_worker(sentence_q, tts_gen_id))

                async def _on_sentence(sent: str) -> None:
                    await websocket.send_text(json.dumps({"type": "reply_chunk", "text": sent}))
                    if sentence_q is not None:
                        await sentence_q.put(sent)

                try:
                    result, tools_used, pending_cloud = await stream_conversational_brain(
                        brain=brain,
                        tm=tm,
                        user_message=text,
                        history=history,
                        mode=active_mode,
                        on_sentence=_on_sentence,
                        target_monitor=target_mon,
                        blur_taskbar_notifications=blur_notif,
                    )
                finally:
                    brain.set_step_callback(None)
                    if sentence_q is not None:
                        await sentence_q.put(None)
                record_chat_exchange(websocket.app.state, text, result.text or "")
                await websocket.send_text(
                    json.dumps(
                        {
                            "type": "reply",
                            "fast_path": False,
                            "streamed_tts": can_stream_tts,
                            "provider": result.provider,
                            "model": result.model,
                            "tools_used": tools_used,
                            "pending_cloud_upload": pending_cloud,
                            "switch_notices": result.switch_notices,
                            "text": result.text,
                        }
                    )
                )
    except WebSocketDisconnect:
        logger.info("HUD WebSocket disconnected.")
    finally:
        if tts_task is not None and not tts_task.done():
            tts_task.cancel()
        telemetry_task.cancel()
        try:
            await telemetry_task
        except asyncio.CancelledError:
            pass
