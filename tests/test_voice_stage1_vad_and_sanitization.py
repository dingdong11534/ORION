"""Stage 1 Voice Reliability Tests: DC preprocessing, adaptive VAD, and Whisper sanitization."""

from __future__ import annotations

import logging
import math
import os
import random
import struct
import tempfile
import wave
from pathlib import Path
from types import SimpleNamespace

import pytest
from alembic.config import Config
from PySide6.QtWidgets import QApplication

from alembic import command
from orion.application.assistant_service import AssistantService
from orion.application.voice.contracts import VoiceErrorCode, VoiceSettings
from orion.application.voice.intent_router import VoiceIntentKind, VoiceIntentRouter
from orion.application.voice.interaction_machine import (
    VoiceInteractionMachine,
    VoiceInteractionState,
)
from orion.application.voice.text_cleaner import sanitize_stt_transcript
from orion.application.voice.voice_service import VoiceService, VoiceServiceError
from orion.infrastructure.persistence.database import (
    create_db_engine,
    create_session_factory,
    init_database,
)
from orion.infrastructure.persistence.repositories import (
    SqliteConversationStore,
    SqliteSettingsStore,
)
from orion.infrastructure.voice.audio_io import (
    PipeWireAudioInput,
    PipeWireAudioOutput,
    StreamingDcBlocker,
)
from orion.infrastructure.voice.piper_tts import PiperTtsAdapter
from orion.infrastructure.voice.wake_word import VoskWakeWordListener, pcm_to_wav_bytes
from orion.infrastructure.voice.whispercpp_stt import WhisperCppSttAdapter
from orion.main import create_model_provider
from orion.ui.qt_bridge import OrionBridge


def _make_tone_pcm(
    duration_s: float,
    *,
    amplitude: int,
    freq_hz: float = 240.0,
    dc_offset: int = 0,
    sample_rate: int = 16000,
) -> bytes:
    total = int(duration_s * sample_rate)
    samples: list[int] = []
    for i in range(total):
        val = dc_offset + int(amplitude * math.sin(2.0 * math.pi * freq_hz * i / sample_rate))
        samples.append(max(-32768, min(32767, val)))
    return struct.pack(f"<{total}h", *samples)


def _make_ambient_noise_pcm(
    duration_s: float,
    *,
    target_rms: float = 180.0,
    seed: int = 42,
    sample_rate: int = 16000,
) -> bytes:
    """Deterministic Gaussian-like room noise around 140-243 RMS without live mic dependency."""
    rng = random.Random(seed)
    total = int(duration_s * sample_rate)
    raw = [rng.gauss(0.0, 1.0) for _ in range(total)]
    cur_rms = math.sqrt(sum(x * x for x in raw) / total) or 1.0
    scale = target_rms / cur_rms
    samples = [max(-32768, min(32767, round(x * scale))) for x in raw]
    return struct.pack(f"<{total}h", *samples)


def _synth_piper_16k(tts: PiperTtsAdapter, text: str, *, scale: float = 0.25) -> bytes:
    with tempfile.TemporaryDirectory() as td:
        wav_path = Path(td) / "piper.wav"
        tts.synthesize_to_wav(text, wav_path)
        with wave.open(str(wav_path), "rb") as w:
            sr = w.getframerate()
            frames = w.readframes(w.getnframes())
    src = struct.unpack(f"<{len(frames) // 2}h", frames)
    n_out = int(len(src) * 16000 / sr)
    out = [
        max(-32768, min(32767, int(src[min(int(i * sr / 16000.0), len(src) - 1)] * scale)))
        for i in range(n_out)
    ]
    return struct.pack(f"<{len(out)}h", *out)


def _mix_pcm(base_pcm: bytes, overlay_pcm: bytes, offset_seconds: float) -> bytes:
    base = list(struct.unpack(f"<{len(base_pcm) // 2}h", base_pcm))
    over = struct.unpack(f"<{len(overlay_pcm) // 2}h", overlay_pcm)
    idx0 = max(0, int(offset_seconds * 16000))
    for i in range(min(len(over), len(base) - idx0)):
        base[idx0 + i] = max(-32768, min(32767, base[idx0 + i] + over[i]))
    return struct.pack(f"<{len(base)}h", *base)


