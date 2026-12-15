"""Offline-capable voice engine for SHADOW (edge-tts, Windows SAPI5, Vosk + sounddevice).

Honest language scope:
- Primary offline voice support: Hindi and Hinglish via vosk-model-small-hi-0.22.
- English offline voice requires a separately installed Vosk English model.
- Urdu voice is NOT bundled offline; Urdu in Settings supports Urdu script text
  input unless a tested Urdu Vosk model is installed locally.
"""

from __future__ import annotations

import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor
import inspect
import json
import os
import re
import sys
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from backend.recovery.logger import get_logger, redact_secrets
from backend.voice.text_normalizer import normalize_for_tts
from config.config_manager import SHADOW_ROOT

logger = get_logger("shadow.voice")

VOICE_DIR = Path(__file__).resolve().parent
DEFAULT_DICT_PATH = VOICE_DIR / "hinglish_dict.json"
DEFAULT_MODELS_DIR = VOICE_DIR / "models"
DEFAULT_HINDI_MODEL_NAME = "vosk-model-small-hi-0.22"
DEFAULT_EDGE_VOICE = "hi-IN-MadhurNeural"

EDGE_FAILURE_NOTICE = (
    "Boss, internet voice available nahi hai, abhi local voice use kar raha hoon."
)
URDU_VOICE_MISSING_NOTICE = (
    "Boss, Urdu voice ke liye model install nahi hai. Urdu text input use karo."
)
MIC_UNAVAILABLE_NOTICE = "Mic nahi mila — text input use karo."
VOSK_MODEL_MISSING_NOTICE = (
    "Boss, offline Hindi voice model (vosk-model-small-hi-0.22) "
    "backend/voice/models mein install nahi hai. Text input ya online Web Speech use karo."
)

# Sentence boundary regex per Section 12 (/ [.!?।]\s+ /), guarding numeric decimals like 87.5 or IPs.
_SENTENCE_SPLIT_RE = re.compile(r"(?:(?<!\d)[.!?]|।)\s+")
_WORD_TOKEN_RE = re.compile(r"\b([A-Za-z]+)\b")
_MARKDOWN_STRIP_RE = re.compile(r"[`*#_~]+")
_KEEP_UPPER_WORDS = frozenset(
    {"SHADOW", "CPU", "RAM", "GPU", "OS", "PC", "AI", "API", "UI", "HUD", "USB", "OK", "WS"}
)


def load_hinglish_dict(dict_path: Path | None = None) -> dict[str, str]:
    """Load Hinglish -> Devanagari pronunciation dictionary."""
    target = Path(dict_path) if dict_path else DEFAULT_DICT_PATH
    if not target.exists():
        return {}
    raw = json.loads(target.read_text(encoding="utf-8"))
    return {
        str(k).lower(): str(v)
        for k, v in raw.items()
        if not str(k).startswith("_") and isinstance(v, str)
    }


def apply_hinglish_dict(text: str, mapping: dict[str, str] | None = None) -> str:
    """Replace known Hinglish words with Devanagari equivalents before Hindi neural TTS."""
    if not text:
        return ""
    lexicon = mapping if mapping is not None else load_hinglish_dict()
    if not lexicon:
        return text

    def _replace(match: re.Match[str]) -> str:
        word = match.group(1)
        if word in _KEEP_UPPER_WORDS or (word.isupper() and len(word) >= 2):
            return word
        return lexicon.get(word.lower(), word)

    return _WORD_TOKEN_RE.sub(_replace, text)


def sanitize_for_tts(text: str) -> str:
    """Redact secrets and normalize URLs, paths, symbols, and units before TTS."""
    return normalize_for_tts(str(text or ""))


def split_sentences(text: str) -> list[str]:
    """Split text at sentence boundaries ([.!?।]\\s+) for low-latency sentence TTS."""
    normalized = re.sub(r"\s+", " ", str(text or "")).strip()
    if not normalized:
        return []
    parts = [p.strip() for p in _SENTENCE_SPLIT_RE.split(normalized) if p.strip()]
    return parts


