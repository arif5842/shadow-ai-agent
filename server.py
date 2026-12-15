"""SHADOW FastAPI + Uvicorn local desktop server."""

from __future__ import annotations

import asyncio
import ctypes
import hashlib
import os
import platform
import secrets
import socket
import sys
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, AsyncIterator

import uvicorn
from dotenv import dotenv_values
from fastapi import FastAPI, HTTPException, Request, status
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles

from backend.ai.ollama_manager import find_ollama_binary
from backend.api.routes import (
    LOCAL_CLIENTS,
    SESSION_COOKIE_NAME,
    router as api_router,
    sign_session_token,
)
from backend.api.websocket import ws_router
from backend.memory.database import DEFAULT_DB_PATH, init_db
from backend.memory.storage_manager import StorageManager
from backend.recovery.logger import get_logger
from backend.recovery.recovery_manager import RecoveryManager
from backend.recovery.self_evolution_manager import SelfEvolutionManager
from backend.security.key_manager import KeyManager
from backend.security.security_ledger import SecurityLedger
from backend.security.security_manager import SecurityManager
from config.config_manager import ConfigManager, SHADOW_ROOT

FRONTEND_DIR = SHADOW_ROOT / "frontend"
PID_FILE_PATH = SHADOW_ROOT / "database" / "shadow.pid"
ENV_FILE_PATH = SHADOW_ROOT / ".env"

WIN10_LEGACY_BANNER = (
    "Boss, Windows 10 22H2 legacy mode mein chal raha hai. "
    "Security updates limited hain — Windows 11 upgrade ya valid ESU/LTSC servicing recommended."
)

logger = get_logger("shadow.server")


def detect_os_profile() -> dict[str, Any]:
    """Detect Windows edition and build number via platform and registry."""
    system_name = platform.system()
    release = platform.release()
    version = platform.version()
    build_number = 0
    display_version = ""
    product_name = f"{system_name} {release}"

    if system_name == "Windows":
        try:
            import winreg

            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE,
                r"SOFTWARE\Microsoft\Windows NT\CurrentVersion",
            ) as key:
                raw_build, _ = winreg.QueryValueEx(key, "CurrentBuildNumber")
                build_number = int(str(raw_build).strip())
                try:
                    display_version, _ = winreg.QueryValueEx(key, "DisplayVersion")
                except OSError:
                    display_version = ""
                try:
                    reg_product, _ = winreg.QueryValueEx(key, "ProductName")
                    product_name = str(reg_product)
                except OSError:
                    pass
        except Exception as exc:
            logger.warning("Registry OS detection fallback: %s", exc)
            parts = version.split(".")
            if len(parts) >= 3 and parts[2].isdigit():
                build_number = int(parts[2])

    is_win11 = build_number >= 22000
    is_legacy_win10 = system_name == "Windows" and 0 < build_number < 22000
    if is_win11 and "Windows 10" in product_name:
        product_name = product_name.replace("Windows 10", "Windows 11", 1)

    return {
        "system": system_name,
        "product_name": product_name,
        "display_version": display_version,
        "build_number": build_number,
        "platform_version": version,
        "is_primary_win11": is_win11,
        "is_legacy_win10": is_legacy_win10,
        "banner": WIN10_LEGACY_BANNER if is_legacy_win10 else None,
    }


def _load_auth_secret() -> str:
    """Load SHADOW_AUTH_SECRET from environment or .env, never exposing it to clients."""
    env_secret = os.environ.get("SHADOW_AUTH_SECRET", "").strip()
    if env_secret:
        return env_secret
    if ENV_FILE_PATH.exists():
        vals = dotenv_values(ENV_FILE_PATH)
        file_secret = (vals.get("SHADOW_AUTH_SECRET") or "").strip()
        if file_secret:
            return file_secret
    logger.warning("SHADOW_AUTH_SECRET not set in .env; generating ephemeral session secret.")
    return secrets.token_urlsafe(32)


def _get_win32_cmdline() -> str:
    """Return exact Win32 process command line for identity-verified shutdown."""
    if sys.platform == "win32":
        try:
            GetCommandLineW = ctypes.windll.kernel32.GetCommandLineW
            GetCommandLineW.restype = ctypes.c_wchar_p
            cmd = GetCommandLineW()
            if cmd:
                return cmd
        except Exception:
            pass
    return " ".join([sys.executable, *sys.argv])


def _get_real_process_exe() -> str:
    """Return actual OS image path matching Win32_Process.ExecutablePath (even inside a venv)."""
    try:
        import psutil

        return str(Path(psutil.Process(os.getpid()).exe()).resolve())
    except Exception:
        base_exe = getattr(sys, "_base_executable", None) or sys.executable
        return str(Path(base_exe).resolve())