def _feed_pcm_chunks(
    listener: VoskWakeWordListener,
    rec,
    pcm: bytes,
    start_t: float,
    *,
    chunk_bytes: int = 4000,
    step_s: float = 0.125,
) -> float:
    t = start_t
    for i in range(0, len(pcm), chunk_bytes):
        chunk = pcm[i : i + chunk_bytes]
        if len(chunk) < chunk_bytes:
            chunk = chunk + b"\x00" * (chunk_bytes - len(chunk))
        listener.process_audio_chunk(rec, chunk, now=t)
        t += step_s
    return t


class _DummyRecognizer:
    """Deterministic recognizer stub when testing acoustic VAD & DC behavior independently."""

    def __init__(self, *, partial: str = "", final: str = "") -> None:
        self.partial = partial
        self.final = final
        self.accept_calls = 0
        self.reset_calls = 0

    def AcceptWaveform(self, _data: bytes) -> bool:
        self.accept_calls += 1
        return bool(self.final)

    def Result(self) -> str:
        import json

        return json.dumps({"text": self.final})

    def PartialResult(self) -> str:
        import json

        return json.dumps({"partial": self.partial})

    def Reset(self) -> None:
        self.reset_calls += 1


def test_1_digital_silence_never_wakes_or_inflates_noise_floor() -> None:
    listener = VoskWakeWordListener(phrase="hey orion")
    rec = _DummyRecognizer(partial="hey orion")
    detected: list[int] = []
    captured: list[bytes] = []
    listener.set_callbacks(
        on_detected=lambda: detected.append(1),
        on_command_captured=lambda pcm, _u: captured.append(pcm),
    )

    silence = b"\x00\x00" * 2000
    t = 100.0
    for _ in range(40):
        assert listener.process_audio_chunk(rec, silence, now=t) is False
        t += 0.125

    assert rec.accept_calls == 0
    assert detected == []
    assert captured == []
    assert listener.noise_floor_rms == 0.0
    assert listener.speech_onset_threshold == 80.0


def test_2_ambient_noise_140_to_243_rms_adapts_threshold_and_blocks_capture() -> None:
    listener = VoskWakeWordListener(phrase="hey orion", silence_timeout_seconds=1.0)
    # Even a noisy dummy partial must not trigger wake on pure ambient below speech threshold
    rec = _DummyRecognizer(partial="hey orion")
    events: list[str] = []
    captured: list[bytes] = []
    listener.set_callbacks(
        on_detected=lambda: events.append("detected"),
        on_command_started=lambda: events.append("started"),
        on_command_timeout=lambda: events.append("timeout"),
        on_command_captured=lambda pcm, _u: captured.append(pcm),
    )

    ambient_20s = _make_ambient_noise_pcm(20.0, target_rms=185.0, seed=7)
    t = _feed_pcm_chunks(listener, rec, ambient_20s, 200.0)

    assert 130.0 <= listener.noise_floor_rms <= 250.0
    assert listener.speech_endpoint_threshold > 250.0
    assert listener.speech_onset_threshold > listener.speech_endpoint_threshold
    assert events == []
    assert captured == []
    assert rec.accept_calls == 0

    # Entering awaiting_command manually then feeding 9s of ambient noise (140-243 RMS)
    # must stay in awaiting_command until 8s timeout rather than triggering command capture.
    listener._phase = "awaiting_command"
    listener._await_started_at = t
    listener._last_countdown_emitted = 8
    ambient_9s = _make_ambient_noise_pcm(9.0, target_rms=195.0, seed=13)
    _feed_pcm_chunks(listener, rec, ambient_9s, t + 0.125)

    assert events == ["timeout"]
    assert captured == []
    assert listener._phase == "idle"