class SentenceStreamBuffer:
    """Incremental LLM stream buffer yielding completed sentences for ~300-600ms TTS start."""

    def __init__(self) -> None:
        self._buf: str = ""

    def feed(self, chunk: str) -> list[str]:
        if not chunk:
            return []
        self._buf += chunk
        completed: list[str] = []
        while True:
            match = _SENTENCE_SPLIT_RE.search(self._buf)
            if match is None:
                break
            end_idx = match.start() + 1
            sentence = self._buf[:end_idx].strip()
            self._buf = self._buf[match.end():]
            if sentence:
                completed.append(sentence)
        return completed

    def flush(self) -> str | None:
        rem = self._buf.strip()
        self._buf = ""
        return rem or None


@dataclass
class TTSAudioChunk:
    """Single synthesized sentence payload ready for HUD HTMLAudioElement playback."""

    ok: bool
    sentence: str
    spoken_text: str
    engine: str  # "edge-tts" | "sapi5" | "none"
    mime_type: str = ""
    audio_b64: str = ""
    notice: str | None = None
    error: str | None = None
    generation: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "sentence": self.sentence,
            "spoken_text": self.spoken_text,
            "engine": self.engine,
            "mime_type": self.mime_type,
            "audio_b64": self.audio_b64,
            "notice": self.notice,
            "error": self.error,
            "generation": self.generation,
        }


@dataclass
class VoiceSettings:
    """Normalized voice preferences mirrored from config.json."""

    enabled: bool = True
    online_tts_enabled: bool = True
    wake_word_enabled: bool = False
    continuous_mode: bool = False
    rate: float = 1.0
    pitch: float = 1.0
    volume: float = 1.0


