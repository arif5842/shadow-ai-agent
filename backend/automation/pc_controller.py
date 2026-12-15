"""Windows PC automation engine: apps, DPI/multi-monitor, media, and safe file operations."""

from __future__ import annotations

import ctypes
import ctypes.wintypes
import fnmatch
import os
import shutil
import stat
import subprocess
import sys
import time
import unicodedata
import urllib.parse
import webbrowser
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import psutil

from backend.recovery.logger import get_logger
from config.config_manager import SHADOW_ROOT, load_apps

logger = get_logger("shadow.pc_controller")

SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79

BLOCKED_BASENAMES = frozenset({".env", "credentials", "ntuser.dat"})
BLOCKED_EXTENSIONS = frozenset({".pem", ".key"})
BLOCKED_PATH_PARTS = frozenset({".ssh"})

FILE_CATEGORIES: dict[str, frozenset[str]] = {
    "images": frozenset({".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp", ".svg", ".ico"}),
    "documents": frozenset({".pdf", ".doc", ".docx", ".txt", ".md", ".rtf", ".xlsx", ".csv", ".pptx"}),
    "code": frozenset({".py", ".js", ".ts", ".html", ".css", ".json", ".yaml", ".yml", ".bat", ".ps1"}),
    "archives": frozenset({".zip", ".rar", ".7z", ".tar", ".gz"}),
    "media": frozenset({".mp3", ".wav", ".flac", ".mp4", ".mkv", ".avi", ".mov"}),
}

URL_SHORTCUTS: dict[str, str] = {
    "google": "https://www.google.com",
    "youtube": "https://www.youtube.com",
    "gmail": "https://mail.google.com",
    "whatsapp_web": "https://web.whatsapp.com",
    "tradingview": "https://www.tradingview.com",
}


class SecurityPathError(PermissionError):
    """Raised when a path violates approved-root, secret-file, or symlink policies."""


class SymlinkSecurityError(SecurityPathError):
    """Raised when a symlink, junction, or NTFS reparse point is detected."""

    def __init__(self, path: str | Path) -> None:
        self.target_path = str(path)
        super().__init__(
            f"Boss, {path} ek symlink/junction hai — safe operations ke liye ye allowed nahi hai."
        )


def _to_long_path(path: Path) -> str:
    """Convert Windows paths > 240 chars to \\\\?\\ extended-length form."""
    raw = str(path)
    if sys.platform != "win32" or len(raw) <= 240 or raw.startswith("\\\\?\\"):
        return raw
    if raw.startswith("\\\\"):
        return "\\\\?\\UNC\\" + raw[2:]
    return "\\\\?\\" + raw


def normalize_win_path(raw_path: str | Path) -> str:
    """Apply NFC Unicode normalization for Hindi/Urdu Windows filenames."""
    return unicodedata.normalize("NFC", str(raw_path).strip())


def is_reparse_or_symlink(path: Path) -> bool:
    """Detect symlinks, directory junctions, and NTFS FILE_ATTRIBUTE_REPARSE_POINT."""
    try:
        if path.is_symlink():
            return True
    except OSError:
        return True
    try:
        st = os.lstat(_to_long_path(path))
    except FileNotFoundError:
        return False
    except OSError:
        return True
    attrs = getattr(st, "st_file_attributes", 0)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return bool(attrs & reparse_flag)


def default_approved_roots(shadow_root: Path = SHADOW_ROOT) -> list[Path]:
    """Return canonical approved directory roots for safe file operations."""
    profile = Path(os.environ.get("USERPROFILE", str(Path.home())))
    roots = [
        profile / "Desktop",
        profile / "Downloads",
        profile / "Documents",
        shadow_root / "workspace",
    ]
    return [r.resolve(strict=False) for r in roots]