def test_3_startup_dc_transient_and_ambient_noise_do_not_pollute_vad_or_clip_speech() -> None:
    listener = VoskWakeWordListener(phrase="hey orion")
    rec = _DummyRecognizer()

    # Verify StreamingDcBlocker preserves 16kHz s16le byte format while stripping DC offset
    dc_blocker = StreamingDcBlocker()
    raw_dc_speech = _make_tone_pcm(0.5, amplitude=600, dc_offset=-20000)
    filtered, raw_mean, ac_rms = dc_blocker.process_chunk(raw_dc_speech)
    assert len(filtered) == len(raw_dc_speech)
    assert raw_mean < -19000.0
    assert 300.0 <= ac_rms <= 600.0

    # Simulate PipeWire suspended-source wakeup transient (-32000 -> -600 DC decay over ~0.9s)
    # followed by normal ~170 RMS ambient noise.
    captured_peaks: list[float] = []
    t = 300.0
    for dc in (-31500, -24000, -12000, -6000, -2800, -1400, -700, -400):
        transient = _make_tone_pcm(0.125, amplitude=160, dc_offset=dc)
        assert listener.process_audio_chunk(rec, transient, now=t) is False
        t += 0.125
        captured_peaks.append(listener.get_diagnostics()["current_rms"])

    # Startup transient chunks must NOT corrupt _rolling_buffer or adaptive noise floor
    assert len(listener._rolling_buffer) == 0
    assert listener.noise_floor_rms == 0.0

    # Settled ambient adapts cleanly right after transient ends
    settled = _make_ambient_noise_pcm(2.5, target_rms=170.0, seed=19)
    _feed_pcm_chunks(listener, rec, settled, t)
    assert 130.0 <= listener.noise_floor_rms <= 220.0
    assert len(listener._rolling_buffer) > 0


def test_4_speech_over_ambient_freezes_noise_floor_during_capture() -> None:
    tts = PiperTtsAdapter()
    stt = WhisperCppSttAdapter()
    listener = VoskWakeWordListener(phrase="hey orion", cooldown_seconds=0.5)
    if not (listener.is_available() and tts.is_model_available() and stt.is_model_available()):
        pytest.skip("Vosk/Piper/Whisper models not available")

    rec = listener._ensure_recognizer()
    captured: list[bytes] = []
    listener.set_callbacks(on_command_captured=lambda pcm, _u: captured.append(pcm))

    # 3s ambient ~175 RMS -> "Hey Orion" (0.20 scale) -> 1.5s ambient -> "Open the home screen"
    bg = _make_ambient_noise_pcm(12.0, target_rms=175.0, seed=21)
    wake = _synth_piper_16k(tts, "Hey Orion", scale=0.20)
    cmd = _synth_piper_16k(tts, "Open the home screen", scale=0.20)
    stream = _mix_pcm(_mix_pcm(bg, wake, 3.0), cmd, 5.5)

    # Feed first 3s ambient to learn noise floor
    t = _feed_pcm_chunks(listener, rec, stream[: 3 * 32000], 400.0)
    learned_nf = listener.noise_floor_rms
    assert 140.0 <= learned_nf <= 220.0

    # Feed remaining stream including wake + command + post-silence
    _feed_pcm_chunks(listener, rec, stream[3 * 32000 :], t)
    # Noise floor must remain frozen close to ambient (never inflated by ~2000 RMS speech!)
    assert abs(listener.noise_floor_rms - learned_nf) < 35.0
    assert len(captured) == 1
    assert 1.2 <= (len(captured[0]) / 32000.0) <= 4.0

    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tf:
        wav_p = Path(tf.name)
        tf.write(pcm_to_wav_bytes(captured[0]))
    try:
        tx = stt.transcribe(wav_p)
        assert VoiceIntentRouter().classify(tx).kind == VoiceIntentKind.OPEN_HOME
    finally:
        wav_p.unlink(missing_ok=True)
        stt.unload()


