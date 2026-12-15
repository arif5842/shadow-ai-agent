"""Section 22 Skill System: manifest validation, isolated execution, 3-tier matching, and lifecycle."""

from __future__ import annotations

import asyncio
import difflib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import jsonschema
import psutil

from backend.ai.tool_schema import unregister_dynamic_tool_schema
from backend.automation.pc_controller import is_reparse_or_symlink
from backend.memory.database import DEFAULT_DB_PATH, db_session, init_db
from backend.recovery.logger import get_logger, redact_secrets
from backend.security.security_ledger import SecurityLedger
from config.config_manager import PACKAGES_PATH, SHADOW_ROOT

logger = get_logger("shadow.skill_manager")

DEFAULT_SKILLS_DIR = SHADOW_ROOT / "workspace" / "skills"
DEFAULT_TMP_DIR = SHADOW_ROOT / "workspace" / ".tmp"

MAX_SKILL_TIMEOUT_SECONDS = 300
DEFAULT_SKILL_TIMEOUT_SECONDS = 60

APPROVED_SPDX_LICENSES = frozenset(
    {
        "MIT",
        "APACHE-2.0",
        "BSD-2-CLAUSE",
        "BSD-3-CLAUSE",
        "ISC",
        "MPL-2.0",
        "PSF-2.0",
        "UNLICENSE",
        "CC0-1.0",
    }
)

_RUNTIME_TO_ENTRYPOINT = {
    "python": "main.py",
    "powershell": "main.ps1",
    "node": "main.js",
}

_SAFE_ENV_KEYS = (
    "PATH",
    "SYSTEMROOT",
    "COMSPEC",
    "WINDIR",
    "PATHEXT",
    "TEMP",
    "TMP",
    "PYTHONIOENCODING",
)

SKILL_MANIFEST_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "name",
        "version",
        "description",
        "author",
        "license",
        "entrypoint",
        "runtime",
        "permissions",
        "requires_packages",
        "trigger_keywords",
        "input_schema",
        "output_schema",
        "min_ram_mb",
        "offline_capable",
        "level",
    ],
    "properties": {
        "name": {"type": "string", "pattern": "^[a-z0-9_-]{2,40}$"},
        "version": {
            "type": "string",
            "pattern": r"^\d+\.\d+\.\d+(?:-[A-Za-z0-9.-]+)?$",
        },
        "description": {"type": "string", "minLength": 3, "maxLength": 240},
        "author": {"type": "string", "minLength": 1, "maxLength": 80},
        "license": {"type": "string", "minLength": 2, "maxLength": 32},
        "entrypoint": {"type": "string", "enum": ["main.py", "main.ps1", "main.js"]},
        "runtime": {"type": "string", "enum": ["python", "powershell", "node"]},
        "permissions": {
            "type": "array",
            "items": {
                "type": "string",
                "enum": ["file_read", "file_write", "network", "subprocess"],
            },
            "uniqueItems": True,
        },
        "requires_packages": {
            "type": "array",
            "items": {"type": "string", "minLength": 1},
        },
        "trigger_keywords": {
            "type": "array",
            "items": {"type": "string", "minLength": 1},
        },
        "input_schema": {"type": "object"},
        "output_schema": {"type": "object"},
        "min_ram_mb": {"type": "integer", "minimum": 16, "maximum": 4096},
        "offline_capable": {"type": "boolean"},
        "level": {"type": "integer", "enum": [1, 2, 3]},
    },
}


class SkillError(RuntimeError):
    """Base error for skill validation or runtime failures."""


class SkillValidationError(SkillError, ValueError):
    """Raised when a skill manifest, license, package, path, or smoke check fails."""


class SkillPermissionError(SkillError, PermissionError):
    """Raised when confirmation or sandbox permission is denied."""


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _parse_package_spec(spec: str) -> tuple[str, str | None]:
    clean = str(spec).strip()
    if "==" in clean:
        pkg, ver = clean.split("==", 1)
        return pkg.strip().lower(), ver.strip()
    return clean.lower(), None


def _build_sanitized_subprocess_env(
    extra: dict[str, str] | None = None,
) -> dict[str, str]:
    """Build subprocess environment stripping ALL secrets, tokens, and API keys."""
    env: dict[str, str] = {"PYTHONNOUSERSITE": "1", "PYTHONDONTWRITEBYTECODE": "1"}
    for key in _SAFE_ENV_KEYS:
        val = os.environ.get(key)
        if val is not None:
            env[key] = val
    if extra:
        for k, v in extra.items():
            upper = k.upper()
            if any(tok in upper for tok in ("KEY", "SECRET", "TOKEN", "PASSWORD", "CREDENTIAL")):
                continue
            env[k] = str(v)
    return env