class PCController:
    """Windows desktop automation and safe file-management engine."""

    def __init__(
        self,
        approved_roots: list[Path] | None = None,
        autosave_dir: Path | None = None,
        apps_map: dict[str, Any] | None = None,
        audit_callback: Callable[[str, str, dict[str, Any]], None] | None = None,
        sleep_fn: Callable[[float], None] | None = None,
    ) -> None:
        self._roots = [
            Path(r).resolve(strict=False)
            for r in (approved_roots if approved_roots is not None else default_approved_roots())
        ]
        self._autosave_dir = (
            Path(autosave_dir) if autosave_dir else (SHADOW_ROOT / "backups" / "autosave")
        )
        self._apps = apps_map if apps_map is not None else load_apps()
        self._audit = audit_callback
        self._sleep = sleep_fn or time.sleep
        self._av_fallback_notified = False
        self._launched_pids: dict[str, list[int]] = {}

    def _emit_audit(self, action_type: str, target: str, details: dict[str, Any]) -> None:
        if self._audit is not None:
            try:
                self._audit(action_type, target, details)
            except Exception as exc:
                logger.warning("Audit callback failed: %s", exc)

    # ------------------------------------------------------------------
    # Path Validation & Symlink/Reparse-Point Protection
    # ------------------------------------------------------------------
    @staticmethod
    def _is_blocked_sensitive(path: Path) -> bool:
        name_lower = path.name.lower()
        if name_lower in BLOCKED_BASENAMES or name_lower.startswith(".env."):
            return True
        if path.suffix.lower() in BLOCKED_EXTENSIONS:
            return True
        parts_lower = {part.lower() for part in path.parts}
        return bool(parts_lower & BLOCKED_PATH_PARTS)

    @staticmethod
    def _is_onedrive_path(path: Path) -> bool:
        parts_lower = {part.lower() for part in path.parts}
        if any("onedrive" in p for p in parts_lower):
            return True
        for env_key in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial"):
            val = os.environ.get(env_key, "").strip()
            if val:
                try:
                    if path.resolve(strict=False).is_relative_to(Path(val).resolve(strict=False)):
                        return True
                except Exception:
                    pass
        return False

    def _match_approved_root(self, candidate: Path) -> Path | None:
        abs_candidate = Path(os.path.abspath(str(candidate)))
        for root in self._roots:
            abs_root = Path(os.path.abspath(str(root)))
            if abs_candidate.is_relative_to(abs_root):
                return root
        resolved = candidate.resolve(strict=False)
        for root in self._roots:
            if resolved.is_relative_to(root):
                return root
        return None

    def _check_component_chain_reparse(self, candidate: Path, root: Path) -> None:
        """Walk every path component from root down to candidate and reject reparse points."""
        abs_candidate = Path(os.path.abspath(str(candidate)))
        abs_root = Path(os.path.abspath(str(root)))

        if is_reparse_or_symlink(abs_root):
            self._emit_audit("SYMLINK_REJECTED", str(abs_root), {"reason": "approved_root_reparse"})
            raise SymlinkSecurityError(abs_root)

        try:
            rel_parts = abs_candidate.relative_to(abs_root).parts
        except ValueError:
            rel_parts = ()

        cursor = abs_root
        for part in rel_parts:
            cursor = cursor / part
            if is_reparse_or_symlink(cursor):
                self._emit_audit("SYMLINK_REJECTED", str(cursor), {"target": str(candidate)})
                raise SymlinkSecurityError(cursor)

        if is_reparse_or_symlink(abs_candidate):
            self._emit_audit("SYMLINK_REJECTED", str(abs_candidate), {"target": str(candidate)})
            raise SymlinkSecurityError(abs_candidate)

    def validate_safe_path(self, raw_path: str | Path, must_exist: bool = False) -> Path:
        """Normalize, check sensitive blocks, check reparse-points, and validate approved root."""
        norm = normalize_win_path(raw_path)
        if not norm:
            raise SecurityPathError("Empty path is not permitted.")

        candidate = Path(norm)
        if not candidate.is_absolute():
            candidate = (SHADOW_ROOT / "workspace") / candidate

        if self._is_blocked_sensitive(candidate):
            raise SecurityPathError(f"Access to sensitive path {candidate.name!r} is blocked.")

        matched_root = self._match_approved_root(candidate)
        if matched_root is None:
            raise SecurityPathError(
                f"Path {candidate} is outside approved roots (Desktop, Downloads, Documents, workspace)."
            )

        self._check_component_chain_reparse(candidate, matched_root)

        # Canonical revalidation immediately after symlink chain walk
        canonical = candidate.resolve(strict=False)
        if not canonical.is_relative_to(matched_root.resolve(strict=False)):
            raise SecurityPathError(f"Canonical path traversal blocked: {canonical}")
        if self._is_blocked_sensitive(canonical):
            raise SecurityPathError(f"Access to sensitive path {canonical.name!r} is blocked.")
        if must_exist and not canonical.exists():
            raise FileNotFoundError(f"File or folder not found: {canonical}")
        return canonical

    def _revalidate_before_destructive(self, path: Path, must_exist: bool = True) -> Path:
        """Mandatory immediate canonical + reparse-point revalidation right before destructive ops."""
        return self.validate_safe_path(path, must_exist=must_exist)

    def _find_locking_process(self, target: Path) -> str | None:
        """Identify which process holds an open handle to target via psutil."""
        norm_target = str(target).lower()
        for proc in psutil.process_iter(["pid", "name"]):
            try:
                for f in proc.open_files():
                    if str(f.path).lower() == norm_target:
                        return f"{proc.info.get('name')} (PID {proc.info.get('pid')})"
            except (psutil.AccessDenied, psutil.NoSuchProcess, OSError):
                continue
        return None

    def _with_locked_retry(self, target: Path, fn: Callable[[], Any]) -> Any:
        """Retry file operation 3x with 200ms backoff on Windows file locks."""
        attempts = 3
        for idx in range(attempts):
            try:
                return fn()
            except PermissionError as exc:
                if idx < attempts - 1:
                    self._sleep(0.2)
                    continue
                holder = self._find_locking_process(target)
                if holder:
                    raise PermissionError(f"file in use by {holder}") from exc
                raise PermissionError(f"file in use by another process: {exc}") from exc

    def _backup_before_destructive(self, target: Path) -> str | None:
        """Copy existing file to backups/autosave/<timestamp>/ before modifying/deleting."""
        if not target.exists() or not target.is_file():
            return None
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        dest_dir = self._autosave_dir / stamp
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest_file = dest_dir / target.name
        shutil.copy2(_to_long_path(target), _to_long_path(dest_file))
        return str(dest_file)

    @staticmethod
    def _load_workspace_gitignore(root: Path) -> list[str]:
        gi = root / ".gitignore"
        if not gi.exists() or not gi.is_file():
            return []
        patterns: list[str] = []
        for line in gi.read_text(encoding="utf-8", errors="ignore").splitlines():
            stripped = line.strip()
            if stripped and not stripped.startswith("#"):
                patterns.append(stripped.rstrip("/"))
        return patterns

    # ------------------------------------------------------------------
    # Safe File & Folder Operations (Section 5C)
    # ------------------------------------------------------------------
    def file_op(
        self,
        operation: str,
        path: str,
        dest_path: str | None = None,
        content: str | None = None,
        query: str | None = None,
        confirm_destructive: bool = False,
    ) -> dict[str, Any]:
        """Execute safe file operations within approved roots with symlink & lock guards."""
        op = operation.lower().strip()
        target = self.validate_safe_path(path, must_exist=(op in {"read", "list", "delete", "move", "rename", "copy", "organize"}))
        onedrive_warn = (
            "OneDrive-synced folder detected — verify before permanent changes."
            if self._is_onedrive_path(target)
            else None
        )

        if op == "read":
            data = self._with_locked_retry(
                target, lambda: Path(_to_long_path(target)).read_text(encoding="utf-8", errors="replace")
            )
            return {"ok": True, "operation": op, "path": str(target), "content": data}

        if op == "list":
            if not target.is_dir():
                raise NotADirectoryError(f"Not a directory: {target}")
            items = [
                {"name": p.name, "is_dir": p.is_dir(), "size": p.stat().st_size if p.is_file() else 0}
                for p in sorted(target.iterdir())
                if not is_reparse_or_symlink(p) and not self._is_blocked_sensitive(p)
            ]
            return {"ok": True, "operation": op, "path": str(target), "items": items}

        if op == "search":
            if not query:
                raise ValueError("Search requires a query.")
            if not target.is_dir():
                raise NotADirectoryError(f"Not a directory: {target}")
            gitignore_patterns = self._load_workspace_gitignore(target)
            seen_lower: set[str] = set()
            matches: list[str] = []
            q_lower = query.lower()
            for dirpath, dirnames, filenames in os.walk(str(target), followlinks=False):
                dp = Path(dirpath)
                # Prune symlinks, blocked dirs, and .gitignore matches
                dirnames[:] = [
                    d
                    for d in dirnames
                    if not is_reparse_or_symlink(dp / d)
                    and not self._is_blocked_sensitive(dp / d)
                    and not any(fnmatch.fnmatch(d, pat) for pat in gitignore_patterns)
                ]
                for fname in filenames:
                    fp = dp / fname
                    if is_reparse_or_symlink(fp) or self._is_blocked_sensitive(fp):
                        continue
                    if any(fnmatch.fnmatch(fname, pat) for pat in gitignore_patterns):
                        continue
                    if q_lower in fname.lower():
                        key = str(fp).lower()
                        if key not in seen_lower:
                            seen_lower.add(key)
                            matches.append(str(fp))
            return {"ok": True, "operation": op, "query": query, "matches": matches}

        if op in {"create", "write"}:
            # Immediate canonical revalidation right before write
            safe_target = self._revalidate_before_destructive(target, must_exist=False)
            backup_path = self._backup_before_destructive(safe_target) if safe_target.exists() else None
            safe_target.parent.mkdir(parents=True, exist_ok=True)
            text_val = "" if content is None else content
            self._with_locked_retry(
                safe_target,
                lambda: Path(_to_long_path(safe_target)).write_text(text_val, encoding="utf-8"),
            )
            return {
                "ok": True,
                "operation": op,
                "path": str(safe_target),
                "backup_path": backup_path,
                "onedrive_warning": onedrive_warn,
            }

        if op == "delete":
            if not confirm_destructive:
                raise PermissionError("Delete requires explicit confirmation (confirm_destructive=True).")
            safe_target = self._revalidate_before_destructive(target, must_exist=True)
            backup_path = self._backup_before_destructive(safe_target)
            if safe_target.is_dir():
                self._with_locked_retry(safe_target, lambda: shutil.rmtree(_to_long_path(safe_target)))
            else:
                self._with_locked_retry(safe_target, lambda: os.unlink(_to_long_path(safe_target)))
            return {
                "ok": True,
                "operation": op,
                "path": str(safe_target),
                "backup_path": backup_path,
                "onedrive_warning": onedrive_warn,
            }

        if op in {"move", "rename", "copy"}:
            if not dest_path:
                raise ValueError(f"{op} requires dest_path.")
            safe_src = self._revalidate_before_destructive(target, must_exist=True)
            safe_dst = self._revalidate_before_destructive(Path(normalize_win_path(dest_path)), must_exist=False)
            backup_path = self._backup_before_destructive(safe_dst) if safe_dst.exists() else None
            safe_dst.parent.mkdir(parents=True, exist_ok=True)
            if op == "copy":
                if safe_src.is_dir():
                    self._with_locked_retry(
                        safe_src,
                        lambda: shutil.copytree(_to_long_path(safe_src), _to_long_path(safe_dst), symlinks=False),
                    )
                else:
                    self._with_locked_retry(
                        safe_src,
                        lambda: shutil.copy2(_to_long_path(safe_src), _to_long_path(safe_dst)),
                    )
            else:
                src_backup = self._backup_before_destructive(safe_src)
                backup_path = backup_path or src_backup
                self._with_locked_retry(
                    safe_src,
                    lambda: shutil.move(_to_long_path(safe_src), _to_long_path(safe_dst)),
                )
            return {
                "ok": True,
                "operation": op,
                "src": str(safe_src),
                "dest": str(safe_dst),
                "backup_path": backup_path,
                "onedrive_warning": onedrive_warn,
            }

        if op == "organize":
            safe_dir = self._revalidate_before_destructive(target, must_exist=True)
            if not safe_dir.is_dir():
                raise NotADirectoryError(f"Not a directory: {safe_dir}")
            moved: list[dict[str, str]] = []
            for entry in list(safe_dir.iterdir()):
                if is_reparse_or_symlink(entry) or not entry.is_file() or self._is_blocked_sensitive(entry):
                    continue
                ext = entry.suffix.lower()
                category = "other"
                for cat, exts in FILE_CATEGORIES.items():
                    if ext in exts:
                        category = cat
                        break
                cat_dir = self._revalidate_before_destructive(safe_dir / category, must_exist=False)
                cat_dir.mkdir(parents=True, exist_ok=True)
                dst = self._revalidate_before_destructive(cat_dir / entry.name, must_exist=False)
                self._with_locked_retry(entry, lambda e=entry, d=dst: shutil.move(_to_long_path(e), _to_long_path(d)))
                moved.append({"from": str(entry), "to": str(dst)})
            return {"ok": True, "operation": op, "moved_count": len(moved), "moved": moved}

        raise ValueError(f"Unsupported file operation: {operation!r}")

    # ------------------------------------------------------------------
    # Windows & App Management, DPI, Multi-Monitor (Section 5A)
    # ------------------------------------------------------------------
    def _resolve_app_spec(self, app_name: str) -> tuple[str, dict[str, Any]]:
        query = app_name.strip().lower()
        for key, spec in self._apps.items():
            if key.lower() == query or str(spec.get("display_name", "")).lower() == query:
                return key, spec
            if any(str(a).lower() == query for a in spec.get("aliases", [])):
                return key, spec
        raise PermissionError(f"Application {app_name!r} is not in config/apps.json allowlist.")

    @staticmethod
    def _resolve_windows_executable(cmd: str, executables: list[str]) -> str | None:
        """Resolve an allowlisted app command via PATH, Windows App Paths registry, or standard dirs."""
        direct = shutil.which(cmd)
        if direct:
            return direct
        for exe in executables:
            found = shutil.which(exe)
            if found:
                return found

        if sys.platform != "win32":
            return None

        import winreg

        candidates = list(executables)
        cmd_exe = cmd if cmd.lower().endswith(".exe") else f"{cmd}.exe"
        if cmd_exe not in candidates:
            candidates.append(cmd_exe)

        for exe in candidates:
            subkey = rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{exe}"
            for root_hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
                for view_flag in (0, getattr(winreg, "KEY_WOW64_64KEY", 0), getattr(winreg, "KEY_WOW64_32KEY", 0)):
                    try:
                        with winreg.OpenKey(root_hive, subkey, 0, winreg.KEY_READ | view_flag) as reg_key:
                            val, _ = winreg.QueryValueEx(reg_key, "")
                            cleaned = str(val).strip().strip('"')
                            if cleaned and Path(cleaned).is_file():
                                return cleaned
                    except OSError:
                        continue

        # Standard Windows fallback directories for common desktop apps
        pf = os.environ.get("ProgramFiles", r"C:\Program Files")
        pf86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
        local_app = os.environ.get("LOCALAPPDATA", "")
        roaming_app = os.environ.get("APPDATA", "")
        search_dirs = [
            Path(pf) / "Microsoft Office" / "Root" / "Office16",
            Path(pf86) / "Microsoft Office" / "Root" / "Office16",
            Path(pf) / "Google" / "Chrome" / "Application",
            Path(pf86) / "Microsoft" / "Edge" / "Application",
            Path(pf) / "Microsoft" / "Edge" / "Application",
            Path(local_app) / "Programs" / "Microsoft VS Code" if local_app else None,
            Path(roaming_app) / "Spotify" if roaming_app else None,
            Path(local_app) / "Microsoft" / "WindowsApps" if local_app else None,
        ]
        for folder in search_dirs:
            if folder is None or not folder.is_dir():
                continue
            for exe in candidates:
                candidate = folder / exe
                if candidate.is_file():
                    return str(candidate)
        return None

    def open_app(self, app_name: str) -> dict[str, Any]:
        key, spec = self._resolve_app_spec(app_name)
        cmd = str(spec["launch_cmd"])
        if cmd.endswith(":"):
            os.startfile(cmd)  # type: ignore[attr-defined]
            return {"ok": True, "app": key, "launch_cmd": cmd, "pid": None}

        resolved = self._resolve_windows_executable(cmd, list(spec.get("executables", [])))
        if not resolved:
            raise FileNotFoundError(
                f"{spec.get('display_name', key)} is PC par install nahi mila ({cmd})."
            )

        proc = subprocess.Popen([resolved], shell=False)
        self._launched_pids.setdefault(key, []).append(proc.pid)
        verified = psutil.pid_exists(proc.pid)
        return {
            "ok": True,
            "app": key,
            "display_name": spec.get("display_name", key),
            "executable": resolved,
            "pid": proc.pid,
            "verified": verified,
        }

    def close_app(self, app_name: str) -> dict[str, Any]:
        key, spec = self._resolve_app_spec(app_name)
        allowed_exes = {e.lower() for e in spec.get("executables", [])}
        closed_pids: list[int] = []
        for proc in psutil.process_iter(["pid", "name"]):
            try:
                pname = str(proc.info.get("name") or "").lower()
                if pname in allowed_exes:
                    proc.terminate()
                    closed_pids.append(int(proc.info["pid"]))
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        return {"ok": True, "app": key, "closed_pids": closed_pids}

    @staticmethod
    def get_dpi_for_foreground_window() -> int:
        if sys.platform != "win32":
            return 96
        try:
            user32 = ctypes.windll.user32
            hwnd = user32.GetForegroundWindow()
            if hwnd and hasattr(user32, "GetDpiForWindow"):
                dpi = int(user32.GetDpiForWindow(hwnd))
                if dpi > 0:
                    return dpi
            if hasattr(user32, "GetDpiForSystem"):
                dpi = int(user32.GetDpiForSystem())
                if dpi > 0:
                    return dpi
        except Exception:
            pass
        return 96

    @staticmethod
    def scale_coords(x: int, y: int, dpi: int | None = None) -> tuple[int, int]:
        """Scale logical 96-DPI coordinates by dpi/96."""
        actual_dpi = dpi if dpi is not None else PCController.get_dpi_for_foreground_window()
        factor = actual_dpi / 96.0
        return int(round(x * factor)), int(round(y * factor))

    @staticmethod
    def get_virtual_screen_bounds() -> dict[str, int]:
        if sys.platform != "win32":
            return {"x": 0, "y": 0, "width": 1920, "height": 1080}
        user32 = ctypes.windll.user32
        return {
            "x": int(user32.GetSystemMetrics(SM_XVIRTUALSCREEN)),
            "y": int(user32.GetSystemMetrics(SM_YVIRTUALSCREEN)),
            "width": int(user32.GetSystemMetrics(SM_CXVIRTUALSCREEN)),
            "height": int(user32.GetSystemMetrics(SM_CYVIRTUALSCREEN)),
        }

    @staticmethod
    def get_active_window_title() -> str:
        if sys.platform != "win32":
            return ""
        try:
            user32 = ctypes.windll.user32
            hwnd = user32.GetForegroundWindow()
            if not hwnd:
                return ""
            length = user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return ""
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            return buf.value
        except Exception:
            return ""

    def window_action(self, action: str, title_query: str = "") -> dict[str, Any]:
        if sys.platform != "win32":
            return {"ok": True, "action": action, "windows": []}

        user32 = ctypes.windll.user32
        windows: list[tuple[int, str]] = []

        @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.wintypes.HWND, ctypes.wintypes.LPARAM)
        def _enum_cb(hwnd: int, _lparam: int) -> bool:
            if user32.IsWindowVisible(hwnd):
                length = user32.GetWindowTextLengthW(hwnd)
                if length > 0:
                    buf = ctypes.create_unicode_buffer(length + 1)
                    user32.GetWindowTextW(hwnd, buf, length + 1)
                    if buf.value.strip():
                        windows.append((hwnd, buf.value))
            return True

        user32.EnumWindows(_enum_cb, 0)
        if action == "list":
            return {
                "ok": True,
                "windows": [{"hwnd": h, "title": t} for h, t in windows[:30]],
            }

        q = title_query.lower().strip()
        for hwnd, title in windows:
            if q and q in title.lower():
                if action == "minimize":
                    user32.ShowWindow(hwnd, 6)  # SW_MINIMIZE
                elif action == "maximize":
                    user32.ShowWindow(hwnd, 3)  # SW_MAXIMIZE
                elif action == "focus":
                    user32.ShowWindow(hwnd, 9)  # SW_RESTORE
                    user32.SetForegroundWindow(hwnd)
                return {"ok": True, "action": action, "title": title, "hwnd": hwnd}
        return {"ok": False, "error": f"No visible window matching {title_query!r}."}

    # ------------------------------------------------------------------
    # Browser URLs & Input Fallback Chain (Section 5B)
    # ------------------------------------------------------------------
    @staticmethod
    def validate_http_url(raw_url: str) -> str:
        key = raw_url.strip().lower()
        if key in URL_SHORTCUTS:
            return URL_SHORTCUTS[key]
        parsed = urllib.parse.urlparse(raw_url.strip())
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
            raise ValueError(
                f"Blocked unsafe URL {raw_url!r}: only http/https URLs with a host are allowed."
            )
        return raw_url.strip()

    def open_url(self, raw_url: str) -> dict[str, Any]:
        safe_url = self.validate_http_url(raw_url)
        webbrowser.open(safe_url)
        return {"ok": True, "url": safe_url}

    @staticmethod
    def _send_vk_ctypes(vk_code: int) -> None:
        if sys.platform != "win32":
            return
        user32 = ctypes.windll.user32
        KEYEVENTF_KEYUP = 0x0002
        user32.keybd_event(vk_code, 0, 0, 0)
        user32.keybd_event(vk_code, 0, KEYEVENTF_KEYUP, 0)

    def _press_key_with_fallback(self, pyautogui_key: str, vk_code: int) -> str:
        """Execute key press via pyautogui -> pynput -> native ctypes SendInput."""
        try:
            import pyautogui

            t0 = time.monotonic()
            pyautogui.press(pyautogui_key)
            if time.monotonic() - t0 > 5.0:
                raise TimeoutError("pyautogui blocked or timed out (>5s)")
            return "pyautogui"
        except Exception:
            pass

        try:
            from pynput.keyboard import Controller, Key

            kb = Controller()
            key_map = {
                "volumeup": Key.media_volume_up,
                "volumedown": Key.media_volume_down,
                "volumemute": Key.media_volume_mute,
                "playpause": Key.media_play_pause,
                "nexttrack": Key.media_next,
                "prevtrack": Key.media_previous,
            }
            if pyautogui_key in key_map:
                kb.tap(key_map[pyautogui_key])
                return "pynput"
        except Exception:
            pass

        self._send_vk_ctypes(vk_code)
        return "ctypes_sendinput"

    def media_control(self, action: str, steps: int = 1) -> dict[str, Any]:
        """Run media/volume/window-lock actions via fallback chain."""
        act = action.lower().strip()
        if act == "lock_pc":
            if sys.platform == "win32":
                ctypes.windll.user32.LockWorkStation()
            return {"ok": True, "action": act, "backend": "win32"}

        if act == "minimize_all":
            if sys.platform == "win32":
                user32 = ctypes.windll.user32
                user32.keybd_event(0x5B, 0, 0, 0)  # VK_LWIN
                user32.keybd_event(0x4D, 0, 0, 0)  # M
                user32.keybd_event(0x4D, 0, 2, 0)
                user32.keybd_event(0x5B, 0, 2, 0)
            return {"ok": True, "action": act, "backend": "win32"}

        if act == "alt_tab":
            if sys.platform == "win32":
                user32 = ctypes.windll.user32
                user32.keybd_event(0x12, 0, 0, 0)  # VK_MENU
                user32.keybd_event(0x09, 0, 0, 0)  # VK_TAB
                user32.keybd_event(0x09, 0, 2, 0)
                user32.keybd_event(0x12, 0, 2, 0)
            return {"ok": True, "action": act, "backend": "win32"}

        vk_table = {
            "volume_up": ("volumeup", 0xAF),
            "volume_down": ("volumedown", 0xAE),
            "mute": ("volumemute", 0xAD),
            "play_pause": ("playpause", 0xB3),
            "next_track": ("nexttrack", 0xB0),
            "prev_track": ("prevtrack", 0xB1),
        }
        if act not in vk_table:
            raise ValueError(f"Unsupported media action: {action!r}")

        pg_key, vk = vk_table[act]
        backend_used = "pyautogui"
        count = max(1, min(int(steps), 20)) if act in {"volume_up", "volume_down"} else 1
        for _ in range(count):
            backend_used = self._press_key_with_fallback(pg_key, vk)

        notice = None
        if backend_used != "pyautogui" and not self._av_fallback_notified:
            self._av_fallback_notified = True
            notice = f"Boss, pyautogui block/fail hua, input fallback ({backend_used}) use kiya."
        return {"ok": True, "action": act, "backend": backend_used, "notice": notice}

    # ------------------------------------------------------------------
    # Telemetry & Allowlisted Sandbox Checks (Section 5E / 5F / 6)
    # ------------------------------------------------------------------
    def get_pc_stats(self) -> dict[str, Any]:
        vm = psutil.virtual_memory()
        disk = psutil.disk_usage(str(SHADOW_ROOT))
        battery = psutil.sensors_battery()
        return {
            "cpu_percent": psutil.cpu_percent(interval=None),
            "ram_used_mb": round(vm.used / (1024 * 1024), 1),
            "ram_available_mb": round(vm.available / (1024 * 1024), 1),
            "ram_percent": vm.percent,
            "disk_free_gb": round(disk.free / (1024 ** 3), 2),
            "battery_percent": battery.percent if battery else None,
            "battery_plugged": battery.power_plugged if battery else None,
            "active_window": self.get_active_window_title(),
            "uptime_s": int(time.time() - psutil.boot_time()),
            "dpi": self.get_dpi_for_foreground_window(),
        }

    def run_safe_check(self, command: str, target: str = "") -> dict[str, Any]:
        """Run strictly allowlisted verification commands (no arbitrary shell)."""
        py_exe = sys.executable
        cmd_map: dict[str, list[str]] = {
            "py_compile": [py_exe, "-m", "py_compile", target] if target else [],
            "pytest": [py_exe, "-m", "pytest", target or "tests/unit", "-q"],
            "git_status": ["git", "status", "--short"],
            "git_diff": ["git", "diff", "--stat"],
        }
        argv = cmd_map.get(command)
        if not argv:
            raise ValueError(f"Command {command!r} is not in allowlist or missing target.")
        if command == "py_compile" and target:
            self.validate_safe_path(target, must_exist=True)
        proc = subprocess.run(
            argv,
            cwd=str(SHADOW_ROOT),
            capture_output=True,
            text=True,
            timeout=60,
            shell=False,
        )
        return {
            "ok": proc.returncode == 0,
            "returncode": proc.returncode,
            "stdout": proc.stdout[-4000:],
            "stderr": proc.stderr[-2000:],
        }
