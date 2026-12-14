"""SHADOW first-run bootstrap and prerequisite verifier."""

from __future__ import annotations

import argparse
import ctypes.util
import hashlib
import hmac
import json
import os
import platform
import secrets
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from dotenv import dotenv_values

from backend.memory.database import DEFAULT_DB_PATH, db_session, init_db
from backend.recovery.logger import get_logger
from backend.security.key_manager import KeyManager
from backend.security.security_ledger import SecurityLedger
from config.config_manager import ConfigManager, SHADOW_ROOT

ENV_PATH = SHADOW_ROOT / ".env"
META_PATH = SHADOW_ROOT / "database" / "meta.json"
VOSK_MODEL_DIR = SHADOW_ROOT / "backend" / "voice" / "models" / "vosk-model-small-hi-0.22"
MIN_FREE_DISK_GB = 3.0
KEYRING_SERVICE = "SHADOW_INTERNAL"
KEYRING_LEDGER_USER = "ledger_hmac_key"

logger = get_logger("shadow.setup")


def check_python_version() -> tuple[bool, str]:
    ok = sys.version_info >= (3, 11)
    ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    return ok, f"Python {ver} ({'OK' if ok else 'REQUIRES 3.11+'})"


def check_windows_os() -> tuple[bool, str, dict[str, Any]]:
    if platform.system() != "Windows":
        return False, f"Unsupported OS: {platform.system()} (Windows 11/10 only)", {}

    build = 0
    product = platform.platform()
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"SOFTWARE\Microsoft\Windows NT\CurrentVersion",
        ) as key:
            raw_build, _ = winreg.QueryValueEx(key, "CurrentBuildNumber")
            build = int(str(raw_build).strip())
            product, _ = winreg.QueryValueEx(key, "ProductName")
    except Exception:
        pass

    is_win11 = build >= 22000
    if is_win11 and "Windows 10" in str(product):
        product = str(product).replace("Windows 10", "Windows 11", 1)

    if is_win11:
        msg = f"{product} (build {build}) — PRIMARY supported"
    elif build >= 19045:
        msg = f"{product} (build {build}) — LEGACY compatibility mode (Win 11 recommended)"
    else:
        msg = f"{product} (build {build}) — older Windows build"
    return True, msg, {"product": product, "build": build, "is_win11": is_win11}


def check_vc_redist() -> tuple[bool, str]:
    found = ctypes.util.find_library("vcruntime140")
    if found:
        return True, f"vc_redist detected ({found})"
    sys32 = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "vcruntime140.dll"
    if sys32.exists():
        return True, f"vc_redist detected ({sys32})"
    return False, "vcruntime140.dll not found (install Microsoft Visual C++ Redistributable)"


def check_disk_space(root: Path = SHADOW_ROOT) -> tuple[bool, str]:
    free_gb = shutil.disk_usage(str(root)).free / (1024 ** 3)
    ok = free_gb >= MIN_FREE_DISK_GB
    return ok, f"Free disk: {free_gb:.2f} GB (minimum {MIN_FREE_DISK_GB:.0f} GB)"


def ensure_env_secret(env_path: Path = ENV_PATH) -> tuple[str, bool]:
    """Create .env with random SHADOW_AUTH_SECRET if missing or blank."""
    existing: dict[str, str | None] = {}
    if env_path.exists():
        existing = dotenv_values(env_path)

    secret = (existing.get("SHADOW_AUTH_SECRET") or "").strip()
    created_new = False
    if not secret:
        secret = secrets.token_urlsafe(32)
        created_new = True

    lines = [
        "# SHADOW Local Session Secret (never share or commit)",
        f"SHADOW_AUTH_SECRET={secret}",
        f"GEMINI_API_KEY={(existing.get('GEMINI_API_KEY') or '').strip()}",
        f"NVIDIA_API_KEY={(existing.get('NVIDIA_API_KEY') or '').strip()}",
        f"GROQ_API_KEY={(existing.get('GROQ_API_KEY') or '').strip()}",
    ]
    env_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return secret, created_new


def _get_or_create_ledger_key() -> bytes:
    """Retrieve or create the machine-bound HMAC key in Windows Credential Manager."""
    import keyring

    existing = keyring.get_password(KEYRING_SERVICE, KEYRING_LEDGER_USER)
    if existing:
        return bytes.fromhex(existing)
    raw = secrets.token_bytes(32)
    keyring.set_password(KEYRING_SERVICE, KEYRING_LEDGER_USER, raw.hex())
    return raw


