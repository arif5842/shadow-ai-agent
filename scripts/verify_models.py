"""Verify which models each configured provider actually serves, right now.

Phase 0 helper (plan ref: `scripts/verify_models.py`). Purpose: stop hardcoding model
IDs that nobody has verified. Every model name the app uses must come from a live
`/models` response, not from a guess.

Usage:
    python scripts/verify_models.py                     # probe every provider it can find a key for
    python scripts/verify_models.py --provider gemini    # one provider
    python scripts/verify_models.py --probe              # + one tiny chat call per picked model
    python scripts/verify_models.py --json               # print a config/models.json snippet
    python scripts/verify_models.py --write              # merge verified models into config/models.json
    python scripts/verify_models.py --key <KEY>          # use this key instead of the stored one

Key resolution order (first hit wins):
    1. --key
    2. environment variable named in providers.json / builtin default
    3. Windows Credential Manager (service SHADOW_API_KEYS, user "<provider>_api_key")
    4. config/../.env  (KEY=VALUE lines)

Security: the key is never printed and never logged. Only a length and a 4-char prefix.

Exit codes:
    0  at least one provider verified
    1  providers found but all failed
    2  no key found for any provider
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

SHADOW_ROOT = Path(__file__).resolve().parents[1]
KEYRING_SERVICE = "SHADOW_API_KEYS"
PROVIDERS_PATH = SHADOW_ROOT / "config" / "providers.json"
MODELS_PATH = SHADOW_ROOT / "config" / "models.json"
ENV_PATH = SHADOW_ROOT / ".env"

# Fallback registry. Mirrors the plan's config/providers.json so this script is useful
# before that file exists.
BUILTIN_PROVIDERS: dict[str, dict[str, Any]] = {
    "gemini": {
        "type": "gemini",
        "base_url": "https://generativelanguage.googleapis.com/v1beta",
        "env_key": "GEMINI_API_KEY",
    },
    "nvidia": {
        "type": "openai_compat",
        "base_url": "https://integrate.api.nvidia.com/v1",
        "env_key": "NVIDIA_API_KEY",
    },
    "groq": {
        "type": "openai_compat",
        "base_url": "https://api.groq.com/openai/v1",
        "env_key": "GROQ_API_KEY",
    },
    "openrouter": {
        "type": "openai_compat",
        "base_url": "https://openrouter.ai/api/v1",
        "env_key": "OPENROUTER_API_KEY",
    },
    "agentrouter": {
        "type": "openai_compat",
        "base_url": "https://agent-router.net/aggregate/openai/v1",
        "env_key": "AGENTROUTER_API_KEY",
    },
}

# Substrings that mark a model as not-chat (embeddings, speech, moderation, rerankers).
NON_CHAT_MARKERS = (
    "embedding",
    "embed",
    "aqa",
    "rerank",
    "moderation",
    "whisper",
    "tts",
    "transcribe",
    "guard",
    "image",
    "dall-e",
    "stable-diffusion",
    "sdxl",
    "flux",
)


def load_providers() -> dict[str, dict[str, Any]]:
    """providers.json if present, else the builtin fallback."""
    if PROVIDERS_PATH.exists():
        try:
            raw = json.loads(PROVIDERS_PATH.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            print(f"[warn] {PROVIDERS_PATH.name} unreadable ({type(exc).__name__}), using builtins")
            return dict(BUILTIN_PROVIDERS)
        found = raw.get("providers")
        if isinstance(found, dict) and found:
            merged: dict[str, dict[str, Any]] = {}
            for pid, cfg in found.items():
                base = dict(BUILTIN_PROVIDERS.get(pid, {}))
                base.update(cfg or {})
                merged[pid] = base
            return merged
    return dict(BUILTIN_PROVIDERS)


def read_dotenv_key(env_key: str) -> str:
    """Last non-empty value wins, matching dotenv override behaviour."""
    if not ENV_PATH.exists():
        return ""
    value = ""
    try:
        for line in ENV_PATH.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            name, _, val = line.partition("=")
            if name.strip() == env_key:
                value = val.strip().strip('"').strip("'")
    except OSError:
        return ""
    return value


def read_credential(provider: str) -> str:
    try:
        import keyring

        val = keyring.get_password(KEYRING_SERVICE, f"{provider}_api_key")
        return (val or "").strip()
    except Exception:  # noqa: BLE001 - keyring missing/locked is not fatal
        return ""


def resolve_key(provider: str, cfg: dict[str, Any], explicit: str) -> tuple[str, str]:
    """Return (key, source) - source is for the report only, never the key itself."""
    if explicit.strip():
        return explicit.strip(), "cli"
    env_key = str(cfg.get("env_key") or f"{provider.upper()}_API_KEY")
    from_env = os.environ.get(env_key, "").strip()
    if from_env:
        return from_env, f"env:{env_key}"
    from_cred = read_credential(provider)
    if from_cred:
        return from_cred, "credential-manager"
    from_file = read_dotenv_key(env_key)
    if from_file:
        return from_file, ".env"
    return "", "missing"


def mask(key: str) -> str:
    if len(key) <= 8:
        return f"len={len(key)}"
    return f"len={len(key)} prefix={key[:4]}..."


def is_chat_model(name: str) -> bool:
    low = name.lower()
    return not any(marker in low for marker in NON_CHAT_MARKERS)


def http_json(url: str, headers: dict[str, str], timeout: int = 30) -> tuple[int, Any]:
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", "replace")[:600]
        except Exception:  # noqa: BLE001
            pass
        return exc.code, {"_raw": body}
    except Exception as exc:  # noqa: BLE001 - network/DNS/TLS
        return 0, {"_raw": f"{type(exc).__name__}: {exc}"}


def error_hint(status: int, payload: Any) -> str:
    raw = ""
    if isinstance(payload, dict):
        raw = str(payload.get("_raw") or payload.get("error") or "")[:300]
    low = raw.lower()
    if status == 401 or "unauthenticated" in low or "api key not valid" in low:
        return "key rejected by provider - reissue it"
    if status == 403:
        return "key valid but not allowed (quota/project/region)"
    if status == 404:
        return "endpoint not found - check base_url"
    if status == 429:
        return "rate limited right now, key may still be fine"
    if status == 0:
        return "network error - no response"
    return raw[:160].replace("\n", " ") or "unexpected response"


def list_gemini(base_url: str, key: str) -> tuple[int, list[dict[str, Any]], Any]:
    url = f"{base_url}/models?key={urllib.parse.quote(key)}&pageSize=200"
    status, payload = http_json(url, {"Accept": "application/json"})
    models: list[dict[str, Any]] = []
    if status == 200 and isinstance(payload, dict):
        for item in payload.get("models", []):
            name = str(item.get("name", "")).replace("models/", "")
            if not name or not is_chat_model(name):
                continue
            actions = item.get("supportedGenerationMethods") or []
            if actions and "generateContent" not in actions:
                continue
            models.append(
                {
                    "id": name,
                    "context_window": int(item.get("inputTokenLimit") or 8192),
                    "max_output": int(item.get("outputTokenLimit") or 2048),
                    "supports_tools": "generateContent" in actions,
                }
            )
    return status, models, payload


def list_openai_compat(base_url: str, key: str, cfg: dict[str, Any]) -> tuple[int, list[dict[str, Any]], Any]:
    url = f"{base_url.rstrip('/')}/models"
    headers = {"Authorization": f"Bearer {key}", "Accept": "application/json"}
    headers.update({str(k): str(v) for k, v in (cfg.get("extra_headers") or {}).items()})
    status, payload = http_json(url, headers)
    models: list[dict[str, Any]] = []
    if status == 200 and isinstance(payload, dict):
        for item in payload.get("data", []):
            name = str(item.get("id", ""))
            if not name or not is_chat_model(name):
                continue
            models.append(
                {
                    "id": name,
                    "context_window": int(item.get("context_length") or 0) or 0,
                    "max_output": 0,
                    "supports_tools": True,
                }
            )
    return status, models, payload


def probe_one(provider_type: str, base_url: str, model: str, key: str, cfg: dict[str, Any]) -> tuple[bool, str]:
    """One minimal generation call. Confirms the account can actually spend on this model."""
    base = base_url.rstrip("/")
    body = {"contents": [{"parts": [{"text": "Reply with the single word OK."}]}],
            "generationConfig": {"maxOutputTokens": 16}} if provider_type == "gemini" else {
        "model": model,
        "messages": [{"role": "user", "content": "Reply with the single word OK."}],
        "max_tokens": 16,
        "temperature": 0,
    }
    if provider_type == "gemini":
        url = f"{base}/models/{urllib.parse.quote(model)}:generateContent?key={urllib.parse.quote(key)}"
        headers = {"Content-Type": "application/json"}
    else:
        url = f"{base}/chat/completions"
        headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
        headers.update({str(k): str(v) for k, v in (cfg.get("extra_headers") or {}).items()})
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            payload = json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        raw = ""
        try:
            raw = exc.read().decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            pass
        return False, f"HTTP {exc.code}: {raw[:160].replace(chr(10), ' ')}"
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"
    if provider_type == "gemini":
        try:
            text = payload["candidates"][0]["content"]["parts"][0]["text"]
        except (KeyError, IndexError, TypeError):
            text = json.dumps(payload)[:80]
    else:
        try:
            text = payload["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            text = json.dumps(payload)[:80]
    return True, str(text).strip()[:40]


def bucket(name: str) -> str:
    low = name.lower()
    if "pro" in low:
        return "expensive"
    if "lite" in low or "mini" in low or "small" in low or "nano" in low:
        return "cheap"
    if "flash" in low or "turbo" in low or "instant" in low:
        return "balanced"
    return "other"


def verify(provider: str, cfg: dict[str, Any], explicit_key: str) -> dict[str, Any]:
    key, source = resolve_key(provider, cfg, explicit_key)
    result: dict[str, Any] = {
        "provider": provider,
        "type": cfg.get("type", "openai_compat"),
        "key_source": source,
        "key_mask": mask(key) if key else "-",
        "status": 0,
        "models": [],
        "hint": "",
    }
    if not key:
        result["hint"] = "no key found (env / Credential Manager / .env)"
        return result

    base_url = str(cfg.get("base_url") or "")
    if not base_url:
        result["hint"] = "no base_url configured"
        return result

    if result["type"] == "gemini":
        status, models, payload = list_gemini(base_url, key)
    else:
        status, models, payload = list_openai_compat(base_url, key, cfg)

    result["status"] = status
    result["models"] = sorted(models, key=lambda m: (bucket(m["id"]), m["id"]))
    if status != 200:
        result["hint"] = error_hint(status, payload)
    return result


def models_json_snippet(results: list[dict[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for res in results:
        for m in res["models"]:
            ctx = m["context_window"] or 8192
            out[m["id"]] = {
                "provider": res["provider"],
                "context_window": ctx,
                "supports_tools": bool(m["supports_tools"]),
                "supports_vision": res["provider"] == "gemini",
                "max_output": m["max_output"] or 2048,
                "json_reliability": "high" if bucket(m["id"]) != "cheap" else "medium",
            }
    return out


def write_models(snippet: dict[str, Any]) -> None:
    """Merge into config/models.json. Never deletes an existing entry."""
    current: dict[str, Any] = {}
    if MODELS_PATH.exists():
        try:
            current = json.loads(MODELS_PATH.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            current = {}
    current.setdefault("defaults", {
        "context_window": 8192,
        "supports_tools": False,
        "supports_vision": False,
        "max_output": 2048,
        "json_reliability": "low",
    })
    models = current.setdefault("models", {})
    added = 0
    for name, profile in snippet.items():
        if name not in models:
            models[name] = profile
            added += 1
    MODELS_PATH.write_text(json.dumps(current, indent=2) + "\n", encoding="utf-8")
    print(f"\n[write] {MODELS_PATH.relative_to(SHADOW_ROOT)}: +{added} model(s), {len(models)} total")


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify live model availability per provider.")
    parser.add_argument("--provider", default="", help="single provider id (default: all with keys)")
    parser.add_argument("--key", default="", help="use this key instead of the stored one")
    parser.add_argument("--json", action="store_true", help="print a config/models.json snippet")
    parser.add_argument("--write", action="store_true", help="merge verified models into config/models.json")
    parser.add_argument("--probe", action="store_true", help="one tiny generation call for the top pick")
    args = parser.parse_args()

    providers = load_providers()
    if args.provider:
        if args.provider not in providers:
            print(f"unknown provider {args.provider!r}. known: {', '.join(sorted(providers))}")
            return 2
        targets = {args.provider: providers[args.provider]}
    else:
        targets = providers

    results: list[dict[str, Any]] = []
    for pid in sorted(targets):
        res = verify(pid, targets[pid], args.key)
        results.append(res)
        state = "OK" if res["status"] == 200 else "FAIL"
        print(f"\n=== {pid} [{state}] key={res['key_mask']} via {res['key_source']}")
        if res["status"] == 200:
            if not res["models"]:
                print("    (no chat models returned)")
            for m in res["models"]:
                ctx = m["context_window"] or "?"
                print(f"    {bucket(m['id']):<10} {m['id']:<48} ctx={ctx}")
        else:
            print(f"    status={res['status']}  {res['hint']}")

    verified = [r for r in results if r["status"] == 200 and r["models"]]
    findings = [r for r in results if r["status"] == 200 and r["models"]]
    if findings:
        print("\n--- recommended starting picks ---")
        picks: dict[str, str] = {}
        for res in findings:
            by_bucket = {"balanced": [], "cheap": [], "other": [], "expensive": []}
            for m in res["models"]:
                by_bucket[bucket(m["id"])].append(m["id"])
            primary = (by_bucket["balanced"] or by_bucket["other"] or [None])[0]
            cheap = (by_bucket["cheap"] or [None])[0]
            if primary:
                picks[res["provider"]] = primary
            print(f"  {res['provider']:<12} primary={primary}  fallback={cheap}")

    if args.probe and picks:
        print("\n--- probe (one minimal generation call each) ---")
        for pid, model in picks.items():
            cfg = targets[pid]
            key, _ = resolve_key(pid, cfg, args.key)
            ok, detail = probe_one(cfg.get("type", "openai_compat"), str(cfg.get("base_url") or ""), model, key, cfg)
            print(f"  {'OK  ' if ok else 'FAIL'} {pid:<12} {model:<44} -> {detail}")

    if args.json or args.write:
        snippet = models_json_snippet(verified)
        if args.json:
            print("\n// config/models.json -> models")
            print(json.dumps(snippet, indent=2))
        if args.write and snippet:
            write_models(snippet)

    if verified:
        return 0
    if any(r["key_source"] != "missing" for r in results):
        return 1
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
