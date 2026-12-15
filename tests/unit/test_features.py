"""Feature flag tests: a phase can only be enabled by literal `true`, and a broken
features.json must never accidentally turn anything on."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from backend import features


def _write(path: Path, payload: object) -> Path:
    target = path / "features.json"
    target.write_text(json.dumps(payload), encoding="utf-8")
    return target


def test_missing_file_means_everything_off(tmp_path: Path) -> None:
    flags = features.load_flags(tmp_path / "features.json")
    assert flags == features.DEFAULT_FLAGS
    assert all(value is False for value in flags.values())


def test_default_shipped_file_keeps_all_phases_off() -> None:
    flags = features.load_flags()
    assert set(flags) == set(features.DEFAULT_FLAGS)
    assert not any(flags.values()), "shipped features.json must not enable an unbuilt phase"


def test_only_literal_true_enables(tmp_path: Path) -> None:
    target = _write(
        tmp_path,
        {"agent_loop": True, "dev_tools": "true", "run_command": 1, "key_pool": False},
    )
    flags = features.load_flags(target)
    assert flags["agent_loop"] is True
    assert flags["dev_tools"] is False
    assert flags["run_command"] is False
    assert flags["key_pool"] is False


def test_unknown_flag_is_ignored(tmp_path: Path) -> None:
    target = _write(tmp_path, {"not_a_phase": True})
    flags = features.load_flags(target)
    assert "not_a_phase" not in flags


def test_corrupt_file_keeps_all_off(tmp_path: Path) -> None:
    target = tmp_path / "features.json"
    target.write_text("{not json", encoding="utf-8")
    assert not any(features.load_flags(target).values())


def test_is_enabled_tracks_file_and_reload(tmp_path: Path) -> None:
    path = tmp_path / "features.json"
    features.reload_flags(path)
    assert features.is_enabled("context_pack", path=path) is False
    path.write_text(json.dumps({"context_pack": True}), encoding="utf-8")
    assert features.is_enabled("context_pack", path=path) is True
    features.reload_flags(path)
    assert features.is_enabled("context_pack") is True
    assert features.enabled_flags() == ["context_pack"]
    features.reset_cache()


def test_unknown_name_is_disabled() -> None:
    features.reset_cache()
    assert features.is_enabled("does_not_exist") is False