def test_5_standalone_wake_after_full_rolling_ambient_enters_awaiting_and_times_out() -> None:
    tts = PiperTtsAdapter()
    listener = VoskWakeWordListener(
        phrase="hey orion", pre_roll_seconds=10.0, awaiting_command_seconds=8.0
    )
    if not (listener.is_available() and tts.is_model_available()):
        pytest.skip("Vosk/Piper models not available")

    rec = listener._ensure_recognizer()
    events: list[tuple[str, int]] = []
    captured: list[bytes] = []
    listener.set_callbacks(
        on_detected=lambda: events.append(("detected", 0)),
        on_awaiting_command=lambda sec: events.append(("awaiting", sec)),
        on_command_started=lambda: events.append(("cmd_started", 0)),
        on_command_timeout=lambda: events.append(("timeout", 0)),
        on_command_captured=lambda pcm, _u: captured.append(pcm),
    )

    # Fill full 10s rolling buffer with 185 RMS ambient noise BEFORE standalone "Hey Orion",
    # plus 10s ambient noise AFTER wake (no command spoken).
    bg = _make_ambient_noise_pcm(21.0, target_rms=185.0, seed=31)
    wake = _synth_piper_16k(tts, "Hey Orion", scale=0.22)
    stream = _mix_pcm(bg, wake, 10.2)

    _feed_pcm_chunks(listener, rec, stream, 500.0)

    assert ("detected", 0) in events
    assert ("awaiting", 8) in events
    assert ("awaiting", 1) in events
    assert ("timeout", 0) in events
    assert ("cmd_started", 0) not in events
    assert captured == []


def test_6_continuous_front_and_end_addressed_single_utterances_preserve_speech() -> None:
    tts = PiperTtsAdapter()
    stt = WhisperCppSttAdapter()
    listener = VoskWakeWordListener(
        phrase="hey orion", pre_roll_seconds=10.0, cooldown_seconds=0.5, silence_timeout_seconds=1.0
    )
    if not (listener.is_available() and tts.is_model_available() and stt.is_model_available()):
        pytest.skip("Vosk/Piper/Whisper models not available")

    rec = listener._ensure_recognizer()
    captured: list[bytes] = []
    listener.set_callbacks(on_command_captured=lambda pcm, _u: captured.append(pcm))

    # A. Continuous front-addressed: "Hey Orion, open the home screen" over 175 RMS ambient
    bg1 = _make_ambient_noise_pcm(10.0, target_rms=175.0, seed=41)
    utt1 = _synth_piper_16k(tts, "Hey Orion, open the home screen", scale=0.22)
    t = _feed_pcm_chunks(listener, rec, _mix_pcm(bg1, utt1, 4.0), 600.0)
    assert len(captured) == 1
    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tf:
        wp1 = Path(tf.name)
        tf.write(pcm_to_wav_bytes(captured[0]))
    try:
        tx1 = stt.transcribe(wp1)
        assert VoiceIntentRouter().classify(tx1).kind == VoiceIntentKind.OPEN_HOME
    finally:
        wp1.unlink(missing_ok=True)

    # B. End-addressed after 7s of room noise: "Can you help me understand this, Orion?"
    captured.clear()
    bg2 = _make_ambient_noise_pcm(12.0, target_rms=175.0, seed=43)
    utt2_pre = _synth_piper_16k(tts, "Can you help me understand this", scale=0.22)
    utt2_wake = _synth_piper_16k(tts, "Orion", scale=0.22)
    stream2 = _mix_pcm(_mix_pcm(bg2, utt2_pre, 7.0), utt2_wake, 8.9)
    _feed_pcm_chunks(listener, rec, stream2, t + 3.0)

    assert len(captured) == 1
    dur2 = len(captured[0]) / 32000.0
    # Must trim the first ~6.5s of dead ambient air and keep the ~2.5s utterance + tail
    assert 1.5 <= dur2 <= 5.0
    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tf:
        wp2 = Path(tf.name)
        tf.write(pcm_to_wav_bytes(captured[0]))
    try:
        tx2 = stt.transcribe(wp2).lower()
        assert any(w in tx2 for w in ("understand", "help", "explain"))
    finally:
        wp2.unlink(missing_ok=True)
        stt.unload()


