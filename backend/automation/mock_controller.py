"""Mock PCController for safe unit testing without GUI/process side-effects."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from backend.automation.pc_controller import PCController


class MockPCController(PCController):
    """Uses real path/symlink/lock security checks while mocking GUI/process side-effects."""

    def __init__(
        self,
        approved_roots: list[Path],
        autosave_dir: Path | None = None,
        audit_callback: Callable[[str, str, dict[str, Any]], None] | None = None,
        sleep_fn: Callable[[float], None] | None = None,
        mock_dpi: int = 144,  # 150% scaling default for test coverage
    ) -> None:
        super().__init__(
            approved_roots=approved_roots,
            autosave_dir=autosave_dir,
            audit_callback=audit_callback,
            sleep_fn=sleep_fn or (lambda _s: None),
        )
        self.mock_dpi = mock_dpi
        self.action_log: list[dict[str, Any]] = []
        self.running_apps: set[str] = set()

    def open_app(self, app_name: str) -> dict[str, Any]:
        key, spec = self._resolve_app_spec(app_name)
        self.running_apps.add(key)
        entry = {"action": "open_app", "app": key, "display_name": spec.get("display_name", key)}
        self.action_log.append(entry)
        return {"ok": True, "app": key, "display_name": spec.get("display_name", key), "pid": 4242, "verified": True}

    def close_app(self, app_name: str) -> dict[str, Any]:
        key, _ = self._resolve_app_spec(app_name)
        was_running = key in self.running_apps
        self.running_apps.discard(key)
        self.action_log.append({"action": "close_app", "app": key})
        return {"ok": True, "app": key, "closed_pids": [4242] if was_running else []}

    def window_action(self, action: str, title_query: str = "") -> dict[str, Any]:
        self.action_log.append({"action": f"window_{action}", "title_query": title_query})
        if action == "list":
            return {"ok": True, "windows": [{"hwnd": 1001, "title": "SHADOW Mock Window"}]}
        return {"ok": True, "action": action, "title": title_query or "SHADOW Mock Window"}

    def open_url(self, raw_url: str) -> dict[str, Any]:
        safe_url = self.validate_http_url(raw_url)
        self.action_log.append({"action": "open_url", "url": safe_url})
        return {"ok": True, "url": safe_url}

    def media_control(self, action: str, steps: int = 1) -> dict[str, Any]:
        self.action_log.append({"action": "media_control", "media_action": action, "steps": steps})
        return {"ok": True, "action": action, "backend": "mock"}

    def get_dpi_for_foreground_window(self) -> int:  # type: ignore[override]
        return self.mock_dpi
