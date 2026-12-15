"""HTTP API routes for SHADOW."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import re
import time
from typing import Any, Awaitable, Callable

import psutil
from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from pydantic import BaseModel

from backend.ai.adapters import ProviderError
from backend.ai.brain import CLOUD_PROVIDERS, BrainResult, ShadowBrain
from backend.ai.budget import BudgetExceededError, BudgetManager
from backend.ai.plan_reviewer import PlanReviewer
from backend.ai.prompts import build_system_prompt, wrap_untrusted_content
from backend.automation.pc_controller import PCController
from backend.automation.screen_vision import ScreenVisionEngine
from backend.memory.database import db_session
from backend.memory.memory_manager import MEMORY_CLEAR_PHRASES, MemoryManager
from backend.memory.supabase_sync import DEFAULT_SUPABASE_URL, SupabaseMemorySync
from backend.orchestrator.fast_path import FastPathMatcher, get_local_pc_stats_summary
from backend.orchestrator.skill_manager import (
    SkillManager,
    SkillPermissionError,
    SkillValidationError,
)
from backend.orchestrator.task_manager import TaskManager
from backend.orchestrator.task_state_manager import TaskStateManager
from backend.orchestrator.tool_registry import ToolRegistry
from backend.recovery.logger import get_logger
from backend.recovery.recovery_manager import RecoveryManager
from backend.recovery.self_evolution_manager import SelfEvolutionManager
from backend.security.key_manager import KEY_ROTATE_CMD_RE, KeyManager
from backend.security.security_ledger import SecurityLedger
from backend.security.security_manager import SecurityManager
from backend.memory.storage_manager import StorageManager
from backend.voice.voice_engine import SentenceStreamBuffer, VoiceEngine, split_sentences

router = APIRouter()
logger = get_logger("shadow.api")

SESSION_COOKIE_NAME = "shadow_session"
LOCAL_CLIENTS = frozenset({"127.0.0.1", "::1"})


def sign_session_token(secret: str, scope: str = "shadow-hud-v1") -> str:
    """Create a deterministic HMAC-SHA256 session cookie value."""
    return hmac.new(
        secret.encode("utf-8"),
        scope.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def verify_localhost_client(request: Request) -> str:
    """Ensure the request originates from loopback."""
    client_host = request.client.host if request.client else ""
    if client_host not in LOCAL_CLIENTS:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Localhost access only.",
        )
    return client_host


def verify_api_auth(
    request: Request,
    x_shadow_local_secret: str | None = Header(default=None),
) -> None:
    """Validate localhost origin plus session cookie (or local CLI secret for shutdown)."""
    verify_localhost_client(request)
    port = int(request.app.state.config_manager.get("app.port", 8765))
    allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
    host = request.headers.get("host", "")
    if host not in allowed_hosts:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid Host header.",
        )

    origin = request.headers.get("origin")
    allowed_origins = {f"http://127.0.0.1:{port}", f"http://localhost:{port}"}
    if origin is not None and origin not in allowed_origins:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid Origin header.",
        )

    secret: str = request.app.state.auth_secret

    # Allow local Stop_Shadow.bat shutdown via server-side secret header over loopback
    if (
        request.url.path == "/api/shutdown"
        and x_shadow_local_secret is not None
        and hmac.compare_digest(x_shadow_local_secret, secret)
    ):
        return

    cookie_val = request.cookies.get(SESSION_COOKIE_NAME)
    expected = sign_session_token(secret)
    if not cookie_val or not hmac.compare_digest(cookie_val, expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing or invalid session cookie.",
        )

    if request.method in {"POST", "PUT", "PATCH", "DELETE"} and origin is None:
        sec_fetch = request.headers.get("sec-fetch-site", "")
        if sec_fetch not in {"same-origin", "none"}:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Origin header required for state-changing requests.",
            )


def _check_chain_present(db_path: Any) -> bool:
    """Phase 1 ledger presence check (full cryptographic verification added in Phase 5)."""
    try:
        with db_session(db_path) as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM ledger_blocks"
            ).fetchone()
            return bool(row and row["cnt"] >= 1)
    except Exception as exc:
        logger.warning("Health check DB query failed: %s", exc)
        return False


class ModeUpdateRequest(BaseModel):
    mode: str | None = None
    language: str | None = None


class ChatPreviewRequest(BaseModel):
    message: str


class CloudUploadPrepareRequest(BaseModel):
    question: str
    monitor_index: int | None = None


class CloudUploadDecisionRequest(BaseModel):
    request_id: str
    approve: bool = False


class ConflictResolutionRequest(BaseModel):
    choice: str


class KeyRotateRequest(BaseModel):
    provider: str
    new_key: str


class EvolutionStageRequest(BaseModel):
    proposed_files: dict[str, str]
    reason: str = "User-initiated staged rebuild"


class EvolutionDecisionRequest(BaseModel):
    stage_id: str
    level3_approved: bool = False


class EvolutionRollbackRequest(BaseModel):
    timestamp: str
    reason: str = "Manual user rollback"


class VoiceSettingsRequest(BaseModel):
    enabled: bool | None = None
    online_tts_enabled: bool | None = None
    wake_word_enabled: bool | None = None
    continuous_mode: bool | None = None
    rate: float | None = None
    pitch: float | None = None
    volume: float | None = None


class VoiceTTSRequest(BaseModel):
    text: str
    sentence_stream: bool = True


class VoiceSTTRequest(BaseModel):
    duration_seconds: float = 4.0
    language: str | None = None


class CleanupRequest(BaseModel):
    target: str = "all"


class CleanupWipeRequest(BaseModel):
    confirmation: str = ""
    level3_approved: bool = False


def get_storage_manager_from_state(app_state: Any) -> StorageManager:
    """Lazily initialize and attach StorageManager on FastAPI app.state."""
    sm = getattr(app_state, "storage_manager", None)
    if sm is None:
        sm = StorageManager(
            shadow_root=getattr(app_state, "shadow_root", None),
            db_path=getattr(app_state, "db_path", None),
            config_manager=getattr(app_state, "config_manager", None),
            ledger=getattr(app_state, "security_ledger", None),
        )
        app_state.storage_manager = sm
    return sm


def handle_storage_chat_command(text: str, app_state: Any) -> dict[str, Any] | None:
    """Handle Section 23.6 Hinglish storage and cleanup chat commands uniformly."""
    lower = text.strip().lower()
    sm = get_storage_manager_from_state(app_state)
    mode = str(app_state.config_manager.get("mode", "OFFLINE")).upper()

    if "storage dikhao" in lower:
        usage = sm.measure_usage(record_metric=True)
        caps = sm.enforce_caps(usage)
        cats = usage["by_category_human"]
        reply = (
            f"Boss, SHADOW storage: {usage['total_human']} / {usage['total_cap_human']} "
            f"({usage['usage_percent']}%). "
            f"DB: {cats['db']}, Logs: {cats['logs']}, Backups: {cats['backups']}, "
            f"Skills: {cats['skills']}, Screenshots: {cats['screenshots']}, "
            f"Temp: {cats['temp']}, Cache: {cats['cache']}, "
            f"Ollama (read-only): {usage['ollama_cache_human']}."
        )
        if caps.get("warning_message"):
            reply += f" {caps['warning_message']}"
        return {
            "ok": True,
            "fast_path": True,
            "provider": "storage-manager",
            "mode": mode,
            "storage": usage,
            "reply": reply,
        }

    if "sab kuch clear karo" in lower:
        return {
            "ok": True,
            "fast_path": True,
            "provider": "storage-manager",
            "mode": mode,
            "open_storage_wipe_modal": True,
            "reply": (
                "Boss, sab kuch clear karne ke liye Settings mein exact 'CONFIRM WIPE' "
                "type karke Level 3 confirm karo (ledger, active tasks, protected files aur skills safe rahenge)."
            ),
        }

    if "purani chat clear karo" in lower:
        res = sm.prune_old_conversations()
        return {
            "ok": True,
            "fast_path": True,
            "provider": "storage-manager",
            "mode": mode,
            "cleanup": res,
            "reply": f"Boss, purani chat history prune ho gayi ({res['items_removed']} rows, {res['freed_bytes']} bytes freed; summaries/ledger safe).",
        }

    if "backups clear karo" in lower:
        res = sm.prune_backups()
        return {
            "ok": True,
            "fast_path": True,
            "provider": "storage-manager",
            "mode": mode,
            "cleanup": res,
            "reply": f"Boss, purane backups clear ho gaye (last 5 pre_promote + 3 autosave safe; {res['items_removed']} items removed).",
        }

    if "screenshots clear karo" in lower:
        res = sm.clear_screenshots()
        return {
            "ok": True,
            "fast_path": True,
            "provider": "storage-manager",
            "mode": mode,
            "cleanup": res,
            "reply": f"Boss, workspace/screenshots/ clear kar diya ({res['items_removed']} files, {res['freed_bytes']} bytes freed).",
        }

    if "cleanup karo" in lower:
        res = sm.retention_jobs()
        return {
            "ok": True,
            "fast_path": True,
            "provider": "storage-manager",
            "mode": mode,
            "cleanup": res,
            "reply": f"Boss, safe cleanup complete — {res['freed_human']} freed ({res['items_removed']} items). Ledger aur active tasks safe hain.",
        }

    return None


def get_voice_engine_from_state(app_state: Any) -> VoiceEngine:
    """Lazily initialize and attach VoiceEngine on FastAPI app.state."""
    ve = getattr(app_state, "voice_engine", None)
    if ve is None:
        ve = VoiceEngine(config_manager=getattr(app_state, "config_manager", None))
        app_state.voice_engine = ve
    return ve


def handle_voice_control_fast_path(
    arguments: dict[str, Any], app_state: Any
) -> tuple[bool, str]:
    """Handle fast-path voice status queries and mute/unmute toggles consistently."""
    ve = get_voice_engine_from_state(app_state)
    if arguments.get("action") == "status":
        st = ve.get_status()
        mic_ok = bool((st.get("microphone") or {}).get("available"))
        voice_enabled = bool(st.get("enabled", True))
        tts_eng = str(st.get("tts_active_engine", "sapi5")).upper()
        if mic_ok and voice_enabled:
            reply = (
                f"Haan Boss, mic ready hai aur {tts_eng} voice output bhi on hai — "
                "aap bol kar ya likh kar koi bhi kaam de sakte hain!"
            )
        elif mic_ok:
            reply = (
                "Haan Boss, mic ready hai (aapki aawaz sun sakta hoon), par abhi voice output mute hai — "
                "'bol kar batao' likho agar voice chalu karni ho."
            )
        elif voice_enabled:
            reply = (
                f"Boss, abhi microphone detect nahi hua, lekin aap jo likhenge main turant samajh kar "
                f"{tts_eng} voice se bol kar jawab de sakta hoon."
            )
        else:
            reply = "Boss, abhi mic available nahi hai aur voice mute hai — aap likh kar koi bhi command de sakte hain."
        return voice_enabled, reply

    enabled = bool(arguments.get("enabled", True))
    app_state.config_manager.update({"voice": {"enabled": enabled}})
    if not enabled:
        ve.cancel_tts()
        reply = "Boss, voice mute kar di hai — ab sirf text mein reply karunga."
    else:
        reply = "Boss, voice mode on kar diya hai — ab har reply bol kar bhi bataunga."
    return enabled, reply


def _verify_health_chain(request: Request) -> bool:
    ledger = getattr(request.app.state, "security_ledger", None)
    db_path = getattr(request.app.state, "db_path", None)
    if ledger is not None:
        try:
            res = ledger.verify_chain_and_files(log_on_tamper=False)
            if not res["ok"] and res.get("chain_error") and "Access is denied" in str(res.get("chain_error")):
                return _check_chain_present(db_path)
            return bool(res["ok"])
        except Exception:
            pass
    return _check_chain_present(db_path)


@router.get("/health")
def health(request: Request) -> dict[str, Any]:
    """Localhost-only unauthenticated health check used by self-evolution watchdog."""
    verify_localhost_client(request)
    started_at: float = request.app.state.started_monotonic
    version: str = str(request.app.state.config_manager.get("app.version", "0.1.0"))
    chain_valid = _verify_health_chain(request)
    return {
        "status": "ok",
        "chain_valid": chain_valid,
        "uptime_s": int(max(0.0, time.monotonic() - started_at)),
        "version": version,
    }


@router.get("/api/status", dependencies=[Depends(verify_api_auth)])
def get_status(request: Request) -> dict[str, Any]:
    """Return OS profile, active mode, telemetry snapshot, and Phase 1 status."""
    cfg = request.app.state.config_manager.get_all()
    vm = psutil.virtual_memory()
    disk = psutil.disk_usage(str(request.app.state.shadow_root))
    battery = psutil.sensors_battery()
    started_at: float = request.app.state.started_monotonic

    return {
        "app": cfg["app"],
        "mode": cfg["mode"],
        "language": cfg["language"],
        "os_profile": request.app.state.os_profile,
        "ollama_installed": request.app.state.ollama_installed,
        "chain_valid": _check_chain_present(getattr(request.app.state, "db_path", None)),
        "uptime_s": int(max(0.0, time.monotonic() - started_at)),
        "telemetry": {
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


@router.post("/api/mode", dependencies=[Depends(verify_api_auth)])
def update_mode(body: ModeUpdateRequest, request: Request) -> dict[str, Any]:
    """Update SHADOW execution mode or HUD language."""
    patch: dict[str, Any] = {}
    if body.mode is not None:
        patch["mode"] = body.mode
    if body.language is not None:
        patch["language"] = body.language
    if not patch:
        raise HTTPException(status_code=400, detail="No fields provided.")
    try:
        updated = request.app.state.config_manager.update(patch)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "mode": updated["mode"], "language": updated["language"]}


def _get_fast_path(request: Request) -> FastPathMatcher:
    matcher = getattr(request.app.state, "fast_path_matcher", None)
    if matcher is None:
        matcher = FastPathMatcher()
        request.app.state.fast_path_matcher = matcher
    return matcher


def _get_brain(request: Request) -> ShadowBrain:
    brain = getattr(request.app.state, "shadow_brain", None)
    if brain is None:
        cfg_mgr = request.app.state.config_manager
        db_path = getattr(request.app.state, "db_path", None)
        budget = BudgetManager(
            db_path=db_path,
            caps=cfg_mgr.get("ai.budgets", {}),
            cache_ttl_hours=int(cfg_mgr.get("ai.cache_ttl_hours", 24)),
        )
        brain = ShadowBrain(config_manager=cfg_mgr, budget_manager=budget)
        km = getattr(request.app.state, "key_manager", None)
        if km is not None:
            for prov in ("gemini", "nvidia", "groq"):
                try:
                    k = km.get_key(prov)
                    if k:
                        brain.update_provider_key(prov, k)
                except Exception:
                    pass
        request.app.state.shadow_brain = brain
    return brain


@router.get("/api/ai/status", dependencies=[Depends(verify_api_auth)])
def ai_status(request: Request) -> dict[str, Any]:
    """Return provider budget usage, switch history, and local Ollama lifecycle snapshot."""
    brain = _get_brain(request)
    ollama_adapter = brain.adapters.get("ollama")
    ollama_snap = (
        ollama_adapter.manager.status_snapshot()
        if ollama_adapter is not None and hasattr(ollama_adapter, "manager")
        else {}
    )
    db_path = getattr(request.app.state, "db_path", None)
    latest_reviews: list[dict[str, Any]] = []
    try:
        with db_session(db_path) as conn:
            latest = conn.execute(
                "SELECT task_id, version FROM plan_reviews ORDER BY id DESC LIMIT 1"
            ).fetchone()
            if latest is not None:
                latest_reviews = [
                    dict(r)
                    for r in conn.execute(
                        """
                        SELECT id, task_id, version, check_num, status, reason, llm_cost, ts
                        FROM plan_reviews
                        WHERE task_id = ? AND version = ?
                        ORDER BY check_num ASC
                        """,
                        (latest["task_id"], latest["version"]),
                    ).fetchall()
                ]
    except Exception:
        latest_reviews = []

    passed_c = sum(1 for r in latest_reviews if r["status"] == "PASS")
    warn_c = sum(1 for r in latest_reviews if r["status"] == "WARN")

    return {
        "mode": request.app.state.config_manager.get("mode", "OFFLINE"),
        "budgets": brain.budget.get_all_usage_today(),
        "switch_history": brain.switch_history[-20:],
        "ollama": ollama_snap,
        "latest_plan_review": {
            "summary": f"Plan Review: {passed_c}/10 · {warn_c} warnings" if latest_reviews else "Plan Review: 0/10 · 0 warnings",
            "checks": latest_reviews,
        },
    }


@router.get("/api/plan_reviews/{task_id}", dependencies=[Depends(verify_api_auth)])
def get_plan_reviews(task_id: str, request: Request) -> dict[str, Any]:
    """Return persisted Section 21 10-check review rows for a given task_id."""
    db_path = getattr(request.app.state, "db_path", None)
    rows = PlanReviewer.get_reviews_for_task(task_id, db_path=db_path)
    latest_ver = max((int(r["version"]) for r in rows), default=0)
    latest_rows = [r for r in rows if int(r["version"]) == latest_ver] if latest_ver else []
    passed_c = sum(1 for r in latest_rows if r["status"] == "PASS")
    warn_c = sum(1 for r in latest_rows if r["status"] == "WARN")
    fail_c = sum(1 for r in latest_rows if r["status"] == "FAIL")
    return {
        "task_id": task_id,
        "latest_version": latest_ver,
        "summary": f"Plan Review: {passed_c}/10 · {warn_c} warnings",
        "passed_count": passed_c,
        "warn_count": warn_c,
        "fail_count": fail_c,
        "reviews": rows,
    }


def _schedule_graceful_shutdown(app_state: Any, delay_s: float = 0.35) -> None:
    """Schedule graceful self-only SHADOW shutdown after the current HTTP/WS reply flushes."""
    app_state.exit_code = 0
    uvicorn_server = getattr(app_state, "uvicorn_server", None)

    def _trigger() -> None:
        logger.info("Graceful self-shutdown triggered (exit_code=0, other PC tasks untouched).")
        if uvicorn_server is not None:
            uvicorn_server.should_exit = True

    try:
        loop = asyncio.get_running_loop()
        loop.call_later(delay_s, _trigger)
    except RuntimeError:
        _trigger()


def _handle_shadow_lifecycle(action: str, app_state: Any) -> tuple[str, str]:
    """Return (hud_action, reply) for self-only SHADOW lifecycle commands."""
    if action == "show":
        return "show", "Boss, SHADOW haazir hai!"
    if action == "hide_hud":
        return (
            "hide",
            "Boss, HUD hide kar diya hai — backend aur background tasks chal rahe hain. "
            "Wapas laane ke liye 'open shadow' ya Ctrl+Shift+H use karo.",
        )
    if action == "shutdown":
        _schedule_graceful_shutdown(app_state)
        return (
            "shutdown",
            "Boss, SHADOW khud ko cleanly band kar raha hai. Koi aur app ya PC task band nahi hoga.",
        )
    return "none", "Boss, lifecycle action samajh nahi aaya."


def _get_pc_controller(request: Request) -> PCController:
    ctrl = getattr(request.app.state, "pc_controller", None)
    if ctrl is None:
        ctrl = PCController()
        request.app.state.pc_controller = ctrl
    return ctrl


def _get_screen_vision(request: Request) -> ScreenVisionEngine:
    sv = getattr(request.app.state, "screen_vision", None)
    if sv is None:
        db_path = getattr(request.app.state, "db_path", None)
        gemini_key = ""
        km = getattr(request.app.state, "key_manager", None)
        if km is not None:
            try:
                gemini_key = km.get_key("gemini") or ""
            except Exception:
                gemini_key = ""
        ledger = getattr(request.app.state, "security_ledger", None)
        audit_cb = (
            (lambda act, tgt, pay: ledger.log_event(act, tgt, pay))
            if ledger is not None
            else None
        )
        gemini_model = str(
            request.app.state.config_manager.get(
                "ai.models.gemini.primary", "gemini-3.5-flash-lite"
            )
        )
        sv = ScreenVisionEngine(
            db_path=db_path,
            gemini_api_key=gemini_key,
            gemini_model=gemini_model,
            audit_callback=audit_cb,
        )
        request.app.state.screen_vision = sv
    return sv


def _format_fast_path_reply(
    fp_match: Any,
    res: Any,
    cfg_mgr: Any,
) -> tuple[dict[str, Any], str]:
    """Format fast-path HTTP/WS response from an executed tool result."""
    tool = fp_match.tool_name
    args = fp_match.arguments
    if tool == "get_pc_stats":
        stats = dict(res) if isinstance(res, dict) else {}
        _, reply = get_local_pc_stats_summary()
        return {"stats": stats}, reply
    if tool == "open_app":
        return {"result": res}, f"Boss, {res.get('display_name', args['app_name'])} khol diya."
    if tool == "open_url":
        return {"result": res}, f"Boss, {res.get('url', args['url'])} browser mein khol diya."
    if tool == "close_app":
        cnt = len(res.get("closed_pids", []))
        reply = (
            f"Boss, {args['app_name']} band kar diya ({cnt} process)."
            if cnt
            else f"Boss, {args['app_name']} abhi chal nahi raha tha."
        )
        return {"result": res}, reply
    if tool == "media_control":
        notice = f" ({res['notice']})" if res.get("notice") else ""
        return {"result": res}, f"Boss, {args['action']} execute ho gaya{notice}."
    if tool == "capture_screen":
        mon = int(cfg_mgr.get("automation.target_monitor", args.get("monitor_index", 1)))
        saved_note = f", saved: {res['saved_path']}" if res.get("saved_path") else ""
        return {"result": res}, (
            f"Boss, monitor {mon} ka local screenshot capture ho gaya "
            f"({res['width']}x{res['height']}{saved_note}, cloud upload nahi kiya)."
        )
    return {"result": res}, f"Boss, fast-path {fp_match.intent} matched."


def _execute_fast_path_action(
    fp_match: Any,
    ctrl: PCController,
    sv: ScreenVisionEngine,
    cfg_mgr: Any,
) -> tuple[dict[str, Any], str]:
    """Execute deterministic Level 1 local fast-path commands."""
    tool = fp_match.tool_name
    args = fp_match.arguments
    if tool == "get_pc_stats":
        res = ctrl.get_pc_stats()
    elif tool == "open_app":
        res = ctrl.open_app(args["app_name"])
    elif tool == "open_url":
        res = ctrl.open_url(args["url"])
    elif tool == "close_app":
        res = ctrl.close_app(args["app_name"])
    elif tool == "media_control":
        res = ctrl.media_control(args["action"], steps=int(args.get("steps", 1)))
    elif tool == "capture_screen":
        mon = int(cfg_mgr.get("automation.target_monitor", args.get("monitor_index", 1)))
        blur = bool(cfg_mgr.get("automation.blur_taskbar_notifications", False))
        cap = sv.capture_local(
            monitor_index=mon,
            save_to_workspace=bool(args.get("save_to_workspace", False)),
            blur_taskbar_notifications=blur,
        )
        res = {
            "width": cap["width"],
            "height": cap["height"],
            "sha256": cap["sha256"],
            "saved_path": cap.get("saved_path"),
            "uploaded": False,
        }
    else:
        return {}, f"Boss, fast-path {fp_match.intent} matched."
    return _format_fast_path_reply(fp_match, res, cfg_mgr)


@router.get("/api/vision/monitors", dependencies=[Depends(verify_api_auth)])
def list_monitors(request: Request) -> dict[str, Any]:
    """Return available desktop monitors for HUD monitor picker."""
    sv = _get_screen_vision(request)
    return {
        "monitors": sv.list_monitors(),
        "selected": int(request.app.state.config_manager.get("automation.target_monitor", 1)),
    }


@router.post("/api/vision/capture", dependencies=[Depends(verify_api_auth)])
def capture_local_screen(request: Request) -> dict[str, Any]:
    """Level 1 local capture only — pixels stay in RAM."""
    sv = _get_screen_vision(request)
    cfg_mgr = request.app.state.config_manager
    mon = int(cfg_mgr.get("automation.target_monitor", 1))
    blur = bool(cfg_mgr.get("automation.blur_taskbar_notifications", False))
    cap = sv.capture_local(
        monitor_index=mon,
        save_to_workspace=False,
        blur_taskbar_notifications=blur,
    )
    return {
        "ok": True,
        "level": 1,
        "uploaded": False,
        "monitor_index": cap["monitor_index"],
        "width": cap["width"],
        "height": cap["height"],
        "sha256": cap["sha256"],
    }


@router.post("/api/vision/cloud/prepare", dependencies=[Depends(verify_api_auth)])
def prepare_cloud_vision(
    body: CloudUploadPrepareRequest,
    request: Request,
) -> dict[str, Any]:
    """Capture and stage downscaled screenshot for Level 2 confirmation."""
    sv = _get_screen_vision(request)
    cfg_mgr = request.app.state.config_manager
    mon = int(body.monitor_index or cfg_mgr.get("automation.target_monitor", 1))
    blur = bool(cfg_mgr.get("automation.blur_taskbar_notifications", False))
    cap = sv.capture_local(monitor_index=mon, blur_taskbar_notifications=blur)
    return sv.prepare_cloud_upload(cap["image_bytes"], body.question, provider="gemini")


@router.post("/api/vision/cloud/authorize", dependencies=[Depends(verify_api_auth)])
async def authorize_cloud_vision(
    body: CloudUploadDecisionRequest,
    request: Request,
) -> dict[str, Any]:
    """Execute Gemini Vision ONLY if user explicitly sends approval."""
    sv = _get_screen_vision(request)
    try:
        sv.authorize_cloud_upload(body.request_id, approve=body.approve)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if not body.approve:
        return {
            "ok": True,
            "uploaded": False,
            "decision": "denied",
            "reply": "Boss, upload cancel kar diya.",
        }
    mode = str(request.app.state.config_manager.get("mode", "OFFLINE"))
    return await sv.analyze_screen_cloud(
        question="",
        mode=mode,
        request_id=body.request_id,
    )


def _get_memory_manager(request: Request) -> MemoryManager:
    mm = getattr(request.app.state, "memory_manager", None)
    if mm is None:
        mm = MemoryManager(db_path=getattr(request.app.state, "db_path", None))
        request.app.state.memory_manager = mm
    return mm


def _get_task_manager(request: Request) -> TaskManager:
    tm = getattr(request.app.state, "task_manager", None)
    if tm is None:
        db_path = getattr(request.app.state, "db_path", None)
        state_mgr = TaskStateManager(db_path=db_path)
        registry = ToolRegistry(
            pc_controller=_get_pc_controller(request),
            screen_vision=_get_screen_vision(request),
        )
        sec_mgr = getattr(request.app.state, "security_manager", None)
        ledger = getattr(request.app.state, "security_ledger", None)
        if sec_mgr is not None and ledger is not None:
            registry.set_security_hooks(
                permission_classifier=sec_mgr.classify,
                audit_hook=lambda act, tgt, pay: ledger.log_event(act, tgt, pay),
            )
        tm = TaskManager(
            state_manager=state_mgr,
            tool_registry=registry,
            brain=_get_brain(request),
            audit_hook=(lambda act, tgt, pay: ledger.log_event(act, tgt, pay))
            if ledger is not None
            else None,
        )
        request.app.state.task_manager = tm
    return tm


@router.get("/api/security/status", dependencies=[Depends(verify_api_auth)])
def get_security_status(request: Request) -> dict[str, Any]:
    """Return tamper-evident chain/file integrity, protected checksums, and key status."""
    ledger: SecurityLedger | None = getattr(request.app.state, "security_ledger", None)
    km: KeyManager | None = getattr(request.app.state, "key_manager", None)
    db_path = getattr(request.app.state, "db_path", None)

    if ledger is None:
        ledger = SecurityLedger(db_path=db_path)
    if km is None:
        km = KeyManager(ledger=ledger)

    try:
        verify_res = ledger.verify_chain_and_files(log_on_tamper=False)
    except Exception as exc:
        verify_res = {
            "ok": False,
            "chain_valid": False,
            "files_valid": False,
            "tamper_locked": True,
            "mismatched_files": [],
            "alert": str(exc),
            "tamper_model": "tamper-evident",
        }

    meta = ledger._read_meta()
    cloud_logs: list[dict[str, Any]] = []
    try:
        with db_session(db_path) as conn:
            cloud_logs = [
                dict(r)
                for r in conn.execute(
                    "SELECT timestamp_utc, provider, content_type, content_sha256, decision "
                    "FROM cloud_upload_logs ORDER BY id DESC LIMIT 15"
                ).fetchall()
            ]
    except Exception:
        pass

    return {
        **verify_res,
        "protected_files": meta.get("protected_files", {}),
        "configured_providers": km.get_configured_status(),
        "cloud_upload_history": cloud_logs,
    }


@router.post("/api/keys/rotate", dependencies=[Depends(verify_api_auth)])
async def rotate_api_key_endpoint(
    body: KeyRotateRequest,
    request: Request,
) -> dict[str, Any]:
    """Live-validate and rotate an API key into Windows Credential Manager (DPAPI)."""
    ledger: SecurityLedger | None = getattr(request.app.state, "security_ledger", None)
    km: KeyManager | None = getattr(request.app.state, "key_manager", None)
    if ledger is None or km is None:
        raise HTTPException(status_code=503, detail="KeyManager unavailable.")

    verify_res = ledger.verify_chain_and_files(log_on_tamper=False)
    if not verify_res["ok"] or ledger.tamper_locked:
        raise HTTPException(
            status_code=423,
            detail=verify_res.get("alert")
            or "Boss, tampering detect hui hai — Level 2/3 actions lock hain.",
        )

    def _hot_reload(prov: str, new_key: str) -> None:
        brain = _get_brain(request)
        brain.update_provider_key(prov, new_key)
        if prov == "gemini":
            _get_screen_vision(request).set_gemini_api_key(new_key)

    return await km.rotate_key(
        body.provider,
        body.new_key,
        hot_reload_fn=_hot_reload,
    )


@router.get("/api/tasks/recoverable", dependencies=[Depends(verify_api_auth)])
def list_recoverable_tasks(request: Request) -> dict[str, Any]:
    """Return interrupted tasks eligible for checkpoint recovery on HUD reload."""
    tm = _get_task_manager(request)
    return {"tasks": tm.state_mgr.get_recoverable_tasks()}


@router.get("/api/tasks/{task_id}", dependencies=[Depends(verify_api_auth)])
def get_task_status(task_id: str, request: Request) -> dict[str, Any]:
    tm = _get_task_manager(request)
    task = tm.state_mgr.get_task(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="Task not found.")
    return task


@router.post("/api/tasks/{task_id}/cancel", dependencies=[Depends(verify_api_auth)])
def cancel_task_endpoint(task_id: str, request: Request) -> dict[str, Any]:
    tm = _get_task_manager(request)
    try:
        return tm.state_mgr.cancel_task(task_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/api/tasks/conflicts/{conflict_id}/resolve", dependencies=[Depends(verify_api_auth)])
def resolve_conflict_endpoint(
    conflict_id: str,
    body: ConflictResolutionRequest,
    request: Request,
) -> dict[str, Any]:
    tm = _get_task_manager(request)
    try:
        return tm.resolve_file_conflict(conflict_id, body.choice)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _get_evolution_manager(request: Request) -> SelfEvolutionManager:
    evo = getattr(request.app.state, "evolution_manager", None)
    if evo is None:
        ledger = getattr(request.app.state, "security_ledger", None) or SecurityLedger(
            db_path=getattr(request.app.state, "db_path", None)
        )
        evo = SelfEvolutionManager(ledger=ledger)
        request.app.state.evolution_manager = evo
    return evo


def _get_recovery_manager(request: Request) -> RecoveryManager:
    rm = getattr(request.app.state, "recovery_manager", None)
    if rm is None:
        rm = RecoveryManager(db_path=getattr(request.app.state, "db_path", None))
        request.app.state.recovery_manager = rm
    return rm


@router.get("/api/evolution/status", dependencies=[Depends(verify_api_auth)])
def get_evolution_status(request: Request) -> dict[str, Any]:
    """Return pending bug proposals, staged diffs, backup retention list, and halt state."""
    evo = _get_evolution_manager(request)
    rm = _get_recovery_manager(request)
    staged_list = [
        {
            "stage_id": s.stage_id,
            "timestamp": s.timestamp,
            "reason": s.reason,
            "changed_files": s.changed_files,
            "unified_diffs": s.unified_diffs,
            "status": s.status,
        }
        for s in evo.staged.values()
    ]
    return {
        "evolution_halted": evo.evolution_halted,
        "staged_model": "staged-not-atomic",
        "backups": evo.list_backups(),
        "retention_limit": evo.retention_count,
        "proposals": rm.list_proposals(),
        "staged": staged_list,
    }


@router.post("/api/evolution/stage", dependencies=[Depends(verify_api_auth)])
def stage_evolution_endpoint(
    body: EvolutionStageRequest,
    request: Request,
) -> dict[str, Any]:
    """Stage proposed changes inside backups/<ts>/stage/, compile & run unit tests."""
    evo = _get_evolution_manager(request)
    return evo.stage_changes(body.proposed_files, reason=body.reason)


@router.post("/api/evolution/approve", dependencies=[Depends(verify_api_auth)])
def approve_evolution_endpoint(
    body: EvolutionDecisionRequest,
    request: Request,
) -> dict[str, Any]:
    """Promote an approved staged rebuild (Level 3 confirmation required) and trigger exit 42."""
    if not body.level3_approved:
        raise HTTPException(
            status_code=403,
            detail="Level 3 explicit approval (level3_approved=true) required.",
        )
    evo = _get_evolution_manager(request)
    try:
        return evo.promote_staged(
            body.stage_id,
            level3_approved=True,
            app_state=request.app.state,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=423, detail=str(exc)) from exc


@router.post("/api/evolution/reject", dependencies=[Depends(verify_api_auth)])
def reject_evolution_endpoint(
    body: EvolutionDecisionRequest,
    request: Request,
) -> dict[str, Any]:
    evo = _get_evolution_manager(request)
    try:
        return evo.reject_staged(body.stage_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/api/evolution/rollback", dependencies=[Depends(verify_api_auth)])
def rollback_evolution_endpoint(
    body: EvolutionRollbackRequest,
    request: Request,
) -> dict[str, Any]:
    evo = _get_evolution_manager(request)
    return evo.rollback(body.timestamp, reason=body.reason, app_state=request.app.state)


@router.post("/api/memory/clear", dependencies=[Depends(verify_api_auth)])
def clear_memory_endpoint(request: Request) -> dict[str, Any]:
    """Purge all user memory tables while preserving tamper-evident ledger blocks."""
    purged = _get_memory_manager(request).purge_all_memory()
    return {
        "ok": True,
        "purged": purged,
        "reply": "Boss, aapki memory tables clear kar di gayi hain (audit ledger intact hai).",
    }


def _get_supabase_sync(request: Request) -> SupabaseMemorySync:
    syncer = getattr(request.app.state, "supabase_sync", None)
    if syncer is None:
        url = str(
            request.app.state.config_manager.get("memory.supabase_url", DEFAULT_SUPABASE_URL)
        )
        syncer = SupabaseMemorySync(
            supabase_url=url,
            db_path=getattr(request.app.state, "db_path", None),
        )
        request.app.state.supabase_sync = syncer
    return syncer


@router.get("/api/memory/sync/status", dependencies=[Depends(verify_api_auth)])
def memory_sync_status(request: Request) -> dict[str, Any]:
    """Return Supabase cloud memory-archive configuration status (non-secret)."""
    syncer = _get_supabase_sync(request)
    snap = syncer.collect_non_secret_snapshot()
    return {
        "ok": True,
        "supabase_url": syncer.supabase_url,
        "configured": syncer.is_configured(),
        "local_counts": {k: len(v) for k, v in snap.items()},
    }


@router.post("/api/memory/sync", dependencies=[Depends(verify_api_auth)])
async def sync_memory_to_supabase(request: Request, prune_local: bool = False) -> dict[str, Any]:
    """Sync local non-secret memory & chat tables to Supabase Postgres."""
    syncer = _get_supabase_sync(request)
    mode = str(request.app.state.config_manager.get("mode", "OFFLINE")).upper()
    return await syncer.sync_to_cloud(mode=mode, prune_local_after_sync=prune_local)


def _format_budget_summary(brain: ShadowBrain) -> tuple[dict[str, Any], str]:
    """Format daily token budget usage & remaining caps across cloud providers."""
    usage = brain.budget.get_all_usage_today()
    parts = [
        f"{prov.upper()}: {info['remaining']:,} remaining (used {info['used']:,} / cap {info['cap']:,})"
        for prov, info in usage.items()
    ]
    reply = (
        "Boss, aaj ke SHADOW daily token budgets yeh hain: "
        + " | ".join(parts)
        + ". (Note: external cloud billing dollar/credit balance providers expose nahi karte.)"
    )
    return {"budgets": usage}, reply


_ACTION_INTENT_HINT_RE = re.compile(
    r"\b(?:open|launch|start|run|close|quit|exit|stop|kholo|khol|band|chalao|"
    r"file|folder|directory|desktop|downloads|documents|workspace|pdf|word|docx|"
    r"excel|xlsx|ppt|pptx|screen|screenshot|dekh|capture|install|skill|cleanup|"
    r"storage|backup|delete|remove|move|rename|copy|organize|plan|build|rebuild|"
    r"search|google|youtube|gmail|whatsapp|tradingview|http|https|volume|mute|"
    r"lock|budget|token|memory|clear|purge|rotate|key)\b",
    re.IGNORECASE,
)


def _build_runtime_hint(brain: ShadowBrain, tm: TaskManager) -> str:
    allowed_apps = ", ".join(sorted(tm.tools.pc._apps.keys()))
    usage_snap = brain.budget.get_all_usage_today()
    budget_text = ", ".join(
        f"{p}: used {d['used']}/{d['cap']} (remaining {d['remaining']})"
        for p, d in usage_snap.items()
    )
    return (
        f"Runtime tool capabilities: allowlisted apps for open_app/close_app are [{allowed_apps}]. "
        "Approved file roots are Desktop, Downloads, Documents, and workspace/. "
        f"Today's SHADOW local token budgets: [{budget_text}] (external billing credit balance is not exposed by providers). "
        "For code self-updates, explain that SHADOW uses command-only staged self-evolution via "
        "'Shadow, khud ko rebuild karo' (never silent self-edits, requires Level 3 diff approval). "
        "VOICE CAPABILITY: SHADOW has built-in TTS voice output (edge-tts Hindi/Hinglish + offline Windows SAPI5) "
        "and STT voice input (Web Speech + Vosk). Never say you are text-only or cannot speak — HUD speaks replies "
        "automatically whenever voice is enabled (user can toggle via 'sirf text karo' or 'bol kar batao'). "
        "VOICE REPLY RULES: Replies are read aloud via TTS. Never include raw URLs (say 'YouTube' instead of "
        "'https://www.youtube.com'), backslashes, full file paths, raw JSON, or markdown symbols (*, `, #). "
        "Write short spoken sentences (under 15 words each) so first-sentence voice playback starts quickly. "
        "LIVE CONVERSATION STYLE: For normal back-and-forth talk or casual questions, talk warmly and naturally "
        "like a live human co-pilot in 1-3 crisp spoken sentences (address Boss naturally, avoid markdown bullets or "
        "robotic templates unless reporting a multi-step build/automation task). "
        "To open any website or web search, call open_url(url='https://...'). "
        "When Boss asks what is visible on the screen, asks to read/check the screen, or says "
        "'screen dekh kar batao' / 'dekh kar batao', IMMEDIATELY call analyze_screen_cloud(question=...) "
        "(do not just ask permission in text or call capture_screen — analyze_screen_cloud automatically "
        "triggers the Level 2 HUD confirmation modal)."
    )


async def stream_conversational_brain(
    brain: ShadowBrain,
    tm: TaskManager,
    user_message: str,
    history: list[dict[str, Any]],
    mode: str,
    on_sentence: Callable[[str], Awaitable[None]] | None = None,
    target_monitor: int = 1,
    blur_taskbar_notifications: bool = False,
) -> tuple[BrainResult, list[dict[str, Any]], dict[str, Any] | None]:
    """Stream tokens for conversational turns and emit sentences immediately for <600ms TTS start."""
    if not _ACTION_INTENT_HINT_RE.search(user_message):
        runtime_hint = _build_runtime_hint(brain, tm)
        conv_history = [{"role": "system", "content": runtime_hint}, *history]
        language = str(brain.config_manager.get("language", "hinglish"))
        sys_prompt = build_system_prompt(language=language, mode=mode.upper())
        messages = brain._serialize_context(conv_history, user_message, sys_prompt)

        for provider_name in brain._candidate_chain(mode.upper()):
            adapter = brain.adapters.get(provider_name)
            if adapter is None:
                continue
            if provider_name in CLOUD_PROVIDERS:
                try:
                    if not await adapter.health_check():
                        continue
                    brain.budget.check_budget(provider_name)
                except BudgetExceededError:
                    continue

            buf = SentenceStreamBuffer()
            collected: list[str] = []
            try:
                async for chunk in adapter.chat_stream(messages=messages, tools=None, temperature=0.4):
                    if not chunk:
                        continue
                    collected.append(chunk)
                    for completed in buf.feed(chunk):
                        if on_sentence is not None:
                            await on_sentence(completed)
                rem = buf.flush()
                if rem and on_sentence is not None:
                    await on_sentence(rem)
                full_text = "".join(collected).strip()
                if full_text:
                    if provider_name in CLOUD_PROVIDERS:
                        est_tokens = max(1, (len(user_message) + len(full_text)) // 4)
                        brain.budget.record_usage(
                            provider=provider_name,
                            prompt_tokens=max(1, len(user_message) // 4),
                            completion_tokens=max(1, len(full_text) // 4),
                            total_tokens=est_tokens,
                        )
                    return (
                        BrainResult(
                            ok=True,
                            provider=provider_name,
                            model="stream",
                            mode=mode.upper(),
                            text=full_text,
                            cached=False,
                            context_snapshot=messages,
                        ),
                        [],
                        None,
                    )
            except (ProviderError, Exception) as exc:
                logger.warning("Conversational stream failed on %s (%s); falling back.", provider_name, exc)
                if collected:
                    # Partial output already streamed; break to avoid duplicate replay via full tool loop
                    partial = "".join(collected).strip()
                    if partial:
                        return (
                            BrainResult(
                                ok=True,
                                provider=provider_name,
                                model="stream-partial",
                                mode=mode.upper(),
                                text=partial,
                                cached=False,
                            ),
                            [],
                            None,
                        )

    res, tools_used, pending_cloud = await _run_brain_with_tools(
        brain=brain,
        tm=tm,
        user_message=user_message,
        history=history,
        mode=mode,
        target_monitor=target_monitor,
        blur_taskbar_notifications=blur_taskbar_notifications,
    )
    if on_sentence is not None and res.text:
        sents = split_sentences(res.text) or [res.text.strip()]
        for s in sents:
            await on_sentence(s)
    return res, tools_used, pending_cloud


async def _run_brain_with_tools(
    brain: ShadowBrain,
    tm: TaskManager,
    user_message: str,
    history: list[dict[str, Any]],
    mode: str,
    max_rounds: int = 3,
    target_monitor: int = 1,
    blur_taskbar_notifications: bool = False,
) -> tuple[BrainResult, list[dict[str, Any]], dict[str, Any] | None]:
    """Run ShadowBrain with 6-gate validated sequential tool execution."""
    runtime_hint = _build_runtime_hint(brain, tm)
    loop_history: list[dict[str, Any]] = [{"role": "system", "content": runtime_hint}, *history]
    current_prompt = user_message
    tools_used: list[dict[str, Any]] = []
    all_notices: list[str] = []
    last_result: BrainResult | None = None
    pending_cloud_upload: dict[str, Any] | None = None

    for _round in range(max_rounds):
        result = await brain.generate(
            user_message=current_prompt,
            history=loop_history,
            enable_tools=True,
        )
        all_notices.extend(result.switch_notices)
        last_result = result

        if not result.ok or (not result.validated_tool_calls and not result.tool_errors):
            if all_notices:
                result.switch_notices = list(dict.fromkeys(all_notices))
            return result, tools_used, pending_cloud_upload

        round_envelopes: list[dict[str, Any]] = list(result.tool_errors)
        early_cloud_result = False

        async def _run_single_tc(tc: Any) -> dict[str, Any]:
            nonlocal pending_cloud_upload, early_cloud_result
            if tc.tool_name == "analyze_screen_cloud":
                if mode.upper() == "OFFLINE":
                    env = {
                        "tool": "analyze_screen_cloud",
                        "ok": False,
                        "result": None,
                        "error": "Boss, screen vision ke liye internet chahiye.",
                    }
                else:
                    mon = int(tc.arguments.get("monitor_index") or target_monitor or 1)
                    question = str(tc.arguments.get("question") or user_message)
                    cap = tm.tools.vision.capture_local(
                        monitor_index=mon,
                        save_to_workspace=False,
                        blur_taskbar_notifications=blur_taskbar_notifications,
                    )
                    pending_cloud_upload = tm.tools.vision.prepare_cloud_upload(
                        cap["image_bytes"],
                        question=question,
                        provider="gemini",
                    )
                    pending_cloud_upload["question"] = question
                    early_cloud_result = True
                    result.text = pending_cloud_upload["prompt"]
                    env = {"tool": "analyze_screen_cloud", "ok": True, "result": pending_cloud_upload}
            else:
                env = await tm.tools.execute_validated_pipeline(
                    tool_name=tc.tool_name,
                    raw_arguments=tc.arguments,
                    mode=mode,
                    confirmed=False,
                )
            tools_used.append({"tool": tc.tool_name, "ok": bool(env.get("ok"))})
            round_envelopes.append(env)
            return env

        if hasattr(brain, "execute_human_loop") and result.validated_tool_calls:
            plan_steps = [
                {
                    "step_id": f"r{_round + 1}_s{idx + 1}",
                    "title": f"{tc.tool_name}",
                    "tc": tc,
                }
                for idx, tc in enumerate(result.validated_tool_calls)
            ]

            async def _step_exec(step: dict[str, Any]) -> dict[str, Any]:
                return await _run_single_tc(step["tc"])

            def _step_verify(_step: dict[str, Any], out: Any) -> bool:
                return isinstance(out, dict) and out.get("ok") is True

            loop_res = await brain.execute_human_loop(
                plan_steps=plan_steps,
                step_executor=_step_exec,
                verify_fn=_step_verify,
                max_silent_retries=0,
            )
            if early_cloud_result and pending_cloud_upload is not None:
                if all_notices:
                    result.switch_notices = list(dict.fromkeys(all_notices))
                return result, tools_used, pending_cloud_upload
            if not loop_res.ok and round_envelopes:
                last_err = next(
                    (e.get("error") for e in reversed(round_envelopes) if not e.get("ok")),
                    None,
                )
                if last_err:
                    result.text = result.text or f"Boss, step fail hua: {last_err}"
        else:
            for tc in result.validated_tool_calls:
                env = await _run_single_tc(tc)
                if early_cloud_result and pending_cloud_upload is not None:
                    if all_notices:
                        result.switch_notices = list(dict.fromkeys(all_notices))
                    return result, tools_used, pending_cloud_upload
                if not env.get("ok"):
                    break

        loop_history.append({"role": "user", "content": current_prompt})
        called_names = ", ".join(tc.tool_name for tc in result.validated_tool_calls) or "tool"
        loop_history.append(
            {
                "role": "assistant",
                "content": result.text or f"[Called tool(s): {called_names}]",
            }
        )
        serialized_results = json.dumps(round_envelopes, ensure_ascii=False)
        if any(
            tc.tool_name in {"file_op", "office_report", "analyze_screen_cloud"}
            for tc in result.validated_tool_calls
        ):
            serialized_results = wrap_untrusted_content("tool_output", serialized_results)
        current_prompt = (
            "Tool execution results:\n"
            f"{serialized_results}\n"
            "Reply concisely to Boss based strictly on these results (mirror the user's language)."
        )

    assert last_result is not None
    if not last_result.text and tools_used:
        ok_tools = [t["tool"] for t in tools_used if t["ok"]]
        fail_tools = [t["tool"] for t in tools_used if not t["ok"]]
        if ok_tools and not fail_tools:
            last_result.text = f"Boss, {', '.join(ok_tools)} execute ho gaya."
        elif fail_tools:
            last_result.text = f"Boss, {', '.join(fail_tools)} execute nahi ho paya."
    if all_notices:
        last_result.switch_notices = list(dict.fromkeys(all_notices))
    return last_result, tools_used, pending_cloud_upload


def get_memory_manager_from_state(app_state: Any) -> MemoryManager:
    """Lazily initialize and attach MemoryManager on FastAPI app.state."""
    mm = getattr(app_state, "memory_manager", None)
    if mm is None:
        mm = MemoryManager(db_path=getattr(app_state, "db_path", None))
        app_state.memory_manager = mm
    return mm


def record_chat_exchange(app_state: Any, user_text: str, assistant_text: str) -> None:
    """Persist a user/assistant exchange to MemoryManager safely."""
    mm = get_memory_manager_from_state(app_state)
    try:
        mm.add_turn("default", "user", user_text)
        if assistant_text:
            mm.add_turn("default", "assistant", assistant_text)
        mm.maybe_summarize("default")
    except ValueError:
        pass


@router.get("/api/chat/history", dependencies=[Depends(verify_api_auth)])
def get_chat_history(request: Request, limit: int = 16) -> dict[str, Any]:
    """Return recent persisted conversation turns for HUD hydration."""
    mm = get_memory_manager_from_state(request.app.state)
    bounded = max(1, min(int(limit), 40))
    turns = mm.get_turns("default", limit=bounded)
    return {"ok": True, "turns": turns}


@router.post("/api/chat", dependencies=[Depends(verify_api_auth)])
async def chat_endpoint(body: ChatPreviewRequest, request: Request) -> dict[str, Any]:
    """Route command through <200ms local fast-path first, then ShadowBrain + 6-gate tools."""
    text = body.message.strip()
    if not text:
        raise HTTPException(status_code=400, detail="Empty message.")

    lower_text = text.lower()
    if any(phrase in lower_text for phrase in MEMORY_CLEAR_PHRASES):
        purged = _get_memory_manager(request).purge_all_memory()
        return {
            "ok": True,
            "fast_path": True,
            "provider": "memory-manager",
            "mode": request.app.state.config_manager.get("mode", "OFFLINE"),
            "purged": purged,
            "reply": "Boss, meri memory clear kar di hai (audit ledger safe hai).",
        }

    if "shadow, group mode band karo" in lower_text:
        tm = _get_task_manager(request)
        tm.swarm_disabled_by_user = True
        return {
            "ok": True,
            "fast_path": True,
            "provider": "task-manager",
            "mode": request.app.state.config_manager.get("mode", "OFFLINE"),
            "reply": "Boss, group mode band kar diya — ab Chain Mode mein kaam karunga.",
        }

    if "shadow, khud ko rebuild karo" in lower_text:
        return {
            "ok": True,
            "fast_path": True,
            "provider": "evolution-manager",
            "mode": request.app.state.config_manager.get("mode", "OFFLINE"),
            "open_evolution_panel": True,
            "reply": (
                "Boss, Evolution & System tab khol raha hoon. "
                "Staged rebuild (not atomic) ke liye diff preview aur Level 3 approval zaroori hai."
            ),
        }

    rot_match = KEY_ROTATE_CMD_RE.search(text)
    if rot_match:
        prov = rot_match.group(1).lower()
        return {
            "ok": True,
            "fast_path": True,
            "provider": "key-manager",
            "open_key_rotation_modal": True,
            "target_provider": prov,
            "screen_record_warning": "Boss, is window ka screen recording band kar do.",
            "reply": (
                f"Boss, Security & Keys panel mein {prov} ki nayi key daalo. "
                "Is window ka screen recording band kar do."
            ),
        }

    storage_cmd = handle_storage_chat_command(text, request.app.state)
    if storage_cmd is not None:
        return storage_cmd

    fp_match = _get_fast_path(request).match(text)
    if fp_match is not None:
        if fp_match.tool_name == "shadow_lifecycle":
            hud_action, reply = _handle_shadow_lifecycle(
                str(fp_match.arguments.get("action", "")), request.app.state
            )
            return {
                "ok": True,
                "fast_path": True,
                "matched_ms": fp_match.matched_ms,
                "intent": fp_match.intent,
                "hud_action": hud_action,
                "provider": "fast-path-local",
                "mode": request.app.state.config_manager.get("mode", "OFFLINE"),
                "reply": reply,
            }
        if fp_match.tool_name == "voice_control":
            enabled, reply = handle_voice_control_fast_path(
                fp_match.arguments, request.app.state
            )
            return {
                "ok": True,
                "fast_path": True,
                "matched_ms": fp_match.matched_ms,
                "intent": fp_match.intent,
                "voice_enabled": enabled,
                "provider": "fast-path-local",
                "mode": request.app.state.config_manager.get("mode", "OFFLINE"),
                "reply": reply,
            }
        if fp_match.tool_name == "token_budget":
            extra, reply = _format_budget_summary(_get_brain(request))
            return {
                "ok": True,
                "fast_path": True,
                "matched_ms": fp_match.matched_ms,
                "intent": fp_match.intent,
                "provider": "fast-path-local",
                "mode": request.app.state.config_manager.get("mode", "OFFLINE"),
                "reply": reply,
                **extra,
            }
        try:
            tm = _get_task_manager(request)
            fp_args = dict(fp_match.arguments)
            if fp_match.tool_name == "capture_screen":
                fp_args["monitor_index"] = int(
                    request.app.state.config_manager.get(
                        "automation.target_monitor", fp_args.get("monitor_index", 1)
                    )
                )
            if tm.tools.is_registered(fp_match.tool_name):
                env = await tm.tools.execute_fast_path(fp_match.tool_name, fp_args)
                if not env.get("ok"):
                    raise RuntimeError(str(env.get("error")))
                extra, reply = _format_fast_path_reply(
                    fp_match, env.get("result"), request.app.state.config_manager
                )
            else:
                extra, reply = _execute_fast_path_action(
                    fp_match,
                    _get_pc_controller(request),
                    _get_screen_vision(request),
                    request.app.state.config_manager,
                )
            return {
                "ok": True,
                "fast_path": True,
                "matched_ms": fp_match.matched_ms,
                "intent": fp_match.intent,
                "tool": fp_match.tool_name,
                "provider": "fast-path-local",
                "mode": request.app.state.config_manager.get("mode", "OFFLINE"),
                "reply": reply,
                **extra,
            }
        except Exception as exc:
            return {
                "ok": False,
                "fast_path": True,
                "matched_ms": fp_match.matched_ms,
                "intent": fp_match.intent,
                "provider": "fast-path-local",
                "mode": request.app.state.config_manager.get("mode", "OFFLINE"),
                "reply": f"Boss, {fp_match.intent} failed: {exc}",
            }

    mm = get_memory_manager_from_state(request.app.state)
    history = mm.get_turns("default", limit=10)
    brain = _get_brain(request)
    tm = _get_task_manager(request)
    active_mode = str(request.app.state.config_manager.get("mode", "OFFLINE")).upper()
    target_mon = int(request.app.state.config_manager.get("automation.target_monitor", 1))
    blur_notif = bool(
        request.app.state.config_manager.get("automation.blur_taskbar_notifications", False)
    )
    result, tools_used, pending_cloud = await _run_brain_with_tools(
        brain=brain,
        tm=tm,
        user_message=text,
        history=history,
        mode=active_mode,
        target_monitor=target_mon,
        blur_taskbar_notifications=blur_notif,
    )
    record_chat_exchange(request.app.state, text, result.text or "")
    return {
        "ok": result.ok,
        "fast_path": False,
        "provider": result.provider,
        "model": result.model,
        "mode": result.mode,
        "cached": result.cached,
        "tools_used": tools_used,
        "pending_cloud_upload": pending_cloud,
        "switch_notices": result.switch_notices,
        "reply": result.text,
    }


@router.get("/api/voice/status", dependencies=[Depends(verify_api_auth)])
def get_voice_status(request: Request) -> dict[str, Any]:
    """Return VoiceEngine capability, Vosk models, SAPI5 voices, and breaker state."""
    ve = get_voice_engine_from_state(request.app.state)
    return {"ok": True, **ve.get_status()}


@router.post("/api/voice/settings", dependencies=[Depends(verify_api_auth)])
def update_voice_settings(body: VoiceSettingsRequest, request: Request) -> dict[str, Any]:
    """Persist voice settings to config.json with bounded rate/pitch/volume."""
    patch: dict[str, Any] = {}
    if body.enabled is not None:
        patch["enabled"] = bool(body.enabled)
    if body.online_tts_enabled is not None:
        patch["online_tts_enabled"] = bool(body.online_tts_enabled)
    if body.wake_word_enabled is not None:
        patch["wake_word_enabled"] = bool(body.wake_word_enabled)
    if body.continuous_mode is not None:
        patch["continuous_mode"] = bool(body.continuous_mode)
    if body.rate is not None:
        patch["rate"] = round(max(0.5, min(2.0, float(body.rate))), 2)
    if body.pitch is not None:
        patch["pitch"] = round(max(0.5, min(2.0, float(body.pitch))), 2)
    if body.volume is not None:
        patch["volume"] = round(max(0.0, min(1.0, float(body.volume))), 2)
    if not patch:
        raise HTTPException(status_code=400, detail="No voice settings provided.")

    request.app.state.config_manager.update({"voice": patch})
    ve = get_voice_engine_from_state(request.app.state)
    if body.online_tts_enabled is True:
        ve.reset_circuit_breaker()
    return {"ok": True, **ve.get_status()}


@router.post("/api/voice/tts", dependencies=[Depends(verify_api_auth)])
async def voice_tts_endpoint(body: VoiceTTSRequest, request: Request) -> dict[str, Any]:
    """Synthesize reply text into sentence-ordered audio chunks (edge-tts -> SAPI5)."""
    text = body.text.strip()
    if not text:
        raise HTTPException(status_code=400, detail="Empty TTS text.")
    ve = get_voice_engine_from_state(request.app.state)
    if body.sentence_stream:
        chunks = await ve.synthesize_reply_sentences(text)
    else:
        chunks = [await ve.synthesize_sentence(text)]

    notices = [c.notice for c in chunks if c.notice]
    first_ok = next((c for c in chunks if c.ok), None)
    return {
        "ok": first_ok is not None,
        "engine": first_ok.engine if first_ok else "none",
        "notice": notices[0] if notices else None,
        "chunks": [c.to_dict() for c in chunks],
    }


@router.post("/api/voice/barge-in", dependencies=[Depends(verify_api_auth)])
def voice_barge_in_endpoint(request: Request) -> dict[str, Any]:
    """Abort active TTS synthesis/playback immediately for barge-in."""
    ve = get_voice_engine_from_state(request.app.state)
    gen = ve.cancel_tts()
    return {"ok": True, "aborted": True, "generation": gen}


@router.post("/api/voice/stt", dependencies=[Depends(verify_api_auth)])
async def voice_stt_endpoint(body: VoiceSTTRequest, request: Request) -> dict[str, Any]:
    """Run offline Vosk + sounddevice microphone capture when Web Speech is unavailable."""
    ve = get_voice_engine_from_state(request.app.state)
    result = await asyncio.to_thread(
        ve.listen_offline_once,
        body.duration_seconds,
        body.language,
    )
    if result.get("ok") and ve.get_settings().wake_word_enabled:
        result["wake_word_detected"] = ve.contains_wake_word(str(result.get("transcript", "")))
    return result


@router.post("/api/shutdown", dependencies=[Depends(verify_api_auth)])
def shutdown_server(request: Request) -> dict[str, Any]:
    """Trigger graceful server shutdown with exit code 0."""
    logger.info("Graceful shutdown requested via /api/shutdown.")
    request.app.state.exit_code = 0
    uvicorn_server = getattr(request.app.state, "uvicorn_server", None)
    if uvicorn_server is not None:
        uvicorn_server.should_exit = True
    return {"ok": True, "message": "SHADOW shutting down cleanly."}


class SkillInstallRequest(BaseModel):
    path: str
    confirmed: bool = False
    level3_approved: bool = False


class SkillRunRequest(BaseModel):
    inputs: dict[str, Any] = {}
    confirmed: bool = False
    task_id: str | None = None
    task_type: str = "general"
    timeout_seconds: int = 60


class SkillToggleRequest(BaseModel):
    enabled: bool = False
    soft: bool = False


class SkillUninstallRequest(BaseModel):
    confirmed: bool = False
    level3_approved: bool = False


def _get_skill_manager(request: Request) -> SkillManager:
    sm = getattr(request.app.state, "skill_manager", None)
    if sm is None:
        db_path = getattr(request.app.state, "db_path", None)
        ledger = getattr(request.app.state, "security_ledger", None)
        tm = getattr(request.app.state, "task_manager", None)

        def _sync() -> None:
            if tm is not None and hasattr(tm, "tools") and hasattr(tm.tools, "sync_skills_from_manager"):
                tm.tools.sync_skills_from_manager(sm)

        sm = SkillManager(db_path=db_path, ledger=ledger, on_registry_change=_sync)
        request.app.state.skill_manager = sm
        if tm is not None and hasattr(tm, "tools") and hasattr(tm.tools, "sync_skills_from_manager"):
            tm.tools.sync_skills_from_manager(sm)
    return sm


@router.get("/api/skills", dependencies=[Depends(verify_api_auth)])
def list_skills_endpoint(request: Request) -> dict[str, Any]:
    """List installed skills with enable/level/usage metadata."""
    sm = _get_skill_manager(request)
    return {"ok": True, "skills": sm.list_skills()}


@router.post("/api/skills/install", dependencies=[Depends(verify_api_auth)])
def install_skill_endpoint(body: SkillInstallRequest, request: Request) -> dict[str, Any]:
    """Install a skill after explicit Level 3 confirmation, schema, license, package, and smoke checks."""
    sm = _get_skill_manager(request)
    try:
        return sm.install_skill(
            body.path,
            confirmed=body.confirmed,
            level3_approved=body.level3_approved,
        )
    except SkillPermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except SkillValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/api/skills/{name}/run", dependencies=[Depends(verify_api_auth)])
async def run_skill_endpoint(name: str, body: SkillRunRequest, request: Request) -> dict[str, Any]:
    """Execute an installed skill in isolated subprocess (Level 2/3 confirmation enforced)."""
    sm = _get_skill_manager(request)
    try:
        return await sm.execute_skill(
            name,
            body.inputs,
            task_id=body.task_id,
            task_type=body.task_type,
            confirmed=body.confirmed,
            timeout_seconds=body.timeout_seconds,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except SkillPermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except SkillValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/api/skills/{name}/disable", dependencies=[Depends(verify_api_auth)])
def disable_skill_endpoint(name: str, body: SkillToggleRequest, request: Request) -> dict[str, Any]:
    """Enable, hard-disable, or soft-disable an installed skill."""
    sm = _get_skill_manager(request)
    try:
        if body.soft:
            return sm.soft_disable_skill(name)
        if body.enabled:
            return sm.enable_skill(name)
        return sm.disable_skill(name)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/api/skills/{name}/uninstall", dependencies=[Depends(verify_api_auth)])
def uninstall_skill_endpoint(name: str, body: SkillUninstallRequest, request: Request) -> dict[str, Any]:
    """Uninstall a skill after explicit Level 3 confirmation."""
    sm = _get_skill_manager(request)
    try:
        return sm.uninstall_skill(
            name,
            confirmed=body.confirmed,
            level3_approved=body.level3_approved,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except SkillPermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


@router.get("/api/storage", dependencies=[Depends(verify_api_auth)])
def get_storage_endpoint(request: Request) -> dict[str, Any]:
    """Measure live storage by category, check caps, and return recent cleanup history."""
    sm = get_storage_manager_from_state(request.app.state)
    usage = sm.measure_usage(record_metric=True)
    caps = sm.enforce_caps(usage)
    recent_cleanups: list[dict[str, Any]] = []
    try:
        with db_session(sm.db_path) as conn:
            recent_cleanups = [
                dict(r)
                for r in conn.execute(
                    "SELECT ran_at, job_name, freed_bytes, items_removed "
                    "FROM cleanup_log ORDER BY id DESC LIMIT 10"
                ).fetchall()
            ]
    except Exception:
        pass
    return {"ok": True, "usage": usage, "caps": caps, "recent_cleanups": recent_cleanups}


@router.post("/api/cleanup", dependencies=[Depends(verify_api_auth)])
def run_cleanup_endpoint(body: CleanupRequest, request: Request) -> dict[str, Any]:
    """Run safe automatic or targeted cleanup without removing ledger/active tasks/protected files."""
    sm = get_storage_manager_from_state(request.app.state)
    target = str(body.target or "all").strip().lower()
    if target == "all":
        res = sm.retention_jobs()
    elif target == "conversations":
        res = sm.prune_old_conversations()
    elif target == "backups":
        res = sm.prune_backups()
    elif target == "screenshots":
        res = sm.clear_screenshots()
    elif target == "tmp":
        res = sm.prune_workspace_tmp()
    elif target == "cache":
        res = sm.prune_response_cache()
    else:
        raise HTTPException(status_code=400, detail=f"Unsupported cleanup target: {body.target!r}")
    usage = sm.measure_usage(record_metric=True)
    return {"ok": True, "result": res, "usage": usage}


@router.post("/api/cleanup/wipe", dependencies=[Depends(verify_api_auth)])
def run_level3_wipe_endpoint(body: CleanupWipeRequest, request: Request) -> dict[str, Any]:
    """Level 3 full wipe requiring exact typed 'CONFIRM WIPE' and unlocked ledger."""
    ledger: SecurityLedger | None = getattr(request.app.state, "security_ledger", None)
    if ledger is not None:
        v = ledger.verify_chain_and_files(log_on_tamper=False)
        if not v.get("ok") or ledger.tamper_locked:
            raise HTTPException(
                status_code=423,
                detail=v.get("alert") or "Boss, tampering detect hui hai — Level 3 wipe locked hai.",
            )
    if not body.level3_approved:
        raise HTTPException(status_code=403, detail="Level 3 approval required for full wipe.")
    sm = get_storage_manager_from_state(request.app.state)
    try:
        res = sm.wipe_non_protected(body.confirmation)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    return {"ok": True, "result": res, "usage": sm.measure_usage(record_metric=True)}