def test_7_spurious_non_speech_capture_returns_timeout_without_calling_whisper() -> None:
    listener = VoskWakeWordListener(phrase="hey orion", silence_timeout_seconds=1.0)
    rec = _DummyRecognizer()
    timeouts: list[int] = []
    captured: list[bytes] = []
    listener.set_callbacks(
        on_command_timeout=lambda: timeouts.append(1),
        on_command_captured=lambda pcm, _u: captured.append(pcm),
    )

    # Teach ambient noise ~180 RMS
    t = _feed_pcm_chunks(
        listener, rec, _make_ambient_noise_pcm(2.0, target_rms=180.0, seed=51), 700.0
    )
    # Simulate an accidental capture entry (e.g., 1 brief desk click) followed by ambient only
    listener._phase = "capturing_command"
    listener._command_chunks = []
    listener._command_active_chunks = 0
    listener._command_peak_rms = 0.0
    listener._capture_started_at = t
    listener._last_speech_at = t

    _feed_pcm_chunks(
        listener, rec, _make_ambient_noise_pcm(1.5, target_rms=180.0, seed=52), t + 0.125
    )

    assert captured == []
    assert timeouts == [1]
    assert listener._phase == "idle"


def test_8_speech_endpoint_hysteresis_holds_soft_tails_and_stops_on_ambient() -> None:
    listener = VoskWakeWordListener(
        phrase="hey orion", silence_timeout_seconds=1.0, max_command_seconds=20.0
    )
    rec = _DummyRecognizer()
    captured: list[bytes] = []
    listener.set_callbacks(on_command_captured=lambda pcm, _u: captured.append(pcm))

    # Calibrate noise floor around 175 RMS -> endpoint ~323, onset ~435
    t = _feed_pcm_chunks(
        listener, rec, _make_ambient_noise_pcm(2.0, target_rms=175.0, seed=61), 800.0
    )
    onset = listener.speech_onset_threshold
    endpoint = listener.speech_endpoint_threshold
    assert endpoint < onset

    listener._phase = "capturing_command"
    listener._capture_started_at = t
    listener._last_speech_at = t
    listener._command_active_chunks = 0
    listener._command_peak_rms = 0.0
    listener._command_chunks = []

    # Active speech (600 RMS > onset) for 0.5s, then softer trailing tail between endpoint & onset
    loud = _make_tone_pcm(0.5, amplitude=int(650 * 1.414))
    soft_tail_rms = (endpoint + onset) / 2.0
    soft_tail = _make_tone_pcm(0.5, amplitude=int(soft_tail_rms * 1.414))
    t = _feed_pcm_chunks(listener, rec, loud + soft_tail, t + 0.125)
    assert listener._phase == "capturing_command"
    assert captured == []

    # Drop back into ~175 RMS ambient -> must endpoint around 1.0s (nowhere near 20.0s!)
    t_end = _feed_pcm_chunks(
        listener, rec, _make_ambient_noise_pcm(1.5, target_rms=175.0, seed=62), t
    )
    assert listener._phase == "idle"
    assert len(captured) == 1
    assert (t_end - 800.0) < 5.0