class VoiceEngine:
    """Manages TTS (edge-tts + 2-fail SAPI5 breaker) and offline STT (Vosk + sounddevice)."""

    def __init__(
        self,
        config_manager: Any | None = None,
        models_dir: Path | None = None,
        dict_path: Path | None = None,
        edge_synth_fn: Callable[[str, VoiceSettings], bytes | Any] | None = None,
        sapi5_synth_fn: Callable[[str, VoiceSettings, bool], bytes] | None = None,
        sapi5_voices_fn: Callable[[], list[dict[str, str]]] | None = None,
        mic_check_fn: Callable[[], dict[str, Any]] | None = None,
    ) -> None:
        self._config_manager = config_manager
        self._models_dir = Path(models_dir) if models_dir else DEFAULT_MODELS_DIR
        self._dict_path = Path(dict_path) if dict_path else DEFAULT_DICT_PATH
        self._hinglish_dict = load_hinglish_dict(self._dict_path)

        self._edge_synth_fn = edge_synth_fn
        self._sapi5_synth_fn = sapi5_synth_fn
        self._sapi5_voices_fn = sapi5_voices_fn
        self._mic_check_fn = mic_check_fn

        self.consecutive_edge_failures: int = 0
        self.session_sapi5_only: bool = False
        self.circuit_notice_sent: bool = False

        self._tts_lock = threading.Lock()
        self._tts_generation: int = 0
        self._active_sapi_voice: Any = None
        self._cached_sapi5_voices: list[dict[str, str]] | None = None
        self._sapi_executor: ThreadPoolExecutor | None = None
        self._sapi_thread_local = threading.local()
        self._vosk_models: dict[str, Any] = {}

    def get_settings(self) -> VoiceSettings:
        """Read current voice settings safely from ConfigManager."""
        if self._config_manager is None:
            return VoiceSettings()
        raw = self._config_manager.get("voice", {}) or {}
        rate = float(raw.get("rate", 1.0))
        pitch = float(raw.get("pitch", 1.0))
        volume = float(raw.get("volume", 1.0))
        return VoiceSettings(
            enabled=bool(raw.get("enabled", True)),
            online_tts_enabled=bool(raw.get("online_tts_enabled", True)),
            wake_word_enabled=bool(raw.get("wake_word_enabled", False)),
            continuous_mode=bool(raw.get("continuous_mode", False)),
            rate=max(0.5, min(2.0, rate)),
            pitch=max(0.5, min(2.0, pitch)),
            volume=max(0.0, min(1.0, volume)),
        )

    def get_language(self) -> str:
        if self._config_manager is None:
            return "hinglish"
        return str(self._config_manager.get("language", "hinglish")).lower()

    def get_mode(self) -> str:
        if self._config_manager is None:
            return "OFFLINE"
        return str(self._config_manager.get("mode", "OFFLINE")).upper()

    def reload_dictionary(self) -> int:
        self._hinglish_dict = load_hinglish_dict(self._dict_path)
        return len(self._hinglish_dict)

    def reset_circuit_breaker(self) -> None:
        self.consecutive_edge_failures = 0
        self.session_sapi5_only = False
        self.circuit_notice_sent = False

    def cancel_tts(self) -> int:
        """Barge-in abort: increment generation counter and stop active SAPI5 voice."""
        with self._tts_lock:
            self._tts_generation += 1
            gen = self._tts_generation
            voice = self._active_sapi_voice
        if voice is not None:
            try:
                # SVSFPurgeBeforeSpeak = 2
                voice.Speak("", 2)
            except Exception:
                pass
        return gen

    def _detect_vosk_models(self) -> dict[str, str]:
        """Return installed Vosk model directories mapped by language scope."""
        found: dict[str, str] = {}
        if not self._models_dir.exists():
            return found
        for child in self._models_dir.iterdir():
            if not child.is_dir():
                continue
            name = child.name.lower()
            if "hi" in name:
                found["hindi"] = str(child)
            elif "en" in name:
                found["english"] = str(child)
            elif "ur" in name:
                found["urdu"] = str(child)
        return found

    def detect_sapi5_voices(self) -> list[dict[str, str]]:
        """Inspect installed Windows SAPI5 voices (cached once per VoiceEngine)."""
        if self._sapi5_voices_fn is not None:
            return self._sapi5_voices_fn()
        if self._cached_sapi5_voices is not None:
            return list(self._cached_sapi5_voices)
        if sys.platform != "win32":
            return []
        voices: list[dict[str, str]] = []
        try:
            import comtypes
            import comtypes.client

            comtypes.CoInitialize()
            try:
                sp = comtypes.client.CreateObject("SAPI.SpVoice")
                for token in sp.GetVoices():
                    desc = str(token.GetDescription() or "")
                    token_id = str(getattr(token, "Id", "") or "")
                    lang = "hindi" if ("hindi" in desc.lower() or "kalpana" in desc.lower() or "hemant" in desc.lower()) else "english"
                    voices.append({"id": token_id, "name": desc, "language": lang})
            finally:
                comtypes.CoUninitialize()
        except Exception as exc:
            logger.warning("SAPI5 voice enumeration unavailable: %s", exc)
        self._cached_sapi5_voices = voices
        return list(voices)

    def check_microphone(self) -> dict[str, Any]:
        """Check whether at least one audio input device is usable without PyAudio."""
        if self._mic_check_fn is not None:
            return self._mic_check_fn()
        try:
            import sounddevice as sd

            devices = sd.query_devices()
            inputs = [
                str(d.get("name", "unknown"))
                for d in devices
                if int(d.get("max_input_channels", 0) or 0) > 0
            ]
            if not inputs:
                return {"available": False, "devices": [], "notice": MIC_UNAVAILABLE_NOTICE}
            return {"available": True, "devices": inputs[:6], "notice": None}
        except Exception as exc:
            logger.warning("Microphone query failed: %s", exc)
            return {"available": False, "devices": [], "notice": MIC_UNAVAILABLE_NOTICE}

    def get_status(self) -> dict[str, Any]:
        """Return honest voice engine status for HUD & Settings panel."""
        settings = self.get_settings()
        lang = self.get_language()
        vosk_models = self._detect_vosk_models()
        sapi5_voices = self.detect_sapi5_voices()
        mic = self.check_microphone()
        has_hindi_sapi5 = any(v.get("language") == "hindi" for v in sapi5_voices)
        return {
            "enabled": settings.enabled,
            "online_tts_enabled": settings.online_tts_enabled,
            "wake_word_enabled": settings.wake_word_enabled,
            "continuous_mode": settings.continuous_mode,
            "rate": settings.rate,
            "pitch": settings.pitch,
            "volume": settings.volume,
            "language": lang,
            "mode": self.get_mode(),
            "tts_active_engine": (
                "sapi5"
                if (self.session_sapi5_only or not settings.online_tts_enabled or self.get_mode() == "OFFLINE")
                else "edge-tts"
            ),
            "session_sapi5_only": self.session_sapi5_only,
            "consecutive_edge_failures": self.consecutive_edge_failures,
            "sapi5_voices": sapi5_voices,
            "sapi5_has_hindi": has_hindi_sapi5,
            "sapi5_fallback_note": (
                None if has_hindi_sapi5 else "No Hindi SAPI5 voice installed; English voice reads Hinglish text."
            ),
            "vosk_models": vosk_models,
            "hindi_vosk_ready": "hindi" in vosk_models,
            "urdu_voice_ready": "urdu" in vosk_models,
            "urdu_voice_notice": URDU_VOICE_MISSING_NOTICE if lang == "urdu" and "urdu" not in vosk_models else None,
            "microphone": mic,
            "hinglish_dict_entries": len(self._hinglish_dict),
        }

    def check_language_voice_support(self, language: str | None = None) -> dict[str, Any]:
        """Return honest voice capability for the requested language (never overstate Urdu)."""
        lang = (language or self.get_language()).lower()
        vosk_models = self._detect_vosk_models()
        if lang == "urdu" and "urdu" not in vosk_models:
            return {
                "offline_stt_supported": False,
                "online_stt_supported": False,
                "notice": URDU_VOICE_MISSING_NOTICE,
            }
        if lang == "english":
            return {
                "offline_stt_supported": "english" in vosk_models,
                "online_stt_supported": True,
                "notice": (
                    None
                    if "english" in vosk_models
                    else "Boss, offline English STT ke liye optional Vosk English model required hai (online Web Speech ready hai)."
                ),
            }
        return {
            "offline_stt_supported": "hindi" in vosk_models,
            "online_stt_supported": True,
            "notice": None if "hindi" in vosk_models else VOSK_MODEL_MISSING_NOTICE,
        }

    async def _default_edge_tts(self, text: str, settings: VoiceSettings) -> bytes:
        import edge_tts

        rate_pct = int(round((settings.rate - 1.0) * 100))
        pitch_hz = int(round((settings.pitch - 1.0) * 40))
        vol_pct = int(round((settings.volume - 1.0) * 100))
        rate_str = f"{rate_pct:+d}%"
        pitch_str = f"{pitch_hz:+d}Hz"
        vol_str = f"{vol_pct:+d}%"

        comm = edge_tts.Communicate(
            text,
            voice=DEFAULT_EDGE_VOICE,
            rate=rate_str,
            pitch=pitch_str,
            volume=vol_str,
        )
        chunks: list[bytes] = []
        async for item in comm.stream():
            if item.get("type") == "audio":
                data = item.get("data")
                if data:
                    chunks.append(data)
        audio = b"".join(chunks)
        if not audio:
            raise RuntimeError("edge-tts returned empty audio stream.")
        return audio

    def _get_sapi_executor(self) -> ThreadPoolExecutor:
        if self._sapi_executor is None:
            self._sapi_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="shadow-sapi5")
        return self._sapi_executor

    def _default_sapi5_wav(
        self,
        text: str,
        settings: VoiceSettings,
        has_hindi_voice: bool,
    ) -> bytes:
        """Synthesize offline Windows SAPI5 WAV bytes reusing a single-thread COM STA SAPI.SpVoice."""
        if sys.platform != "win32":
            raise RuntimeError("SAPI5 is only available on Windows.")
        import comtypes
        import comtypes.client

        fd, tmp_name = tempfile.mkstemp(prefix="shadow_sapi_", suffix=".wav")
        os.close(fd)
        tmp_path = Path(tmp_name)
        try:
            if not getattr(self._sapi_thread_local, "com_init", False):
                comtypes.CoInitialize()
                self._sapi_thread_local.com_init = True
                self._sapi_thread_local.sp_voice = comtypes.client.CreateObject("SAPI.SpVoice")
                self._sapi_thread_local.sp_stream = comtypes.client.CreateObject("SAPI.SpFileStream")
            sp = self._sapi_thread_local.sp_voice
            stream = self._sapi_thread_local.sp_stream
            with self._tts_lock:
                self._active_sapi_voice = sp
            try:
                if has_hindi_voice and not getattr(self._sapi_thread_local, "hindi_selected", False):
                    for token in sp.GetVoices():
                        desc = str(token.GetDescription() or "").lower()
                        if "hindi" in desc or "kalpana" in desc or "hemant" in desc:
                            sp.Voice = token
                            self._sapi_thread_local.hindi_selected = True
                            break
                # SAPI5 Rate range: -10..+10; Volume range: 0..100
                sp.Rate = max(-10, min(10, int(round((settings.rate - 1.0) * 6))))
                sp.Volume = max(0, min(100, int(round(settings.volume * 100))))

                # SSFMCreateForWrite = 3
                stream.Open(str(tmp_path), 3, False)
                try:
                    sp.AudioOutputStream = stream
                    sp.Speak(text)
                finally:
                    stream.Close()
            finally:
                with self._tts_lock:
                    self._active_sapi_voice = None
            return tmp_path.read_bytes()
        finally:
            try:
                tmp_path.unlink(missing_ok=True)
            except Exception:
                pass

    async def synthesize_sentence(
        self,
        sentence: str,
        generation: int | None = None,
    ) -> TTSAudioChunk:
        """Synthesize one sentence using edge-tts -> 2-fail session SAPI5 fallback."""
        with self._tts_lock:
            current_gen = self._tts_generation
        target_gen = current_gen if generation is None else generation

        sanitized = sanitize_for_tts(sentence)
        if not sanitized:
            return TTSAudioChunk(
                ok=False,
                sentence="",
                spoken_text="",
                engine="none",
                error="Empty text after sanitization.",
                generation=target_gen,
            )

        settings = self.get_settings()
        if not settings.enabled:
            return TTSAudioChunk(
                ok=False,
                sentence=sanitized,
                spoken_text=sanitized,
                engine="none",
                error="Voice output disabled in settings.",
                generation=target_gen,
            )

        if target_gen != self._tts_generation:
            return TTSAudioChunk(
                ok=False,
                sentence=sanitized,
                spoken_text=sanitized,
                engine="none",
                error="Cancelled by barge-in.",
                generation=target_gen,
            )

        mode = self.get_mode()
        use_edge = (
            mode != "OFFLINE"
            and settings.online_tts_enabled
            and not self.session_sapi5_only
        )
        notice: str | None = None

        if use_edge:
            neural_text = apply_hinglish_dict(sanitized, self._hinglish_dict)
            try:
                if self._edge_synth_fn is not None:
                    res = self._edge_synth_fn(neural_text, settings)
                    mp3_bytes = await res if inspect.isawaitable(res) else res
                else:
                    mp3_bytes = await self._default_edge_tts(neural_text, settings)
                if target_gen != self._tts_generation:
                    return TTSAudioChunk(
                        ok=False,
                        sentence=sanitized,
                        spoken_text=neural_text,
                        engine="none",
                        error="Cancelled by barge-in.",
                        generation=target_gen,
                    )
                self.consecutive_edge_failures = 0
                return TTSAudioChunk(
                    ok=True,
                    sentence=sanitized,
                    spoken_text=neural_text,
                    engine="edge-tts",
                    mime_type="audio/mpeg",
                    audio_b64=base64.b64encode(mp3_bytes).decode("ascii"),
                    generation=target_gen,
                )
            except Exception as exc:
                self.consecutive_edge_failures += 1
                logger.warning(
                    "edge-tts failed (%d/2): %s",
                    self.consecutive_edge_failures,
                    exc,
                )
                if self.consecutive_edge_failures >= 2:
                    self.session_sapi5_only = True
                    if not self.circuit_notice_sent:
                        self.circuit_notice_sent = True
                        notice = EDGE_FAILURE_NOTICE

        if self._cached_sapi5_voices is None and self._sapi5_voices_fn is None:
            sapi_voices = await asyncio.to_thread(self.detect_sapi5_voices)
        else:
            sapi_voices = self.detect_sapi5_voices()
        has_hindi = any(v.get("language") == "hindi" for v in sapi_voices)
        sapi_text = apply_hinglish_dict(sanitized, self._hinglish_dict) if has_hindi else sanitized

        try:
            if self._sapi5_synth_fn is not None:
                wav_bytes = await asyncio.to_thread(
                    self._sapi5_synth_fn, sapi_text, settings, has_hindi
                )
            else:
                loop = asyncio.get_running_loop()
                wav_bytes = await loop.run_in_executor(
                    self._get_sapi_executor(),
                    self._default_sapi5_wav,
                    sapi_text,
                    settings,
                    has_hindi,
                )
            if target_gen != self._tts_generation:
                return TTSAudioChunk(
                    ok=False,
                    sentence=sanitized,
                    spoken_text=sapi_text,
                    engine="none",
                    error="Cancelled by barge-in.",
                    generation=target_gen,
                )
            return TTSAudioChunk(
                ok=True,
                sentence=sanitized,
                spoken_text=sapi_text,
                engine="sapi5",
                mime_type="audio/wav",
                audio_b64=base64.b64encode(wav_bytes).decode("ascii"),
                notice=notice,
                generation=target_gen,
            )
        except Exception as exc:
            logger.error("SAPI5 offline TTS failed: %s", exc)
            return TTSAudioChunk(
                ok=False,
                sentence=sanitized,
                spoken_text=sapi_text,
                engine="none",
                notice=notice,
                error=str(exc),
                generation=target_gen,
            )

    async def synthesize_reply_sentences(
        self,
        text: str,
        max_sentences: int = 8,
    ) -> list[TTSAudioChunk]:
        """Split text at sentence boundaries and synthesize sentence-by-sentence."""
        with self._tts_lock:
            gen = self._tts_generation
        sentences = split_sentences(text)[:max_sentences]
        if not sentences and str(text or "").strip():
            sentences = [str(text).strip()]

        chunks: list[TTSAudioChunk] = []
        for sent in sentences:
            if gen != self._tts_generation:
                break
            chunk = await self.synthesize_sentence(sent, generation=gen)
            chunks.append(chunk)
        return chunks

    def _get_vosk_model(self, model_path: str) -> Any:
        cached = self._vosk_models.get(model_path)
        if cached is not None:
            return cached
        from vosk import Model, SetLogLevel

        SetLogLevel(-1)
        loaded = Model(model_path)
        self._vosk_models[model_path] = loaded
        return loaded

    def listen_offline_once(
        self,
        duration_seconds: float = 4.5,
        language: str | None = None,
        sample_rate: int = 16000,
    ) -> dict[str, Any]:
        """Capture bounded audio via sounddevice (NO PyAudio) and recognize via Vosk."""
        lang = (language or self.get_language()).lower()
        support = self.check_language_voice_support(lang)
        vosk_models = self._detect_vosk_models()

        if lang == "urdu" and "urdu" not in vosk_models:
            return {
                "ok": False,
                "transcript": "",
                "engine": "vosk-missing",
                "notice": URDU_VOICE_MISSING_NOTICE,
            }

        model_key = "english" if (lang == "english" and "english" in vosk_models) else "hindi"
        if model_key not in vosk_models:
            return {
                "ok": False,
                "transcript": "",
                "engine": "vosk-missing",
                "notice": VOSK_MODEL_MISSING_NOTICE,
            }

        mic = self.check_microphone()
        if not mic.get("available"):
            return {
                "ok": False,
                "transcript": "",
                "engine": "mic-unavailable",
                "notice": MIC_UNAVAILABLE_NOTICE,
            }

        duration = max(1.0, min(8.0, float(duration_seconds)))
        try:
            import time as _time
            import numpy as np
            import sounddevice as sd
            from vosk import KaldiRecognizer

            model = self._get_vosk_model(vosk_models[model_key])
            rec = KaldiRecognizer(model, sample_rate)
            rec.SetWords(False)

            block_frames = int(sample_rate * 0.1)  # 100 ms chunks for responsive VAD
            max_chunks = max(10, int(duration / 0.1))
            speech_started = False
            silent_chunks = 0
            silence_limit_chunks = 9  # ~0.9s trailing silence ends utterance immediately

            if hasattr(sd, "RawInputStream"):
                with sd.RawInputStream(
                    samplerate=sample_rate,
                    blocksize=block_frames,
                    channels=1,
                    dtype="int16",
                ) as stream:
                    for _ in range(max_chunks):
                        data, _overflowed = stream.read(block_frames)
                        chunk_bytes = bytes(data)
                        if not chunk_bytes:
                            continue
                        samples = np.frombuffer(chunk_bytes, dtype=np.int16)
                        rms = float(np.sqrt(np.mean(samples.astype(np.float32) ** 2))) if samples.size else 0.0
                        rec.AcceptWaveform(chunk_bytes)
                        partial = json.loads(rec.PartialResult() or "{}").get("partial", "").strip()
                        if partial or rms > 380.0:
                            speech_started = True
                            silent_chunks = 0
                        elif speech_started:
                            silent_chunks += 1
                            if silent_chunks >= silence_limit_chunks:
                                break
            else:
                frames_total = int(duration * sample_rate)
                recording = sd.rec(
                    frames_total,
                    samplerate=sample_rate,
                    channels=1,
                    dtype="int16",
                )
                sd.wait()
                raw_bytes = recording.tobytes()
                step = 4000
                for idx in range(0, len(raw_bytes), step):
                    rec.AcceptWaveform(raw_bytes[idx : idx + step])

            final_json = json.loads(rec.FinalResult() or "{}")
            transcript = str(final_json.get("text", "")).strip()
            return {
                "ok": bool(transcript),
                "transcript": transcript,
                "engine": f"vosk-{model_key}",
                "notice": None if transcript else "Boss, awaaz clear nahi aayi — dubara try karo.",
            }
        except Exception as exc:
            logger.error("Offline Vosk STT failed: %s", exc)
            return {
                "ok": False,
                "transcript": "",
                "engine": "vosk-error",
                "notice": "Boss, offline voice input failed — text input use karo.",
                "error": str(exc),
            }

    @staticmethod
    def contains_wake_word(transcript: str) -> bool:
        """Keyword spotting helper on small Vosk transcript when wake_word_enabled=true."""
        lower = str(transcript or "").strip().lower()
        return bool(re.search(r"\b(hey\s+)?shadow\b", lower))


__all__ = [
    "DEFAULT_EDGE_VOICE",
    "DEFAULT_HINDI_MODEL_NAME",
    "EDGE_FAILURE_NOTICE",
    "MIC_UNAVAILABLE_NOTICE",
    "SentenceStreamBuffer",
    "TTSAudioChunk",
    "URDU_VOICE_MISSING_NOTICE",
    "VOSK_MODEL_MISSING_NOTICE",
    "VoiceEngine",
    "VoiceSettings",
    "apply_hinglish_dict",
    "load_hinglish_dict",
    "sanitize_for_tts",
    "split_sentences",
]
