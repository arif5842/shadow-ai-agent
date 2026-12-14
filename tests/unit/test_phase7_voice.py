"""Phase 7 Voice unit tests (redaction, Hinglish dict, sentence splitter, breaker, routes)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from fastapi.testclient import TestClient

from backend.memory.database import init_db
from backend.voice.voice_engine import (
    EDGE_FAILURE_NOTICE,
    MIC_UNAVAILABLE_NOTICE,
    URDU_VOICE_MISSING_NOTICE,
    VOSK_MODEL_MISSING_NOTICE,
    SentenceStreamBuffer,
    VoiceEngine,
    apply_hinglish_dict,
    load_hinglish_dict,
    sanitize_for_tts,
    split_sentences,
)
from config.config_manager import SHADOW_ROOT, ConfigManager
from server import create_app


def _fake_config(tmp_path: Path, mode: str = "AUTOMATIC", lang: str = "hinglish") -> ConfigManager:
    cfg = json.loads((SHADOW_ROOT / "config" / "config.json").read_text(encoding="utf-8"))
    cfg["mode"] = mode
    cfg["language"] = lang
    p = tmp_path / "config.json"
    p.write_text(json.dumps(cfg), encoding="utf-8")
    return ConfigManager(p)


def test_tts_secret_redaction_before_synthesis(tmp_path: Path) -> None:
    captured_inputs: list[str] = []

    def fake_edge(text: str, _settings) -> bytes:
        captured_inputs.append(text)
        return b"ID3FAKE_MP3"

    cm = _fake_config(tmp_path, mode="ONLINE")
    ve = VoiceEngine(
        config_manager=cm,
        models_dir=tmp_path / "models",
        edge_synth_fn=fake_edge,
        sapi5_voices_fn=lambda: [{"id": "eng", "name": "Microsoft David", "language": "english"}],
        mic_check_fn=lambda: {"available": True, "devices": ["Mic"], "notice": None},
    )

    secret_text = (
        "Boss AIza" + ("A" * 35) + " and nvapi-" + ("B" * 62) + " and gsk_" + ("C" * 52)
        + " Bearer tok_abc123 SHADOW_AUTH_SECRET=supersecret"
    )
    sanitized = sanitize_for_tts(secret_text)
    assert "AIza" not in sanitized
    assert "nvapi-" not in sanitized
    assert "gsk_" not in sanitized
    assert "tok_abc123" not in sanitized
    assert "supersecret" not in sanitized
    assert "REDACTED" in sanitized

    chunk = asyncio.run(ve.synthesize_sentence(secret_text))
    assert chunk.ok is True
    assert captured_inputs and "REDACTED" in captured_inputs[0]
    assert "supersecret" not in captured_inputs[0]
    assert "AIza" not in chunk.spoken_text


def test_hinglish_dictionary_application() -> None:
    lexicon = load_hinglish_dict()
    assert lexicon.get("band") == "बंद"
    assert lexicon.get("hum") == "हम"
    assert lexicon.get("kal") == "कल"

    converted = apply_hinglish_dict("hum kal band kar denge CPU aur SHADOW", lexicon)
    assert "हम" in converted
    assert "कल" in converted
    assert "बंद" in converted
    assert "कर" in converted
    # Uppercase technical identifiers & brand name remain preserved
    assert "CPU" in converted
    assert "SHADOW" in converted


def test_sentence_splitter_and_stream_buffer() -> None:
    text = (
        "Boss, CPU 87.5% par hai aur 127.0.0.1 chal raha hai. "
        "Kya main Notepad khol doon? Kaam ho gaya। Sab ready hai!"
    )
    parts = split_sentences(text)
    assert len(parts) == 4
    assert "87.5%" in parts[0]
    assert "127.0.0.1" in parts[0]
    assert parts[1].startswith("Kya main Notepad")
    assert parts[2].startswith("Kaam ho gaya")
    assert parts[3] == "Sab ready hai!"

    buf = SentenceStreamBuffer()
    out1 = buf.feed("Boss, pehla sentence complete. Dusra ")
    assert out1 == ["Boss, pehla sentence complete."]
    out2 = buf.feed("abhi chal raha hai")
    assert out2 == []
    assert buf.flush() == "Dusra abhi chal raha hai"
    assert buf.flush() is None


def test_edge_tts_two_failure_sapi5_breaker_and_barge_in(tmp_path: Path) -> None:
    edge_calls = 0
    sapi_inputs: list[str] = []

    def failing_edge(_text: str, _settings) -> bytes:
        nonlocal edge_calls
        edge_calls += 1
        raise RuntimeError("Network unreachable")

    def fake_sapi(text: str, _settings, _has_hindi: bool) -> bytes:
        sapi_inputs.append(text)
        return b"RIFFFAKE_WAV"

    cm = _fake_config(tmp_path, mode="AUTOMATIC")
    ve = VoiceEngine(
        config_manager=cm,
        models_dir=tmp_path / "models",
        edge_synth_fn=failing_edge,
        sapi5_synth_fn=fake_sapi,
        sapi5_voices_fn=lambda: [{"id": "eng", "name": "Microsoft David", "language": "english"}],
        mic_check_fn=lambda: {"available": True, "devices": ["Mic"], "notice": None},
    )

    c1 = asyncio.run(ve.synthesize_sentence("Pehla try."))
    assert c1.ok is True and c1.engine == "sapi5"
    assert ve.consecutive_edge_failures == 1
    assert ve.session_sapi5_only is False
    assert c1.notice is None
    # English-only SAPI5 keeps Latin Hinglish text (no Devanagari drop)
    assert sapi_inputs[-1] == "Pehla try."

    c2 = asyncio.run(ve.synthesize_sentence("Dusra try."))
    assert c2.ok is True and c2.engine == "sapi5"
    assert ve.consecutive_edge_failures == 2
    assert ve.session_sapi5_only is True
    assert c2.notice == EDGE_FAILURE_NOTICE

    # Subsequent calls in session bypass edge-tts completely
    calls_before = edge_calls
    c3 = asyncio.run(ve.synthesize_sentence("Teesra try."))
    assert c3.ok is True and c3.engine == "sapi5"
    assert edge_calls == calls_before

    # Barge-in aborts stale utterance generation
    old_gen = ve._tts_generation
    new_gen = ve.cancel_tts()
    assert new_gen == old_gen + 1
    aborted = asyncio.run(ve.synthesize_sentence("Stale audio", generation=old_gen))
    assert aborted.ok is False and aborted.error == "Cancelled by barge-in."


def test_honest_language_scope_urdu_and_missing_mic(tmp_path: Path) -> None:
    cm = _fake_config(tmp_path, mode="OFFLINE", lang="urdu")
    ve_urdu = VoiceEngine(
        config_manager=cm,
        models_dir=tmp_path / "empty_models",
        sapi5_voices_fn=lambda: [],
        mic_check_fn=lambda: {"available": False, "devices": [], "notice": MIC_UNAVAILABLE_NOTICE},
    )
    urdu_res = ve_urdu.listen_offline_once()
    assert urdu_res["ok"] is False
    assert urdu_res["notice"] == URDU_VOICE_MISSING_NOTICE

    # Hindi mode with missing model directory reports honest model-missing notice
    cm_hi = _fake_config(tmp_path, mode="OFFLINE", lang="hinglish")
    ve_nomodel = VoiceEngine(
        config_manager=cm_hi,
        models_dir=tmp_path / "empty_models",
        sapi5_voices_fn=lambda: [],
        mic_check_fn=lambda: {"available": False, "devices": [], "notice": MIC_UNAVAILABLE_NOTICE},
    )
    no_model_res = ve_nomodel.listen_offline_once()
    assert no_model_res["ok"] is False
    assert no_model_res["notice"] == VOSK_MODEL_MISSING_NOTICE

    # Hindi model dir exists, but mic is missing -> reports MIC_UNAVAILABLE_NOTICE
    (tmp_path / "models_with_hi" / "vosk-model-small-hi-0.22").mkdir(parents=True)
    ve_nomic = VoiceEngine(
        config_manager=cm_hi,
        models_dir=tmp_path / "models_with_hi",
        sapi5_voices_fn=lambda: [],
        mic_check_fn=lambda: {"available": False, "devices": [], "notice": MIC_UNAVAILABLE_NOTICE},
    )
    no_mic_res = ve_nomic.listen_offline_once()
    assert no_mic_res["ok"] is False
    assert no_mic_res["notice"] == MIC_UNAVAILABLE_NOTICE


def test_voice_api_routes_status_settings_tts_and_barge_in(tmp_path: Path) -> None:
    db_path = tmp_path / "voice.db"
    init_db(db_path)
    cm = _fake_config(tmp_path, mode="OFFLINE", lang="hinglish")
    app = create_app(
        config_manager=cm,
        db_path=db_path,
        auth_secret="phase7-test-secret",
        manage_pid=False,
    )
    app.state.voice_engine = VoiceEngine(
        config_manager=cm,
        models_dir=tmp_path / "models",
        sapi5_synth_fn=lambda _txt, _s, _hi: b"RIFF_TEST_WAV",
        sapi5_voices_fn=lambda: [{"id": "eng", "name": "Microsoft Zira", "language": "english"}],
        mic_check_fn=lambda: {"available": False, "devices": [], "notice": MIC_UNAVAILABLE_NOTICE},
    )

    with TestClient(
        app,
        base_url="http://127.0.0.1:8765",
        client=("127.0.0.1", 50111),
    ) as client:
        unauth = client.get("/api/voice/status", headers={"Host": "127.0.0.1:8765"})
        assert unauth.status_code == 401

        root = client.get("/", headers={"Host": "127.0.0.1:8765"})
        assert root.status_code == 200

        st = client.get("/api/voice/status", headers={"Host": "127.0.0.1:8765"})
        assert st.status_code == 200
        st_data = st.json()
        assert st_data["wake_word_enabled"] is False
        assert st_data["hinglish_dict_entries"] > 10

        upd = client.post(
            "/api/voice/settings",
            headers={"Host": "127.0.0.1:8765", "Origin": "http://127.0.0.1:8765"},
            json={"rate": 1.3, "volume": 0.8, "wake_word_enabled": False},
        )
        assert upd.status_code == 200
        assert upd.json()["rate"] == 1.3
        assert upd.json()["volume"] == 0.8

        tts = client.post(
            "/api/voice/tts",
            headers={"Host": "127.0.0.1:8765", "Origin": "http://127.0.0.1:8765"},
            json={"text": "Boss, sab ok hai. Agla kaam batao!", "sentence_stream": True},
        )
        assert tts.status_code == 200
        tts_data = tts.json()
        assert tts_data["ok"] is True
        assert tts_data["engine"] == "sapi5"
        assert len(tts_data["chunks"]) == 2

        barge = client.post(
            "/api/voice/barge-in",
            headers={"Host": "127.0.0.1:8765", "Origin": "http://127.0.0.1:8765"},
        )
        assert barge.status_code == 200
        assert barge.json()["aborted"] is True

        stt = client.post(
            "/api/voice/stt",
            headers={"Host": "127.0.0.1:8765", "Origin": "http://127.0.0.1:8765"},
            json={"duration_seconds": 2.0},
        )
        assert stt.status_code == 200
        assert stt.json()["ok"] is False
        assert stt.json()["notice"] == VOSK_MODEL_MISSING_NOTICE