def test_9_empty_whisper_and_blank_audio_never_reach_router_or_ollama(tmp_path: Path) -> None:
    # 1. Direct text sanitization & intent router guard
    for placeholder in (
        "[BLANK_AUDIO]",
        " [BLANK_AUDIO]  [SILENCE] ",
        "(blank audio)",
        "[NOISE] (silence) <|endoftext|>",
        "[BLANK_AUDIO].",
    ):
        assert sanitize_stt_transcript(placeholder) == ""
        res = VoiceIntentRouter().classify(placeholder)
        assert res.kind == VoiceIntentKind.EMPTY_WAKE
        assert res.normalized_text == ""

    # 2. WhisperCppSttAdapter filters mock pywhispercpp blank segments
    adapter = WhisperCppSttAdapter()
    adapter._model = SimpleNamespace(
        transcribe=lambda _p: [
            SimpleNamespace(text="[BLANK_AUDIO]"),
            SimpleNamespace(text="(silence)"),
        ]
    )
    dummy_wav = tmp_path / "dummy.wav"
    dummy_wav.write_bytes(pcm_to_wav_bytes(b"\x01\x00" * 1600))
    assert adapter.transcribe(dummy_wav) == ""

    # Real ggml-tiny.en on ambient-level 4s noise emits blank audio which must sanitize to ""
    real_stt = WhisperCppSttAdapter()
    if real_stt.is_model_available():
        amb_wav = tmp_path / "ambient.wav"
        amb_wav.write_bytes(
            pcm_to_wav_bytes(_make_ambient_noise_pcm(3.0, target_rms=170.0, seed=71))
        )
        assert real_stt.transcribe(amb_wav) == ""
        real_stt.unload()

    # 3. VoiceService raises EMPTY_TRANSCRIPTION & OrionBridge returns to standby without router/LLM
    class _BlankStt:
        def model_path(self) -> Path:
            return tmp_path / "m.bin"

        def is_model_available(self) -> bool:
            return True

        def transcribe(self, _wav: Path) -> str:
            return "[BLANK_AUDIO]"

        def unload(self) -> None:
            return None

    vs = VoiceService(
        stt=_BlankStt(),
        tts=PiperTtsAdapter(),
        audio_in=PipeWireAudioInput(),
        audio_out=PipeWireAudioOutput(),
        settings=VoiceSettings(enabled=True),
    )
    with pytest.raises(VoiceServiceError) as exc_info:
        vs.transcribe_pcm_bytes(_make_ambient_noise_pcm(1.0, target_rms=170.0, seed=72))
    assert exc_info.value.code == VoiceErrorCode.EMPTY_TRANSCRIPTION

    os.environ["ORION_MODEL_PROVIDER"] = "fake"
    db_path = tmp_path / "blank_guard.db"
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")
    command.upgrade(cfg, "0011")
    engine = create_db_engine(db_path)
    init_database(engine, apply_wal=True)
    sf = create_session_factory(engine)
    assistant = AssistantService(
        model_provider=create_model_provider(),
        conversation_store=SqliteConversationStore(sf),
        settings_store=SqliteSettingsStore(sf),
    )
    machine = VoiceInteractionMachine(initial_state=VoiceInteractionState.ORB_STANDBY)
    app = QApplication.instance() or QApplication(["orion-blank-guard"])
    bridge = OrionBridge(
        assistant_service=assistant,
        session_factory=sf,
        voice_service=vs,
        voice_machine=machine,
    )

    router_calls: list[str] = []
    llm_calls: list[str] = []
    orig_classify = bridge._intent_router.classify
    bridge._intent_router.classify = (  # type: ignore[method-assign]
        lambda t, utterance_id=None: (
            router_calls.append(t),
            orig_classify(t, utterance_id=utterance_id),
        )[1]
    )
    assistant.stream_message = (  # type: ignore[method-assign]
        lambda *a, **kw: llm_calls.append(str(a)) or iter(())
    )

    bridge.notify_wake_word_detected()
    bridge.on_command_started()
    bridge.handle_captured_voice_command(
        _make_ambient_noise_pcm(1.0, target_rms=170.0), utterance_id="utt_blank"
    )
    bridge._thread_pool.waitForDone(3000)
    app.processEvents()

    assert router_calls == []
    assert llm_calls == []
    assert machine.state == VoiceInteractionState.ORB_STANDBY
    assert "No command heard" in machine.notice_text
    assert bridge.voiceTranscript == ""

    bridge.shutdown()
    app.processEvents()
    engine.dispose()


