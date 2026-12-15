"""Provider registry - the single place that knows which providers exist.

Before this module, provider knowledge was spread over 9 hardcoded locations
(`brain.py:38`, `brain.py:116-128`, `budget.py:16`, `key_manager.py:21,28,57,109`,
`routes.py:844`). Adding a provider meant editing all of them. Now it means editing
`config/providers.json`.

Wiring status: this module is complete and tested, but `brain.py` keeps its old adapter
path until Phase 0.6 flips `features.provider_registry` on. Registry values therefore do
not change live behaviour yet - by design, so the switch is one commit and one flag.

What a provider needs to be usable in a chain:
    - type in {"gemini", "openai_compat"}
    - openai_compat also needs an http(s) base_url
    - at least one model id   (an empty list means "not configured yet", not "use a guess")

Model ids are never invented here. They come from `config/providers.json`, which is written
by `scripts/verify_models.py --write` from a live `/models` response.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from backend.ai.adapters import (
    GeminiAdapter,
    OpenAICompatHttpxAdapter,
    ProviderAdapter,
)
from backend.recovery.logger import get_logger
from config.config_manager import SHADOW_ROOT

logger = get_logger("shadow.registry")

PROVIDERS_PATH: Path = SHADOW_ROOT / "config" / "providers.json"
MODELS_PATH: Path = SHADOW_ROOT / "config" / "models.json"
KEYRING_SERVICE = "SHADOW_API_KEYS"

SUPPORTED_TYPES = ("gemini", "openai_compat")
DEFAULT_CHAIN_POLICY = "quality"
DEFAULT_CONTEXT_TOKENS = 128_000
DEFAULT_TIMEOUT_S = 60.0


class RegistryError(RuntimeError):
    """config/providers.json is structurally wrong. Fail loudly, never silently."""


@dataclass(frozen=True)
class ProviderSpec:
    """One provider entry, normalised. Immutable so a chain cannot drift mid-request."""

    id: str
    type: str
    display_name: str = ""
    base_url: str = ""
    env_key: str = ""
    models: tuple[str, ...] = ()
    enabled: bool = True
    verified: bool = False
    note: str = ""
    extra_headers: dict[str, str] = field(default_factory=dict)
    timeout_s: float = DEFAULT_TIMEOUT_S

    @property
    def usable(self) -> bool:
        """Enabled, typed correctly, and has somewhere to send the request."""
        if not self.enabled or self.type not in SUPPORTED_TYPES:
            return False
        if not self.models:
            return False
        if self.type == "openai_compat" and not self.base_url:
            return False
        return True

    @property
    def primary_model(self) -> str:
        return self.models[0] if self.models else ""

    @classmethod
    def from_dict(cls, provider_id: str, raw: Any) -> "ProviderSpec":
        if not isinstance(raw, dict):
            raise RegistryError(f"provider {provider_id!r} must be a JSON object")

        ptype = str(raw.get("type", "")).strip()
        if ptype not in SUPPORTED_TYPES:
            raise RegistryError(
                f"provider {provider_id!r} has unsupported type {ptype!r}; "
                f"expected one of {', '.join(SUPPORTED_TYPES)}"
            )

        base_url = str(raw.get("base_url", "")).strip()
        if ptype == "openai_compat":
            if not base_url:
                raise RegistryError(f"provider {provider_id!r} needs base_url")
            if not base_url.startswith(("https://", "http://")):
                raise RegistryError(
                    f"provider {provider_id!r} base_url must start with https:// or http://"
                )

        raw_models = raw.get("models", [])
        if not isinstance(raw_models, list):
            raise RegistryError(f"provider {provider_id!r} models must be a list")
        models: list[str] = []
        for item in raw_models:
            name = str(item).strip()
            if name and name not in models:
                models.append(name)

        headers = raw.get("extra_headers") or {}
        if not isinstance(headers, dict):
            raise RegistryError(f"provider {provider_id!r} extra_headers must be an object")

        try:
            timeout_s = float(raw.get("timeout_s", DEFAULT_TIMEOUT_S))
        except (TypeError, ValueError):
            raise RegistryError(f"provider {provider_id!r} timeout_s must be a number") from None
        if timeout_s <= 0:
            raise RegistryError(f"provider {provider_id!r} timeout_s must be positive")

        return cls(
            id=provider_id,
            type=ptype,
            display_name=str(raw.get("display_name", provider_id)),
            base_url=base_url.rstrip("/"),
            env_key=str(raw.get("env_key", f"{provider_id.upper()}_API_KEY")),
            models=tuple(models),
            enabled=bool(raw.get("enabled", True)),
            verified=raw.get("verified") is True,
            note=str(raw.get("note", "")),
            extra_headers={str(k): str(v) for k, v in headers.items()},
            timeout_s=timeout_s,
        )


def default_key_resolver(provider: str, env_key: str) -> str:
    """env var first, then Windows Credential Manager.

    Interim: Phase 0.5 replaces this with the multi-key pool. It deliberately does not
    reuse `KeyManager` yet, because that class rejects unknown providers
    (`key_manager.py:109`) and would need a half-finished rewrite to serve the registry.
    """
    from_env = os.environ.get(env_key, "").strip() if env_key else ""
    if from_env:
        return from_env
    try:
        import keyring

        return (keyring.get_password(KEYRING_SERVICE, f"{provider}_api_key") or "").strip()
    except Exception:  # noqa: BLE001 - missing keyring is not a fatal condition
        return ""


def _load_model_profiles(path: Path) -> dict[str, Any]:
    """Optional config/models.json. Missing file just means "no context data yet"."""
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("models.json unreadable (%s) - using defaults", type(exc).__name__)
        return {}
    models = raw.get("models") if isinstance(raw, dict) else None
    return models if isinstance(models, dict) else {}


class ProviderRegistry:
    """Loads providers.json and turns it into adapters and an ordered chain."""

    def __init__(
        self,
        providers: dict[str, ProviderSpec],
        chains: dict[str, list[str]],
        chain_policy: str = DEFAULT_CHAIN_POLICY,
        key_resolver: Callable[[str, str], str] | None = None,
        model_profiles: dict[str, Any] | None = None,
        source_path: Path | None = None,
    ) -> None:
        if not providers:
            raise RegistryError("providers.json defines zero providers")
        for policy, ids in chains.items():
            for pid in ids:
                if pid not in providers:
                    raise RegistryError(
                        f"chain {policy!r} references unknown provider {pid!r}"
                    )
        if chain_policy not in chains:
            logger.warning(
                "chain_policy %r missing from chains - falling back to %r",
                chain_policy,
                next(iter(chains)),
            )
            chain_policy = next(iter(chains))

        self.providers = dict(providers)
        self.chains = {name: list(ids) for name, ids in chains.items()}
        self.chain_policy = chain_policy
        self.key_resolver = key_resolver or default_key_resolver
        self.model_profiles = model_profiles or {}
        self.source_path = source_path

    @classmethod
    def load(
        cls,
        path: Path | None = None,
        models_path: Path | None = None,
        key_resolver: Callable[[str, str], str] | None = None,
    ) -> "ProviderRegistry":
        target = Path(path) if path else PROVIDERS_PATH
        if not target.exists():
            raise RegistryError(f"providers.json not found at {target}")
        try:
            raw = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise RegistryError(f"providers.json unreadable: {type(exc).__name__}") from exc
        if not isinstance(raw, dict):
            raise RegistryError("providers.json must be a JSON object")

        raw_providers = raw.get("providers")
        if not isinstance(raw_providers, dict) or not raw_providers:
            raise RegistryError("providers.json has no providers object")

        specs: dict[str, ProviderSpec] = {}
        for pid, payload in raw_providers.items():
            if not isinstance(pid, str) or not pid.strip():
                raise RegistryError("provider ids must be non-empty strings")
            specs[pid.strip()] = ProviderSpec.from_dict(pid.strip(), payload)

        raw_chains = raw.get("chains")
        if not isinstance(raw_chains, dict) or not raw_chains:
            # One implicit chain in file order beats refusing to start.
            raw_chains = {DEFAULT_CHAIN_POLICY: list(specs)}
        chains = {
            str(name): [str(pid) for pid in ids]
            for name, ids in raw_chains.items()
            if isinstance(ids, list)
        }
        if not chains:
            raise RegistryError("providers.json chains must map name -> list of provider ids")

        policy = str(raw.get("chain_policy", DEFAULT_CHAIN_POLICY))
        profiles = _load_model_profiles(Path(models_path) if models_path else MODELS_PATH)
        return cls(
            providers=specs,
            chains=chains,
            chain_policy=policy,
            key_resolver=key_resolver,
            model_profiles=profiles,
            source_path=target,
        )

    # ------------------------------------------------------------------ queries

    def chain(self, policy: str | None = None) -> list[str]:
        """Ordered provider ids for a policy, unusable providers removed."""
        name = policy or self.chain_policy
        ids = self.chains.get(name)
        if ids is None:
            logger.warning("unknown chain policy %r - using %r", name, self.chain_policy)
            ids = self.chains[self.chain_policy]
        ordered: list[str] = []
        for pid in ids:
            spec = self.providers.get(pid)
            if spec is None or not spec.usable:
                continue
            if pid not in ordered:
                ordered.append(pid)
        return ordered

    def context_window(self, provider_id: str, model: str | None = None) -> int:
        """Context size for a model, from models.json when known."""
        spec = self.providers.get(provider_id)
        chosen = model or (spec.primary_model if spec else "")
        profile = self.model_profiles.get(chosen) if chosen else None
        if isinstance(profile, dict):
            try:
                value = int(profile.get("context_window", 0))
            except (TypeError, ValueError):
                value = 0
            if value > 0:
                return value
        return DEFAULT_CONTEXT_TOKENS

    def status(self) -> list[dict[str, Any]]:
        """Machine-readable view for /api/ai/status and the CLI. Never includes a key."""
        active = set(self.chain())
        rows: list[dict[str, Any]] = []
        for pid, spec in self.providers.items():
            key = self.key_resolver(pid, spec.env_key)
            rows.append(
                {
                    "id": pid,
                    "type": spec.type,
                    "display_name": spec.display_name,
                    "usable": spec.usable,
                    "in_chain": pid in active,
                    "has_key": bool(key),
                    "models": list(spec.models),
                    "verified": spec.verified,
                    "note": spec.note,
                }
            )
        return rows

    # ----------------------------------------------------------------- adapters

    def build_adapters(self) -> dict[str, ProviderAdapter]:
        """One adapter per usable provider. Unusable ones are skipped, not faked."""
        adapters: dict[str, ProviderAdapter] = {}
        for pid, spec in self.providers.items():
            if not spec.usable:
                logger.warning(
                    "provider %r skipped: %s",
                    pid,
                    "no models configured" if not spec.models else "disabled or incomplete",
                )
                continue
            key = self.key_resolver(pid, spec.env_key)
            if not key:
                logger.warning("provider %r has no key - adapter built but inert", pid)
            if spec.extra_headers:
                logger.info(
                    "provider %r declares extra_headers; adapters send them from Phase 0.6",
                    pid,
                )

            if spec.type == "gemini":
                adapters[pid] = GeminiAdapter(
                    api_key=key,
                    primary_model=spec.models[0],
                    fallback_model=spec.models[1] if len(spec.models) > 1 else spec.models[0],
                    timeout_s=spec.timeout_s,
                )
            else:
                adapters[pid] = OpenAICompatHttpxAdapter(
                    name=pid,
                    base_url=spec.base_url,
                    api_key=key,
                    default_model=spec.models[0],
                    context_tokens=self.context_window(pid),
                    timeout_s=spec.timeout_s,
                )
        return adapters


def main() -> int:
    """`python -m backend.ai.registry` - print the resolved state, no keys."""
    try:
        registry = ProviderRegistry.load()
    except RegistryError as exc:
        print(f"[fatal] {exc}")
        return 2
    print(f"providers.json: {registry.source_path}")
    print(f"chain policy  : {registry.chain_policy}")
    print(f"active chain  : {' -> '.join(registry.chain()) or '(empty)'}")
    print()
    print(f"{'provider':<12} {'type':<14} {'usable':<7} {'key':<5} {'chain':<6} models")
    print("-" * 88)
    for row in registry.status():
        models = ", ".join(row["models"]) or "(none configured)"
        print(
            f"{row['id']:<12} {row['type']:<14} "
            f"{str(row['usable']):<7} {str(row['has_key']):<5} "
            f"{str(row['in_chain']):<6} {models}"
        )
    if not registry.chain():
        print("\n[warning] active chain is empty - every provider is missing models or disabled")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