def write_pid_file(auth_secret: str, pid_path: Path = PID_FILE_PATH) -> Path:
    """Write identity metadata to database/shadow.pid for Stop_Shadow.bat."""
    pid_path.parent.mkdir(parents=True, exist_ok=True)
    auth_hash = hashlib.sha256(auth_secret.encode("utf-8")).hexdigest()
    exe_path = _get_real_process_exe()
    cmdline = _get_win32_cmdline().strip()
    started_at = datetime.now(timezone.utc).isoformat()

    lines = [
        f"pid={os.getpid()}",
        f"exe={exe_path}",
        f"cmdline={cmdline}",
        f"started_at={started_at}",
        f"auth_hash={auth_hash}",
    ]
    pid_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return pid_path


def remove_pid_file(pid_path: Path = PID_FILE_PATH) -> None:
    """Remove PID file on graceful server shutdown only if owned by this process."""
    try:
        if not pid_path.exists():
            return
        content = pid_path.read_text(encoding="utf-8")
        recorded_pid = ""
        for line in content.splitlines():
            if line.startswith("pid="):
                recorded_pid = line.split("=", 1)[1].strip()
                break
        if recorded_pid and recorded_pid != str(os.getpid()):
            logger.warning(
                "Skipping PID file removal: owned by PID %s (current PID %s).",
                recorded_pid,
                os.getpid(),
            )
            return
        pid_path.unlink()
    except OSError as exc:
        logger.warning("Could not remove PID file %s: %s", pid_path, exc)