def test_10_whisper_mixed_blank_audio_and_valid_speech_preserves_command(tmp_path: Path) -> None:
    adapter = WhisperCppSttAdapter()
    adapter._model = SimpleNamespace(
        transcribe=lambda _p: [
            SimpleNamespace(text="[BLANK_AUDIO]"),
            SimpleNamespace(text="Hey Orion, open the home screen."),
            SimpleNamespace(text="[BLANK_AUDIO]"),
        ]
    )
    wav_p = tmp_path / "mixed.wav"
    wav_p.write_bytes(pcm_to_wav_bytes(_make_tone_pcm(1.0, amplitude=1000)))

    cleaned = adapter.transcribe(wav_p)
    assert cleaned == "Hey Orion, open the home screen."

    vs = VoiceService(
        stt=adapter,
        tts=PiperTtsAdapter(),
        audio_in=PipeWireAudioInput(),
        audio_out=PipeWireAudioOutput(),
        settings=VoiceSettings(enabled=True),
    )
    res = vs.transcribe_pcm_bytes(_make_tone_pcm(1.0, amplitude=1000))
    assert res.text == "Hey Orion, open the home screen."
    assert VoiceIntentRouter().classify(res.text).kind == VoiceIntentKind.OPEN_HOME


def test_11_pre_wake_regression_preserves_opening_words_and_short_clause_pauses() -> None:
    tts = PiperTtsAdapter()
    stt = WhisperCppSttAdapter()
    listener = VoskWakeWordListener(
        phrase="hey orion", pre_roll_seconds=10.0, cooldown_seconds=0.5, silence_timeout_seconds=0.6
    )
    if not (listener.is_available() and tts.is_model_available() and stt.is_model_available()):
        pytest.skip("Vosk/Piper/Whisper models not available")

    rec = listener._ensure_recognizer()
    captured: list[bytes] = []
    listener.set_callbacks(on_command_captured=lambda pcm, _u: captured.append(pcm))

    # A. Reproduction of 'Open home screen' + 'Orion' with shared timestamps (now=10.0 / 11.0):
    # Must NOT false-wake on 'Open' or drop the beginning ('screen, or iron.' regression).
    pre_speech = _synth_piper_16k(tts, "Open home screen", scale=0.8)
    wake_speech = _synth_piper_16k(tts, "Orion", scale=0.8)
    silence = b"\x00\x00" * 4000
    for i in range(0, len(pre_speech), 4000):
        listener.process_audio_chunk(rec, pre_speech[i : i + 4000], now=10.0)
    assert listener._phase == "idle"
    for i in range(0, len(wake_speech), 4000):
        listener.process_audio_chunk(rec, wake_speech[i : i + 4000], now=11.0)
    assert listener._phase == "capturing_command"
    listener.process_audio_chunk(rec, silence, now=11.1)
    listener.process_audio_chunk(rec, silence, now=13.5)
    assert len(captured) == 1
    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tf:
        wp_a = Path(tf.name)
        tf.write(pcm_to_wav_bytes(captured[0]))
    try:
        tx_a = stt.transcribe(wp_a).lower()
        assert "open" in tx_a and "home" in tx_a
    finally:
        wp_a.unlink(missing_ok=True)

    # B. Long 6s preceding ambient trimmed + 'Open the home screen, [0.85s pause] ORION.' preserved
    captured.clear()
    listener._last_trigger_monotonic = 0.0
    bg = _make_ambient_noise_pcm(13.0, target_rms=175.0, seed=81)
    cmd_pre = _synth_piper_16k(tts, "Open the home screen", scale=0.22)
    cmd_wake = _synth_piper_16k(tts, "Orion", scale=0.22)
    wake_offset_s = 6.0 + (len(cmd_pre) / 32000.0) + 0.85
    stream_b = _mix_pcm(_mix_pcm(bg, cmd_pre, 6.0), cmd_wake, wake_offset_s)
    _feed_pcm_chunks(listener, rec, stream_b, 900.0)

    assert len(captured) == 1
    dur_b = len(captured[0]) / 32000.0
    assert 2.0 <= dur_b <= 5.5  # first ~5.5s of ambient is trimmed while paused pre-wake is kept
    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tf:
        wp_b = Path(tf.name)
        tf.write(pcm_to_wav_bytes(captured[0]))
    try:
        tx_b = stt.transcribe(wp_b).lower()
        assert "open" in tx_b and "home" in tx_b
    finally:
        wp_b.unlink(missing_ok=True)
        stt.unload()