def _load_sample_input_from_readme(readme_path: Path, input_schema: dict[str, Any]) -> dict[str, Any]:
    if readme_path.exists():
        content = readme_path.read_text(encoding="utf-8", errors="replace")
        for match in re.finditer(r"```json\s*(\{.*?\})\s*```", content, re.DOTALL | re.IGNORECASE):
            try:
                parsed = json.loads(match.group(1))
                if isinstance(parsed, dict):
                    jsonschema.validate(instance=parsed, schema=input_schema)
                    return parsed
            except Exception:
                continue
    # Derive minimal dummy object for required keys when README has no sample block
    props = dict(input_schema.get("properties") or {})
    sample: dict[str, Any] = {}
    for req_key in input_schema.get("required", []):
        prop_type = (props.get(req_key) or {}).get("type", "string")
        if prop_type == "integer":
            sample[req_key] = 1
        elif prop_type == "number":
            sample[req_key] = 1.0
        elif prop_type == "boolean":
            sample[req_key] = True
        elif prop_type == "array":
            sample[req_key] = []
        elif prop_type == "object":
            sample[req_key] = {}
        else:
            sample[req_key] = "smoke_test"
    return sample


class SkillManager:
    """Manages installation, 3-tier matching, isolated execution, and lifecycle of SHADOW skills."""

    def __init__(
        self,
        *,
        skills_dir: Path | None = None,
        tmp_dir: Path | None = None,
        db_path: Path | None = None,
        packages_path: Path | None = None,
        ledger: SecurityLedger | None = None,
        python_executable: str | None = None,
        ram_mb_fn: Callable[[], float] | None = None,
        pip_install_fn: Callable[[list[str]], tuple[bool, str]] | None = None,
        on_registry_change: Callable[[], None] | None = None,
    ) -> None:
        self.skills_dir = (Path(skills_dir) if skills_dir else DEFAULT_SKILLS_DIR).resolve(strict=False)
        self.tmp_dir = (Path(tmp_dir) if tmp_dir else DEFAULT_TMP_DIR).resolve(strict=False)
        self.db_path = Path(db_path) if db_path else DEFAULT_DB_PATH
        self.packages_path = Path(packages_path) if packages_path else PACKAGES_PATH
        self.ledger = ledger
        self.python_executable = python_executable or sys.executable
        self._ram_mb_fn = ram_mb_fn or (
            lambda: psutil.virtual_memory().available / (1024.0 * 1024.0)
        )
        self._pip_install_fn = pip_install_fn
        self._on_registry_change = on_registry_change

        self.skills_dir.mkdir(parents=True, exist_ok=True)
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        init_db(self.db_path)

    def _emit_ledger(self, event_type: str, skill_name: str, metadata: dict[str, Any]) -> None:
        if self.ledger is None:
            return
        try:
            self.ledger.log_skill_event(event_type, skill_name, metadata)
        except Exception as exc:
            logger.warning("Skill ledger logging skipped for %s (%s): %s", skill_name, event_type, exc)

    def _notify_change(self) -> None:
        if self._on_registry_change is not None:
            try:
                self._on_registry_change()
            except Exception as exc:
                logger.warning("Skill registry callback error: %s", exc)

    def _load_approved_packages(self) -> dict[str, dict[str, Any]]:
        if not self.packages_path.exists():
            return {}
        data = json.loads(self.packages_path.read_text(encoding="utf-8"))
        return {
            str(k).lower(): dict(v)
            for k, v in (data.get("approved_packages") or {}).items()
        }

    def _verify_source_tree_safe(self, src_dir: Path) -> None:
        if not src_dir.exists() or not src_dir.is_dir():
            raise SkillValidationError(f"Skill folder does not exist: {src_dir}")
        if is_reparse_or_symlink(src_dir):
            raise SkillValidationError(f"Symlink/reparse point skill root rejected: {src_dir}")
        resolved_root = src_dir.resolve(strict=True)
        for root, dirs, files in os.walk(resolved_root, followlinks=False):
            root_path = Path(root)
            for dname in dirs:
                dp = root_path / dname
                if is_reparse_or_symlink(dp) or not dp.resolve(strict=False).is_relative_to(resolved_root):
                    raise SkillValidationError(f"Symlink or path escape blocked in skill dir: {dp}")
            for fname in files:
                fp = root_path / fname
                if is_reparse_or_symlink(fp) or not fp.resolve(strict=False).is_relative_to(resolved_root):
                    raise SkillValidationError(f"Symlink or path escape blocked in skill assets: {fp}")

    @staticmethod
    def validate_manifest(manifest: dict[str, Any]) -> dict[str, Any]:
        """Validate skill.json strictly against SKILL_MANIFEST_SCHEMA."""
        try:
            jsonschema.validate(instance=manifest, schema=SKILL_MANIFEST_SCHEMA)
        except jsonschema.ValidationError as exc:
            raise SkillValidationError(f"skill.json schema invalid: {exc.message}") from exc

        expected_entry = _RUNTIME_TO_ENTRYPOINT.get(manifest["runtime"])
        if manifest["entrypoint"] != expected_entry:
            raise SkillValidationError(
                f"Runtime {manifest['runtime']!r} requires entrypoint {expected_entry!r}, got {manifest['entrypoint']!r}."
            )
        return dict(manifest)

    def _verify_license(self, manifest: dict[str, Any], license_path: Path) -> str:
        if not license_path.exists() or not license_path.is_file():
            raise SkillValidationError("Missing required LICENSE file in skill folder.")
        if not license_path.read_text(encoding="utf-8", errors="replace").strip():
            raise SkillValidationError("LICENSE file must not be empty.")
        spdx = str(manifest.get("license") or "").strip().upper()
        if spdx not in APPROVED_SPDX_LICENSES:
            raise SkillValidationError(
                f"License {manifest.get('license')!r} is not in approved SPDX allowlist."
            )
        return spdx

    def _verify_packages(self, requires_packages: list[str]) -> list[str]:
        approved = self._load_approved_packages()
        verified: list[str] = []
        for raw_spec in requires_packages:
            pkg_name, pinned_ver = _parse_package_spec(raw_spec)
            entry = approved.get(pkg_name)
            if entry is None:
                raise SkillValidationError(
                    f"Package {raw_spec!r} is not in config/packages.json allowlist."
                )
            hashes = list(entry.get("sha256") or [])
            if not hashes:
                raise SkillValidationError(
                    f"Package {pkg_name!r} lacks SHA-256 hashes in config/packages.json."
                )
            if pinned_ver and entry.get("version") and str(entry["version"]) != pinned_ver:
                raise SkillValidationError(
                    f"Package {pkg_name!r} version {pinned_ver!r} mismatches approved {entry['version']!r}."
                )
            verified.append(f"{pkg_name}=={entry.get('version') or pinned_ver or ''}".rstrip("="))
        return verified

    def _safe_copy_skill_tree(self, src_dir: Path, name: str) -> Path:
        dest_dir = (self.skills_dir / name).resolve(strict=False)
        if not dest_dir.is_relative_to(self.skills_dir) or dest_dir == self.skills_dir:
            raise SkillValidationError(f"Unsafe target skill path rejected: {dest_dir}")
        if dest_dir.exists():
            if is_reparse_or_symlink(dest_dir):
                raise SkillValidationError(f"Target skill dir is symlink/reparse point: {dest_dir}")
            shutil.rmtree(dest_dir)

        src_resolved = src_dir.resolve(strict=True)
        dest_dir.mkdir(parents=True, exist_ok=True)
        for root, dirs, files in os.walk(src_resolved, followlinks=False):
            rel_root = Path(root).relative_to(src_resolved)
            cur_dest_root = (dest_dir / rel_root).resolve(strict=False)
            if not cur_dest_root.is_relative_to(dest_dir):
                raise SkillValidationError(f"Path traversal blocked while copying dir: {cur_dest_root}")
            for dname in dirs:
                dp = Path(root) / dname
                if is_reparse_or_symlink(dp):
                    raise SkillValidationError(f"Symlink blocked during copy: {dp}")
                (cur_dest_root / dname).mkdir(parents=True, exist_ok=True)
            for fname in files:
                sf = Path(root) / fname
                if is_reparse_or_symlink(sf):
                    raise SkillValidationError(f"Symlink blocked during copy: {sf}")
                df = (cur_dest_root / fname).resolve(strict=False)
                if not df.is_relative_to(dest_dir):
                    raise SkillValidationError(f"Path traversal blocked while copying file: {df}")
                shutil.copy2(sf, df)
        return dest_dir

    def _install_python_packages_venv(self, pkg_specs: list[str]) -> None:
        if not pkg_specs:
            return
        if self._pip_install_fn is not None:
            ok, msg = self._pip_install_fn(pkg_specs)
            if not ok:
                raise SkillValidationError(f"Venv package install failed: {msg}")
            return
        # Default project-local venv pip command (offline-friendly --no-index first)
        proc = subprocess.run(
            [self.python_executable, "-m", "pip", "install", "--no-index", *pkg_specs],
            capture_output=True,
            text=True,
            timeout=120,
            env=_build_sanitized_subprocess_env(),
        )
        if proc.returncode != 0:
            raise SkillValidationError(
                f"Venv package install failed: {redact_secrets(proc.stderr or proc.stdout)[:240]}"
            )

    def _safe_task_tmp_dir(self, task_id: str) -> Path:
        safe_id = "".join(ch for ch in task_id if ch.isalnum() or ch in {"-", "_"}) or "skill_tmp"
        candidate = (self.tmp_dir / safe_id).resolve(strict=False)
        if not candidate.is_relative_to(self.tmp_dir) or is_reparse_or_symlink(candidate):
            raise SkillPermissionError("Unsafe task tmp path for skill input/output.")
        candidate.mkdir(parents=True, exist_ok=True)
        return candidate

    def _run_subprocess_sync(
        self,
        *,
        manifest: dict[str, Any],
        skill_dir: Path,
        inputs: dict[str, Any],
        task_id: str,
        timeout_seconds: int,
    ) -> dict[str, Any]:
        runtime = str(manifest["runtime"])
        entrypoint = str(manifest["entrypoint"])
        entry_path = (skill_dir / entrypoint).resolve(strict=False)
        if not entry_path.is_relative_to(skill_dir) or not entry_path.exists():
            raise SkillValidationError(f"Missing or unsafe skill entrypoint: {entrypoint}")

        tmp_task_dir = self._safe_task_tmp_dir(task_id)
        input_file = tmp_task_dir / "skill_input.json"
        output_file = tmp_task_dir / "skill_output.json"
        input_file.write_text(json.dumps(inputs, ensure_ascii=False, indent=2), encoding="utf-8")
        if output_file.exists():
            output_file.unlink()

        if runtime == "python":
            cmd = [self.python_executable, str(entry_path), "--input", str(input_file)]
        elif runtime == "powershell":
            cmd = [
                "powershell.exe",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(entry_path),
                "-InputPath",
                str(input_file),
            ]
        else:
            cmd = ["node", str(entry_path), str(input_file)]

        perms = list(manifest.get("permissions") or [])
        env = _build_sanitized_subprocess_env(
            extra={
                "SHADOW_SKILL_NAME": str(manifest["name"]),
                "SHADOW_SKILL_INPUT_PATH": str(input_file),
                "SHADOW_SKILL_OUTPUT_PATH": str(output_file),
                "SHADOW_SKILL_NETWORK_ALLOWED": "1" if "network" in perms else "0",
            }
        )
        t0 = time.perf_counter()
        proc = subprocess.run(
            cmd,
            cwd=str(skill_dir),
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
        )
        duration_ms = int(round((time.perf_counter() - t0) * 1000.0))

        parsed_output: Any = None
        if proc.returncode == 0:
            if output_file.exists():
                raw_out = output_file.read_text(encoding="utf-8", errors="replace").strip()
                parsed_output = json.loads(raw_out) if raw_out else {}
            else:
                stdout_text = (proc.stdout or "").strip()
                if stdout_text:
                    try:
                        parsed_output = json.loads(stdout_text)
                    except json.JSONDecodeError:
                        parsed_output = {"output": stdout_text}
                else:
                    parsed_output = {}

        return {
            "returncode": proc.returncode,
            "duration_ms": duration_ms,
            "stdout": redact_secrets(proc.stdout or "")[:2000],
            "stderr": redact_secrets(proc.stderr or "")[:2000],
            "output": parsed_output,
        }

    def install_skill(
        self,
        path_or_url: str | Path,
        *,
        confirmed: bool = False,
        level3_approved: bool = False,
        smoke_input: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Validate, safely copy, venv-install, smoke-test, DB-register, and log a skill."""
        raw_src = str(path_or_url).strip()
        if raw_src.lower().startswith(("http://", "https://")):
            raise SkillValidationError(
                "Remote URL skill auto-download blocked unless downloaded to an approved local path."
            )
        if not (confirmed or level3_approved):
            raise SkillPermissionError(
                "Boss, skill install Level 3 confirmation ke bina allow nahi hai."
            )

        src_dir = Path(raw_src)
        self._verify_source_tree_safe(src_dir)

        manifest_path = src_dir / "skill.json"
        if not manifest_path.exists():
            raise SkillValidationError("Missing required skill.json manifest.")
        try:
            manifest_raw = json.loads(manifest_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise SkillValidationError(f"Malformed JSON in skill.json: {exc}") from exc

        manifest = self.validate_manifest(manifest_raw)
        name = str(manifest["name"])
        if not (src_dir / manifest["entrypoint"]).is_file():
            raise SkillValidationError(f"Missing entrypoint file: {manifest['entrypoint']}")
        if not (src_dir / "README.md").is_file():
            raise SkillValidationError("Missing required README.md file.")

        self._verify_license(manifest, src_dir / "LICENSE")
        pkg_specs = self._verify_packages(list(manifest.get("requires_packages") or []))

        dest_dir = self._safe_copy_skill_tree(src_dir, name)
        try:
            self._install_python_packages_venv(pkg_specs)
            sample = (
                dict(smoke_input)
                if smoke_input is not None
                else _load_sample_input_from_readme(dest_dir / "README.md", manifest["input_schema"])
            )
            jsonschema.validate(instance=sample, schema=manifest["input_schema"])
            smoke_res = self._run_subprocess_sync(
                manifest=manifest,
                skill_dir=dest_dir,
                inputs=sample,
                task_id=f"smoke_{name}_{uuid.uuid4().hex[:8]}",
                timeout_seconds=30,
            )
            if smoke_res["returncode"] != 0:
                raise SkillValidationError(
                    f"Skill smoke test failed (exit={smoke_res['returncode']}): {smoke_res['stderr']}"
                )
            try:
                jsonschema.validate(instance=smoke_res["output"], schema=manifest["output_schema"])
            except jsonschema.ValidationError as exc:
                raise SkillValidationError(
                    f"Skill smoke output failed output_schema: {exc.message}"
                ) from exc
        except Exception:
            if dest_dir.exists() and dest_dir.is_relative_to(self.skills_dir):
                shutil.rmtree(dest_dir, ignore_errors=True)
            raise

        manifest_canonical = json.dumps(manifest, sort_keys=True, ensure_ascii=False)
        manifest_sha = _sha256_text(manifest_canonical)
        now = datetime.now(timezone.utc).isoformat()
        with db_session(self.db_path) as conn:
            conn.execute(
                """
                INSERT INTO skills_registry (
                    name, version, path, manifest_json, manifest_sha256,
                    installed_at, last_used_at, use_count, success_count,
                    failure_count, enabled, level, permissions_json, notes
                ) VALUES (?, ?, ?, ?, ?, ?, NULL, 0, 0, 0, 1, ?, ?, '')
                ON CONFLICT(name) DO UPDATE SET
                    version = excluded.version,
                    path = excluded.path,
                    manifest_json = excluded.manifest_json,
                    manifest_sha256 = excluded.manifest_sha256,
                    installed_at = excluded.installed_at,
                    enabled = 1,
                    level = excluded.level,
                    permissions_json = excluded.permissions_json
                """,
                (
                    name,
                    manifest["version"],
                    str(dest_dir),
                    manifest_canonical,
                    manifest_sha,
                    now,
                    int(manifest["level"]),
                    json.dumps(manifest["permissions"]),
                ),
            )

        self._emit_ledger(
            "SKILL_INSTALLED",
            name,
            {
                "name": name,
                "version": manifest["version"],
                "license": manifest["license"],
                "manifest_sha256": manifest_sha,
                "permissions": manifest["permissions"],
            },
        )
        self._notify_change()
        return {
            "ok": True,
            "name": name,
            "version": manifest["version"],
            "path": str(dest_dir),
            "manifest_sha256": manifest_sha,
            "level": int(manifest["level"]),
        }

    def list_skills(self, *, enabled_only: bool = False) -> list[dict[str, Any]]:
        """List installed skills and metadata from skills_registry."""
        with db_session(self.db_path) as conn:
            sql = "SELECT * FROM skills_registry"
            if enabled_only:
                sql += " WHERE enabled = 1"
            sql += " ORDER BY name ASC"
            rows = conn.execute(sql).fetchall()

        items: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["enabled"] = bool(d["enabled"])
            d["manifest"] = json.loads(d["manifest_json"])
            d["permissions"] = json.loads(d["permissions_json"])
            d["soft_disabled"] = "soft_disabled" in str(d.get("notes") or "")
            items.append(d)
        return items

    def get_skill(self, name: str) -> dict[str, Any] | None:
        with db_session(self.db_path) as conn:
            row = conn.execute(
                "SELECT * FROM skills_registry WHERE name = ?", (name,)
            ).fetchone()
            if row is None:
                return None
            d = dict(row)
            d["enabled"] = bool(d["enabled"])
            d["manifest"] = json.loads(d["manifest_json"])
            d["permissions"] = json.loads(d["permissions_json"])
            d["soft_disabled"] = "soft_disabled" in str(d.get("notes") or "")
            return d

    def disable_skill(self, name: str) -> dict[str, Any]:
        """Hard-disable an installed skill while preserving its files."""
        with db_session(self.db_path) as conn:
            cur = conn.execute("UPDATE skills_registry SET enabled = 0 WHERE name = ?", (name,))
            if cur.rowcount == 0:
                raise KeyError(f"Skill not found: {name}")
        unregister_dynamic_tool_schema(f"skill__{name}")
        self._notify_change()
        return {"ok": True, "name": name, "enabled": False}

    def enable_skill(self, name: str) -> dict[str, Any]:
        """Re-enable a previously disabled skill and clear soft-disable."""
        with db_session(self.db_path) as conn:
            cur = conn.execute(
                "UPDATE skills_registry SET enabled = 1, notes = '' WHERE name = ?", (name,)
            )
            if cur.rowcount == 0:
                raise KeyError(f"Skill not found: {name}")
        self._notify_change()
        return {"ok": True, "name": name, "enabled": True}

    def soft_disable_skill(self, name: str) -> dict[str, Any]:
        """Mark skill soft_disabled so LLM stops recommending it without hard-disabling files."""
        with db_session(self.db_path) as conn:
            cur = conn.execute(
                "UPDATE skills_registry SET notes = 'soft_disabled' WHERE name = ?", (name,)
            )
            if cur.rowcount == 0:
                raise KeyError(f"Skill not found: {name}")
        self._notify_change()
        return {"ok": True, "name": name, "soft_disabled": True}

    def update_skill(
        self,
        name: str,
        source_path: str | Path,
        *,
        confirmed: bool = False,
        level3_approved: bool = False,
    ) -> dict[str, Any]:
        """Show manifest diff first, and reinstall from source_path when confirmed."""
        existing = self.get_skill(name)
        src = Path(source_path)
        new_manifest_raw = json.loads((src / "skill.json").read_text(encoding="utf-8"))
        new_manifest = self.validate_manifest(new_manifest_raw)
        if new_manifest["name"] != name:
            raise SkillValidationError(f"Source manifest name {new_manifest['name']!r} != {name!r}")

        before_lines = (
            json.dumps(existing["manifest"], indent=2, sort_keys=True).splitlines(keepends=True)
            if existing
            else []
        )
        after_lines = json.dumps(new_manifest, indent=2, sort_keys=True).splitlines(keepends=True)
        diff_text = "".join(
            difflib.unified_diff(before_lines, after_lines, fromfile="installed/skill.json", tofile="update/skill.json")
        )
        if not (confirmed or level3_approved):
            return {"ok": False, "requires_confirmation": True, "diff": diff_text}
        res = self.install_skill(src, confirmed=True)
        res["diff"] = diff_text
        return res

    def uninstall_skill(
        self,
        name: str,
        *,
        confirmed: bool = False,
        level3_approved: bool = False,
    ) -> dict[str, Any]:
        """Remove skill directory, DB metadata, affinity rows, tool registration, and log uninstall."""
        if not (confirmed or level3_approved):
            raise SkillPermissionError("Boss, skill uninstall ke liye confirmation zaroori hai.")
        existing = self.get_skill(name)
        if existing is None:
            raise KeyError(f"Skill not found: {name}")

        skill_dir = (self.skills_dir / name).resolve(strict=False)
        if skill_dir.exists() and skill_dir.is_relative_to(self.skills_dir) and not is_reparse_or_symlink(skill_dir):
            shutil.rmtree(skill_dir)

        with db_session(self.db_path) as conn:
            conn.execute("DELETE FROM skills_registry WHERE name = ?", (name,))
            conn.execute("DELETE FROM skill_affinity WHERE skill_name = ?", (name,))

        unregister_dynamic_tool_schema(f"skill__{name}")
        self._emit_ledger(
            "SKILL_UNINSTALLED",
            name,
            {"name": name, "version": existing["version"], "manifest_sha256": existing["manifest_sha256"]},
        )
        self._notify_change()
        return {"ok": True, "name": name, "uninstalled": True}

    def _get_affinity_map(self, task_type: str) -> dict[str, float]:
        with db_session(self.db_path) as conn:
            rows = conn.execute(
                "SELECT skill_name, score FROM skill_affinity WHERE task_type = ?",
                (task_type,),
            ).fetchall()
            return {str(r["skill_name"]): float(r["score"]) for r in rows}

    def match_tier1_fast_path(self, user_text: str) -> dict[str, Any] | None:
        """Tier 1 (~5 ms): match trigger_keywords for enabled level=1 skills only."""
        lower = (user_text or "").lower().strip()
        if not lower:
            return None
        for sk in self.list_skills(enabled_only=True):
            if int(sk["level"]) != 1 or sk["soft_disabled"]:
                continue
            keywords = [str(kw).lower().strip() for kw in sk["manifest"].get("trigger_keywords", []) if kw]
            for kw in keywords:
                if re.search(rf"(?<!\w){re.escape(kw)}(?!\w)", lower):
                    return {
                        "tier": 1,
                        "skill": sk["name"],
                        "keyword": kw,
                        "level": 1,
                        "badge": f"⚡ fast-path via skill: {sk['name']}",
                    }
        return None

    def match_tier2_schema(
        self,
        user_text: str,
        candidate_inputs: dict[str, Any] | None = None,
        *,
        task_type: str = "general",
    ) -> list[dict[str, Any]]:
        """Tier 2 (~20 ms): match input_schema & affinity to propose skills with recommendation tag."""
        lower = (user_text or "").lower()
        input_keys = set(candidate_inputs.keys()) if candidate_inputs else set()
        affinity = self._get_affinity_map(task_type)
        proposals: list[dict[str, Any]] = []

        for sk in self.list_skills(enabled_only=True):
            if sk["soft_disabled"]:
                continue
            manifest = sk["manifest"]
            schema = manifest.get("input_schema") or {}
            props = set((schema.get("properties") or {}).keys())
            req = set(schema.get("required") or [])
            keywords = [str(kw).lower().strip() for kw in manifest.get("trigger_keywords", []) if kw]

            schema_fit = bool(input_keys) and (req <= input_keys) and bool(props & input_keys)
            kw_hit = any(re.search(rf"(?<!\w){re.escape(kw)}(?!\w)", lower) for kw in keywords)
            if not schema_fit and not kw_hit:
                continue

            base_score = (2.0 if schema_fit else 0.0) + (1.0 if kw_hit else 0.0) + affinity.get(sk["name"], 0.0)
            proposals.append(
                {
                    "tier": 2,
                    "tag": "recommendation",
                    "skill": sk["name"],
                    "tool_name": f"skill__{sk['name']}",
                    "description": manifest["description"],
                    "score": round(base_score, 3),
                    "matched_fields": sorted(props & input_keys),
                }
            )
        proposals.sort(key=lambda item: item["score"], reverse=True)
        return proposals

    def get_tier3_tool_specs(self) -> list[dict[str, Any]]:
        """Tier 3: return enabled, recommendable skill definitions for tool_registry & prompts."""
        specs: list[dict[str, Any]] = []
        for sk in self.list_skills(enabled_only=True):
            if sk["soft_disabled"]:
                continue
            m = sk["manifest"]
            specs.append(
                {
                    "skill_name": sk["name"],
                    "tool_name": f"skill__{sk['name']}",
                    "description": m["description"],
                    "input_schema": m["input_schema"],
                    "level": int(sk["level"]),
                }
            )
        return specs

    async def execute_skill(
        self,
        name: str,
        inputs: dict[str, Any],
        *,
        task_id: str | None = None,
        task_type: str = "general",
        confirmed: bool = False,
        timeout_seconds: int = DEFAULT_SKILL_TIMEOUT_SECONDS,
    ) -> dict[str, Any]:
        """Run an installed skill in an isolated subprocess with sanitized env (no API keys)."""
        sk = self.get_skill(name)
        if sk is None:
            raise KeyError(f"Skill not found: {name}")
        if not sk["enabled"]:
            raise SkillPermissionError(f"Skill '{name}' abhi disabled hai.")

        level = int(sk["level"])
        if level >= 2 and not confirmed:
            raise SkillPermissionError(
                f"Boss, Level {level} skill '{name}' chalane ke liye explicit confirmation zaroori hai."
            )

        manifest = sk["manifest"]
        try:
            jsonschema.validate(instance=inputs, schema=manifest["input_schema"])
        except jsonschema.ValidationError as exc:
            raise SkillValidationError(f"Skill input validation failed: {exc.message}") from exc

        avail_ram = float(self._ram_mb_fn())
        min_ram = float(manifest.get("min_ram_mb", 64))
        if avail_ram < min_ram:
            raise SkillError(
                f"Insufficient RAM for skill '{name}': available {avail_ram:.0f} MB < min {min_ram:.0f} MB."
            )

        clamped_timeout = max(1, min(int(timeout_seconds), MAX_SKILL_TIMEOUT_SECONDS))
        skill_dir = Path(sk["path"]).resolve(strict=False)
        if not skill_dir.is_relative_to(self.skills_dir) or is_reparse_or_symlink(skill_dir):
            raise SkillValidationError(f"Unsafe skill directory blocked: {skill_dir}")

        tid = task_id or f"skill_{uuid.uuid4().hex[:10]}"
        input_hash = _sha256_text(json.dumps(inputs, sort_keys=True, ensure_ascii=False))
        logger.info("Using skill: %s v%s", name, sk["version"])

        exec_error: str | None = None
        output_data: Any = None
        exit_status = 1
        duration_ms = 0

        try:
            res = await asyncio.to_thread(
                self._run_subprocess_sync,
                manifest=manifest,
                skill_dir=skill_dir,
                inputs=inputs,
                task_id=tid,
                timeout_seconds=clamped_timeout,
            )
            exit_status = int(res["returncode"])
            duration_ms = int(res["duration_ms"])
            if exit_status != 0:
                exec_error = res["stderr"] or f"Non-zero exit status {exit_status}"
            else:
                output_data = res["output"]
                jsonschema.validate(instance=output_data, schema=manifest["output_schema"])
        except subprocess.TimeoutExpired:
            exec_error = f"Skill '{name}' timed out after {clamped_timeout}s"
        except jsonschema.ValidationError as exc:
            exec_error = f"Skill output failed output_schema: {exc.message}"
            exit_status = 1
        except Exception as exc:
            exec_error = str(exc) or type(exc).__name__

        now = datetime.now(timezone.utc).isoformat()
        ok = exec_error is None and exit_status == 0
        output_hash = _sha256_text(
            json.dumps(output_data, sort_keys=True, ensure_ascii=False) if ok else (exec_error or "")
        )

        with db_session(self.db_path) as conn:
            conn.execute(
                """
                UPDATE skills_registry
                SET last_used_at = ?,
                    use_count = use_count + 1,
                    success_count = success_count + ?,
                    failure_count = failure_count + ?
                WHERE name = ?
                """,
                (now, 1 if ok else 0, 0 if ok else 1, name),
            )
            conn.execute(
                """
                INSERT INTO skill_usage_log (
                    skill_name, task_id, invoked_at, input_hash, output_hash,
                    duration_ms, exit_status, error_summary
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    name,
                    tid,
                    now,
                    input_hash,
                    output_hash,
                    duration_ms,
                    exit_status,
                    redact_secrets(exec_error)[:240] if exec_error else None,
                ),
            )
            delta = 1.0 if ok else -0.5
            conn.execute(
                """
                INSERT INTO skill_affinity (task_type, skill_name, score)
                VALUES (?, ?, ?)
                ON CONFLICT(task_type, skill_name) DO UPDATE SET
                    score = MAX(0.0, skill_affinity.score + excluded.score)
                """,
                (task_type, name, max(0.0, delta)),
            )

        if ok:
            self._emit_ledger(
                "SKILL_EXECUTED",
                name,
                {
                    "task_id": tid,
                    "duration_ms": duration_ms,
                    "input_hash": input_hash,
                    "output_hash": output_hash,
                    "permissions": sk["permissions"],
                },
            )
            return {
                "ok": True,
                "skill": name,
                "version": sk["version"],
                "task_id": tid,
                "duration_ms": duration_ms,
                "result": output_data,
                "badge": f"⚡ skill: {name}",
            }

        self._emit_ledger(
            "SKILL_FAILED",
            name,
            {
                "task_id": tid,
                "exit_status": exit_status,
                "error_summary": redact_secrets(exec_error or "failed")[:200],
            },
        )
        return {
            "ok": False,
            "skill": name,
            "version": sk["version"],
            "task_id": tid,
            "exit_status": exit_status,
            "error": redact_secrets(exec_error or "Skill execution failed."),
        }