def create_app(
    config_manager: ConfigManager | None = None,
    db_path: Path | None = None,
    auth_secret: str | None = None,
    manage_pid: bool = True,
    security_ledger: SecurityLedger | None = None,
    key_manager: KeyManager | None = None,
) -> FastAPI:
    """Build and configure the FastAPI application instance."""
    cfg_mgr = config_manager or ConfigManager()
    resolved_db = db_path or DEFAULT_DB_PATH
    secret = auth_secret or _load_auth_secret()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        init_db(resolved_db)
        if manage_pid:
            write_pid_file(secret)

        ledger = security_ledger or SecurityLedger(db_path=resolved_db)
        sec_mgr = SecurityManager(ledger=ledger)
        km = key_manager or KeyManager(ledger=ledger)
        recovery_mgr = RecoveryManager(db_path=resolved_db)
        evo_mgr = SelfEvolutionManager(ledger=ledger)
        app.state.security_ledger = ledger
        app.state.security_manager = sec_mgr
        app.state.key_manager = km
        app.state.recovery_manager = recovery_mgr
        app.state.evolution_manager = evo_mgr

        try:
            ledger.ensure_genesis()
            ledger.init_protected_baseline_if_empty()
            km.import_from_env_on_startup()
            os_prof = app.state.os_profile
            ledger.log_event(
                "OS_PROFILE_DETECTED",
                "server.py",
                {
                    "product_name": os_prof["product_name"],
                    "build_number": os_prof["build_number"],
                    "is_legacy_win10": os_prof["is_legacy_win10"],
                },
            )
            app.state.security_status = ledger.verify_chain_and_files()
        except Exception as exc:
            logger.warning("Startup security/keyring initialization notice: %s", exc)
            app.state.security_status = {
                "ok": False,
                "chain_valid": False,
                "files_valid": False,
                "tamper_locked": ledger.tamper_locked,
                "alert": str(exc),
                "tamper_model": "tamper-evident",
            }

        os_prof = app.state.os_profile
        logger.info(
            "OS_PROFILE_DETECTED: %s (build=%s, legacy_win10=%s)",
            os_prof["product_name"],
            os_prof["build_number"],
            os_prof["is_legacy_win10"],
        )
        if os_prof["is_legacy_win10"]:
            logger.warning("Windows 10 legacy mode active: %s", os_prof["banner"])
        async def _ollama_idle_watchdog() -> None:
            while True:
                await asyncio.sleep(60)
                brain = getattr(app.state, "shadow_brain", None)
                if brain is not None:
                    try:
                        await brain.maybe_unload_idle_ollama()
                    except Exception:
                        pass

        watchdog_task = asyncio.create_task(_ollama_idle_watchdog())
        storage_mgr = StorageManager(
            shadow_root=SHADOW_ROOT,
            db_path=resolved_db,
            config_manager=cfg_mgr,
            ledger=ledger,
        )
        app.state.storage_manager = storage_mgr
        storage_mgr.start_daily_scheduler()

        evo_state = evo_mgr.read_evolution_state()
        evo_health_task = None
        if evo_state.get("pending_health_check") and evo_state.get("timestamp"):
            port = int(cfg_mgr.get("app.port", 8765))
            ts_pending = str(evo_state["timestamp"])

            async def _post_reload_check() -> None:
                await asyncio.sleep(1.5)
                await asyncio.to_thread(
                    evo_mgr.verify_post_reload_health,
                    ts_pending,
                    port=port,
                    timeout_s=30.0,
                    app_state=app.state,
                )

            evo_health_task = asyncio.create_task(_post_reload_check())

        try:
            yield
        finally:
            await storage_mgr.stop_daily_scheduler()
            if evo_health_task is not None and not evo_health_task.done():
                evo_health_task.cancel()
            watchdog_task.cancel()
            try:
                await watchdog_task
            except asyncio.CancelledError:
                pass
            brain = getattr(app.state, "shadow_brain", None)
            if brain is not None:
                try:
                    await brain.unload_ollama_now()
                except Exception:
                    pass
            if manage_pid:
                remove_pid_file()
            logger.info("SHADOW server lifecycle cleanup completed.")

    app = FastAPI(title="SHADOW", version=str(cfg_mgr.get("app.version", "0.1.0")), lifespan=lifespan)
    app.state.config_manager = cfg_mgr
    app.state.db_path = resolved_db
    app.state.auth_secret = secret
    app.state.shadow_root = SHADOW_ROOT
    app.state.started_monotonic = time.monotonic()
    app.state.exit_code = 0
    app.state.uvicorn_server = None
    app.state.os_profile = detect_os_profile()
    app.state.ollama_installed = find_ollama_binary() is not None

    def _validate_hud_request(request: Request) -> None:
        client_host = request.client.host if request.client else ""
        if client_host not in LOCAL_CLIENTS:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Localhost only.")
        port = int(app.state.config_manager.get("app.port", 8765))
        host = request.headers.get("host", "")
        if host not in {f"127.0.0.1:{port}", f"localhost:{port}"}:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid Host.")

    @app.get("/", response_class=HTMLResponse)
    def serve_hud(request: Request) -> FileResponse:
        _validate_hud_request(request)
        index_path = FRONTEND_DIR / "index.html"
        if not index_path.exists():
            raise HTTPException(status_code=404, detail="HUD index.html missing.")
        response = FileResponse(index_path, media_type="text/html; charset=utf-8")
        token = sign_session_token(app.state.auth_secret)
        response.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=token,
            httponly=True,
            samesite="strict",
            secure=False,
            path="/",
        )
        return response

    @app.get("/fallback.html", response_class=HTMLResponse)
    def serve_fallback(request: Request) -> FileResponse:
        _validate_hud_request(request)
        fallback_path = FRONTEND_DIR / "fallback.html"
        if not fallback_path.exists():
            raise HTTPException(status_code=404, detail="HUD fallback.html missing.")
        response = FileResponse(fallback_path, media_type="text/html; charset=utf-8")
        token = sign_session_token(app.state.auth_secret)
        response.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=token,
            httponly=True,
            samesite="strict",
            secure=False,
            path="/",
        )
        return response

    app.include_router(api_router)
    app.include_router(ws_router)

    for sub in ("css", "js", "vendor", "assets"):
        sub_dir = FRONTEND_DIR / sub
        if sub_dir.exists():
            app.mount(f"/{sub}", StaticFiles(directory=str(sub_dir)), name=sub)

    return app


def _is_port_available(host: str, port: int) -> bool:
    """Return True if TCP host:port can be bound without conflict."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        try:
            probe.bind((host, port))
            return True
        except OSError:
            return False


def main() -> int:
    """Start SHADOW Uvicorn server bound strictly to localhost and exit with app.state.exit_code."""
    cfg_mgr = ConfigManager()
    port = int(cfg_mgr.get("app.port", 8765))
    host = "127.0.0.1"  # Never bind 0.0.0.0

    if not _is_port_available(host, port):
        logger.error(
            "Port %s:%d is already in use (another SHADOW instance may be running). "
            "Stop it first via Stop_Shadow.bat or Task Manager.",
            host,
            port,
        )
        return 1

    app = create_app(config_manager=cfg_mgr)
    uv_config = uvicorn.Config(
        app=app,
        host=host,
        port=port,
        log_level="info",
        access_log=False,
    )
    uv_server = uvicorn.Server(uv_config)
    app.state.uvicorn_server = uv_server

    logger.info("Starting SHADOW server at http://%s:%d", host, port)
    uv_server.run()
    exit_code = int(getattr(app.state, "exit_code", 0))
    logger.info("SHADOW server exiting with code %d", exit_code)
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