def test_12_ambient_noise_cannot_trigger_substantive_pre_wake_speech() -> None:
    tts = PiperTtsAdapter()
    listener = VoskWakeWordListener(phrase="hey orion", pre_roll_seconds=10.0)
    if not (listener.is_available() and tts.is_model_available()):
        pytest.skip("Vosk/Piper models not available")

    rec = listener._ensure_recognizer()
    ambient_10s = _make_ambient_noise_pcm(10.0, target_rms=190.0, seed=89)
    t = _feed_pcm_chunks(listener, rec, ambient_10s, 1000.0)
    assert listener.noise_floor_rms >= 140.0

    # Extracting pre-wake utterance from a full 10s ambient buffer must yield no speech
    trimmed, active_chunks, _peak = listener._extract_pre_wake_utterance(
        list(listener._rolling_buffer)
    )
    assert trimmed == []
    assert active_chunks == 0
    assert (
        listener._has_substantive_pre_wake_speech(trimmed, active_speech_chunks=active_chunks)
        is False
    )

    # Appending standalone "Hey Orion" enters awaiting_command instead of capturing_command
    events: list[str] = []
    listener.set_callbacks(
        on_awaiting_command=lambda _s: events.append("awaiting"),
        on_command_started=lambda: events.append("started"),
    )
    _feed_pcm_chunks(listener, rec, _synth_piper_16k(tts, "Hey Orion", scale=0.22), t)
    assert "awaiting" in events
    assert "started" not in events


def test_13_dev_diagnostic_transcript_logging_opt_in_only(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _FixedStt:
        def model_path(self) -> Path:
            return tmp_path / "m.bin"

        def is_model_available(self) -> bool:
            return True

        def transcribe(self, _wav: Path) -> str:
            return "open the home thing"

        def unload(self) -> None:
            return None

    os.environ["ORION_MODEL_PROVIDER"] = "fake"
    db_path = tmp_path / "diag_log.db"
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")
    command.upgrade(cfg, "0011")
    engine = create_db_engine(db_path)
    init_database(engine, apply_wal=True)
    sf = create_session_factory(engine)
    assistant = AssistantService(
        model_provider=create_model_provider(),
        conversation_store=SqliteConversationStore(sf),
        settings_store=SqliteSettingsStore(sf),
    )
    vs = VoiceService(
        stt=_FixedStt(),
        tts=PiperTtsAdapter(),
        audio_in=PipeWireAudioInput(),
        audio_out=PipeWireAudioOutput(),
        settings=VoiceSettings(enabled=False),
    )
    app = QApplication.instance() or QApplication(["orion-diag-log"])
    bridge = OrionBridge(assistant_service=assistant, session_factory=sf, voice_service=vs)

    qb_logger = logging.getLogger("orion.ui.qt_bridge")
    qb_logger.disabled = False
    qb_logger.addHandler(caplog.handler)
    caplog.set_level(logging.INFO, logger="orion.ui.qt_bridge")

    # 1. Production default: transcript text must NOT appear in logs
    monkeypatch.delenv("ORION_VOICE_DIAGNOSTIC_TRANSCRIPTS", raising=False)
    caplog.clear()
    bridge.handle_captured_voice_command(b"\x01\x00" * 800, utterance_id="utt_prod_log")
    bridge._thread_pool.waitForDone(3000)
    app.processEvents()
    assert "TRANSCRIPTION_COMPLETED text_length=" in caplog.text
    assert "open the home thing" not in caplog.text
    assert "DIAGNOSTIC_TRANSCRIPT" not in caplog.text

    # 2. Explicit dev opt-in: diagnostic transcript IS logged for debugging failed navigation
    monkeypatch.setenv("ORION_VOICE_DIAGNOSTIC_TRANSCRIPTS", "1")
    caplog.clear()
    bridge.handle_captured_voice_command(b"\x01\x00" * 800, utterance_id="utt_dev_log")
    bridge._thread_pool.waitForDone(3000)
    app.processEvents()
    assert "DIAGNOSTIC_TRANSCRIPT intent=conversational" in caplog.text
    assert "open the home thing" in caplog.text

    bridge.shutdown()
    app.processEvents()
    engine.dispose()