def ensure_genesis_block(db_path: Path = DEFAULT_DB_PATH) -> bool:
    """Create block 0 (GENESIS) in ledger_blocks if not already present."""
    init_db(db_path)
    with db_session(db_path) as conn:
        row = conn.execute(
            "SELECT block_index FROM ledger_blocks WHERE block_index = 0"
        ).fetchone()
        if row is not None:
            return False

        key = _get_or_create_ledger_key()
        ts = datetime.now(timezone.utc).isoformat()
        action_type = "GENESIS"
        target_module = "setup.py"
        payload_hash = hashlib.sha256(b"SHADOW_GENESIS_V1").hexdigest()
        previous_hash = "0" * 64
        block_bytes = f"0|{ts}|{action_type}|{target_module}|{payload_hash}|{previous_hash}".encode(
            "utf-8"
        )
        sig = hmac.new(key, block_bytes, hashlib.sha256).hexdigest()

        conn.execute(
            """
            INSERT INTO ledger_blocks (
                block_index, timestamp_utc, action_type, target_module,
                payload_hash, previous_hash, block_signature
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (0, ts, action_type, target_module, payload_hash, previous_hash, sig),
        )
        return True


def ensure_initial_meta(meta_path: Path = META_PATH) -> bool:
    """Write initial database/meta.json structure if absent."""
    if meta_path.exists():
        return False
    meta_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": 1,
        "created_at_utc": datetime.now(timezone.utc).isoformat(),
        "protected_files": {},
        "note": "Populated and verified by security_ledger.py in Phase 5.",
    }
    meta_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return True


def check_vosk_model() -> tuple[str, str]:
    """Check presence of bundled Vosk Hindi model."""
    if VOSK_MODEL_DIR.exists() and any(VOSK_MODEL_DIR.iterdir()):
        return "OK", f"Vosk model present at {VOSK_MODEL_DIR}"
    return "INFO", (
        "Bundled Vosk Hindi model not yet present (scheduled for Phase 7 voice setup)."
    )


def detect_ollama_and_advise() -> tuple[bool, str]:
    """Detect Ollama binary without auto-installing."""
    ollama_bin = shutil.which("ollama")
    if not ollama_bin and os.name == "nt":
        for candidate in (
            Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Ollama" / "ollama.exe",
            Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Ollama" / "ollama.exe",
        ):
            if candidate.is_file():
                ollama_bin = str(candidate)
                break
    if ollama_bin:
        return True, f"Ollama detected at {ollama_bin}"
    return False, (
        "Ollama not installed. Optional install command (requires your consent): "
        "winget install Ollama.Ollama"
    )


def run_bootstrap(non_interactive: bool = False) -> int:
    """Run all Phase 1 bootstrap checks and initialization steps."""
    print("=" * 64)
    print("SHADOW First-Run Bootstrap")
    print("=" * 64)

    py_ok, py_msg = check_python_version()
    os_ok, os_msg, _ = check_windows_os()
    vc_ok, vc_msg = check_vc_redist()
    disk_ok, disk_msg = check_disk_space()

    print(f"[{'PASS' if py_ok else 'FAIL'}] {py_msg}")
    print(f"[{'PASS' if os_ok else 'FAIL'}] {os_msg}")
    print(f"[{'PASS' if vc_ok else 'WARN'}] {vc_msg}")
    print(f"[{'PASS' if disk_ok else 'FAIL'}] {disk_msg}")

    if not (py_ok and os_ok and disk_ok):
        print("\nBootstrap aborted: missing critical prerequisites.")
        return 1

    _, created_secret = ensure_env_secret()
    print(
        f"[PASS] .env SHADOW_AUTH_SECRET "
        f"({'generated' if created_secret else 'preserved'})"
    )

    genesis_created = ensure_genesis_block()
    print(
        f"[PASS] SQLite WAL DB & genesis ledger block "
        f"({'created' if genesis_created else 'verified'})"
    )

    meta_created = ensure_initial_meta()
    ledger = SecurityLedger(db_path=DEFAULT_DB_PATH, meta_path=META_PATH)
    baseline = ledger.init_protected_baseline_if_empty()
    print(
        f"[PASS] database/meta.json "
        f"({'initialized' if meta_created else 'present'}, {len(baseline)} protected files)"
    )

    km = KeyManager(ledger=ledger, env_path=ENV_PATH)
    imported = km.import_from_env_on_startup()
    if imported:
        print(f"[PASS] Imported {len(imported)} API key(s) from .env to Windows Credential Manager")

    cfg_mgr = ConfigManager()
    cred_status = km.get_configured_status()
    has_cloud_key = any(cred_status.values())
    if not has_cloud_key and cfg_mgr.get("mode") != "OFFLINE":
        cfg_mgr.update({"mode": "OFFLINE"})
    print(f"[PASS] Config loaded (mode={cfg_mgr.get('mode')})")

    vosk_status, vosk_msg = check_vosk_model()
    print(f"[{vosk_status}] {vosk_msg}")

    ollama_ok, ollama_msg = detect_ollama_and_advise()
    print(f"[{'PASS' if ollama_ok else 'INFO'}] {ollama_msg}")

    if ollama_ok and not non_interactive:
        print(
            "Optional offline models (<=3B): 'ollama pull llama3.2:1b' and "
            "'ollama pull qwen2.5-coder:1.5b' (run manually when online)."
        )

    print("=" * 64)
    print("SHADOW Bootstrap Complete. Start via Start_Shadow.bat or server.py")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="SHADOW first-run setup")
    parser.add_argument(
        "--non-interactive",
        action="store_true",
        help="Run without interactive prompts.",
    )
    args = parser.parse_args()
    return run_bootstrap(non_interactive=args.non_interactive)


if __name__ == "__main__":
    sys.exit(main())
