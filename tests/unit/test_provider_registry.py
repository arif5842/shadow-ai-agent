"""Provider registry tests: config validation, chain order, adapter shape, key handling.

Nothing here talks to the network. Key resolution is injected so a test never needs a
real credential.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from backend.ai.adapters import GeminiAdapter, OpenAICompatHttpxAdapter
from backend.ai.registry import (
    PROVIDERS_PATH,
    ProviderRegistry,
    ProviderSpec,
    RegistryError,
    default_key_resolver,
)


def _write(tmp_path: Path, payload: object) -> Path:
    target = tmp_path / "providers.json"
    target.write_text(json.dumps(payload), encoding="utf-8")
    return target


def _minimal(models: list[str] | None = None) -> dict[str, object]:
    return {
        "version": 1,
        "chain_policy": "quality",
        "chains": {"quality": ["demo"]},
        "providers": {
            "demo": {
                "type": "openai_compat",
                "base_url": "https://api.example.test/v1",
                "env_key": "DEMO_API_KEY",
                "models": ["demo/fast"] if models is None else models,
            }
        },
    }


def _key(_provider: str, _env_key: str) -> str:
    return "test-key-not-real"


# --------------------------------------------------------------- shipped config


def test_shipped_providers_json_loads_and_excludes_ollama() -> None:
    registry = ProviderRegistry.load(key_resolver=_key)
    assert PROVIDERS_PATH.exists()
    assert "ollama" not in registry.providers, "D7: local Ollama must stay out of the registry"
    assert set(registry.providers) == {"gemini", "nvidia", "groq", "openrouter", "agentrouter"}


def test_shipped_chain_skips_providers_without_models() -> None:
    registry = ProviderRegistry.load(key_resolver=_key)
    # openrouter + agentrouter ship with models: [] on purpose - no invented model ids.
    assert registry.chain() == ["gemini", "nvidia", "groq"]
    assert registry.providers["openrouter"].usable is False
    assert registry.providers["agentrouter"].usable is False


def test_free_policy_keeps_declared_order() -> None:
    registry = ProviderRegistry.load(key_resolver=_key)
    assert registry.chain("free") == ["gemini"]


def test_unknown_policy_falls_back_to_configured_policy() -> None:
    registry = ProviderRegistry.load(key_resolver=_key)
    assert registry.chain("no_such_policy") == registry.chain()


def test_nvidia_models_are_marked_verified() -> None:
    registry = ProviderRegistry.load(key_resolver=_key)
    assert registry.providers["nvidia"].verified is True
    assert registry.providers["gemini"].verified is False


# ------------------------------------------------------------------ validation


def test_unknown_provider_type_is_rejected(tmp_path: Path) -> None:
    payload = _minimal()
    payload["providers"]["demo"]["type"] = "carrier_pigeon"  # type: ignore[index]
    with pytest.raises(RegistryError, match="unsupported type"):
        ProviderRegistry.load(_write(tmp_path, payload), key_resolver=_key)


def test_openai_compat_without_base_url_is_rejected(tmp_path: Path) -> None:
    payload = _minimal()
    del payload["providers"]["demo"]["base_url"]  # type: ignore[index]
    with pytest.raises(RegistryError, match="needs base_url"):
        ProviderRegistry.load(_write(tmp_path, payload), key_resolver=_key)


def test_non_http_base_url_is_rejected(tmp_path: Path) -> None:
    payload = _minimal()
    payload["providers"]["demo"]["base_url"] = "file:///c:/secrets"  # type: ignore[index]
    with pytest.raises(RegistryError, match="must start with https"):
        ProviderRegistry.load(_write(tmp_path, payload), key_resolver=_key)


def test_chain_referencing_unknown_provider_is_rejected(tmp_path: Path) -> None:
    payload = _minimal()
    payload["chains"] = {"quality": ["demo", "ghost"]}  # type: ignore[index]
    with pytest.raises(RegistryError, match="unknown provider"):
        ProviderRegistry.load(_write(tmp_path, payload), key_resolver=_key)


def test_zero_providers_is_rejected(tmp_path: Path) -> None:
    payload = _minimal()
    payload["providers"] = {}  # type: ignore[index]
    with pytest.raises(RegistryError, match="no providers"):
        ProviderRegistry.load(_write(tmp_path, payload), key_resolver=_key)


def test_missing_file_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(RegistryError, match="not found"):
        ProviderRegistry.load(tmp_path / "absent.json")


def test_models_are_stripped_deduplicated_and_tuple_frozen() -> None:
    spec = ProviderSpec.from_dict(
        "demo",
        {
            "type": "openai_compat",
            "base_url": "https://api.example.test/v1",
            "models": [" a/one ", "a/one", "", "b/two"],
        },
    )
    assert spec.models == ("a/one", "b/two")
    assert spec.primary_model == "a/one"


def test_empty_models_means_not_configured() -> None:
    spec = ProviderSpec.from_dict(
        "demo",
        {"type": "openai_compat", "base_url": "https://api.example.test/v1", "models": []},
    )
    assert spec.usable is False


def test_disabled_provider_leaves_the_chain() -> None:
    spec = ProviderSpec.from_dict(
        "demo",
        {
            "type": "openai_compat",
            "base_url": "https://api.example.test/v1",
            "models": ["demo/fast"],
            "enabled": False,
        },
    )
    registry = ProviderRegistry(
        providers={"demo": spec}, chains={"quality": ["demo"]}, key_resolver=_key
    )
    assert registry.chain() == []


# -------------------------------------------------------------------- adapters


def test_build_adapters_uses_declared_model_ids(tmp_path: Path) -> None:
    payload = {
        "chain_policy": "quality",
        "chains": {"quality": ["gem", "demo"]},
        "providers": {
            "gem": {
                "type": "gemini",
                "models": ["gem/primary", "gem/fallback"],
                "env_key": "GEMINI_API_KEY",
            },
            "demo": {
                "type": "openai_compat",
                "base_url": "https://api.example.test/v1",
                "models": ["demo/fast"],
            },
        },
    }
    registry = ProviderRegistry.load(_write(tmp_path, payload), key_resolver=_key)
    adapters = registry.build_adapters()

    gem = adapters["gem"]
    assert isinstance(gem, GeminiAdapter)
    assert gem.primary_model == "gem/primary"
    assert gem.fallback_model == "gem/fallback"

    demo = adapters["demo"]
    assert isinstance(demo, OpenAICompatHttpxAdapter)
    assert demo.name == "demo"
    assert demo.base_url == "https://api.example.test/v1"
    assert demo.default_model == "demo/fast"


def test_single_gemini_model_becomes_its_own_fallback(tmp_path: Path) -> None:
    payload = {
        "chains": {"quality": ["gem"]},
        "providers": {"gem": {"type": "gemini", "models": ["gem/only"]}},
    }
    registry = ProviderRegistry.load(_write(tmp_path, payload), key_resolver=_key)
    gem = registry.build_adapters()["gem"]
    assert isinstance(gem, GeminiAdapter)
    assert gem.primary_model == gem.fallback_model == "gem/only"


def test_unconfigured_provider_gets_no_adapter(tmp_path: Path) -> None:
    registry = ProviderRegistry.load(_write(tmp_path, _minimal(models=[])), key_resolver=_key)
    assert registry.build_adapters() == {}


def test_adapter_without_key_is_inert(tmp_path: Path) -> None:
    registry = ProviderRegistry.load(
        _write(tmp_path, _minimal()), key_resolver=lambda _p, _e: ""
    )
    adapter = registry.build_adapters()["demo"]
    assert asyncio.run(adapter.health_check()) is False


def test_adapter_with_key_reports_healthy(tmp_path: Path) -> None:
    registry = ProviderRegistry.load(_write(tmp_path, _minimal()), key_resolver=_key)
    adapter = registry.build_adapters()["demo"]
    assert asyncio.run(adapter.health_check()) is True


# ------------------------------------------------------------- models + status


def test_context_window_reads_models_json(tmp_path: Path) -> None:
    models_path = tmp_path / "models.json"
    models_path.write_text(
        json.dumps({"models": {"demo/fast": {"context_window": 9999}}}), encoding="utf-8"
    )
    registry = ProviderRegistry.load(
        _write(tmp_path, _minimal()),
        models_path=models_path,
        key_resolver=_key,
    )
    assert registry.context_window("demo") == 9999
    assert registry.context_window("demo", "unknown/model") == 128_000


def test_context_window_tolerates_corrupt_models_json(tmp_path: Path) -> None:
    models_path = tmp_path / "models.json"
    models_path.write_text("{broken", encoding="utf-8")
    registry = ProviderRegistry.load(
        _write(tmp_path, _minimal()),
        models_path=models_path,
        key_resolver=_key,
    )
    assert registry.context_window("demo") == 128_000


def test_status_never_leaks_a_key_value(tmp_path: Path) -> None:
    secret = "sk-should-never-appear"
    registry = ProviderRegistry.load(
        _write(tmp_path, _minimal()), key_resolver=lambda _p, _e: secret
    )
    dumped = json.dumps(registry.status())
    assert secret not in dumped
    assert '"has_key": true' in dumped


def test_extra_headers_do_not_break_adapter_build(tmp_path: Path) -> None:
    payload = _minimal()
    payload["providers"]["demo"]["extra_headers"] = {  # type: ignore[index]
        "HTTP-Referer": "http://127.0.0.1:8765"
    }
    registry = ProviderRegistry.load(_write(tmp_path, payload), key_resolver=_key)
    adapter = registry.build_adapters()["demo"]
    assert adapter.base_url == "https://api.example.test/v1"


def test_default_key_resolver_prefers_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEMO_API_KEY", "from-env")
    assert default_key_resolver("demo", "DEMO_API_KEY") == "from-env"


def test_default_key_resolver_returns_empty_for_unknown_provider() -> None:
    assert default_key_resolver("no_such_provider_xyz", "NO_SUCH_KEY_XYZ") == ""
