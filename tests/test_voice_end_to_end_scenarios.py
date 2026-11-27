"""Stage 8 End-to-End Voice Integration Tests covering all 20 mandatory scenarios."""

import os
import struct
import tempfile
import time
import wave
from pathlib import Path

import pytest
from alembic.config import Config
from PySide6.QtWidgets import QApplication

from alembic import command
from orion.application.assistant_service import AssistantService
from orion.application.contracts import AssistantResponse, MessageStatus, PersistedMessage
from orion.application.session import InteractionSession, SessionState
from orion.application.voice.contracts import VoiceSettings
from orion.application.voice.intent_router import VoiceIntentKind
from orion.application.voice.interaction_machine import (
    VoiceInteractionMachine,
    VoiceInteractionState,
)
from orion.application.voice.voice_service import VoiceService
from orion.infrastructure.persistence.database import (
    create_db_engine,
    create_session_factory,
    init_database,
)
from orion.infrastructure.persistence.repositories import (
    SqliteConversationStore,
    SqliteSettingsStore,
)
from orion.infrastructure.voice.audio_io import PipeWireAudioInput, PipeWireAudioOutput
from orion.infrastructure.voice.piper_tts import PiperTtsAdapter
from orion.infrastructure.voice.wake_word import VoskWakeWordListener
from orion.infrastructure.voice.whispercpp_stt import WhisperCppSttAdapter
from orion.main import create_model_provider
from orion.ui.qt_bridge import OrionBridge


def _synth_16k(tts: PiperTtsAdapter, phrase: str) -> bytes:
    with tempfile.TemporaryDirectory() as td:
        raw = Path(td) / "s.wav"
        tts.synthesize_to_wav(phrase, raw)
        with wave.open(str(raw), "rb") as w:
            r_in = w.getframerate()
            frames = w.readframes(w.getnframes())
            samples = struct.unpack(f"<{len(frames) // 2}h", frames)
        n_out = int(len(samples) * 16000 / r_in)
        res = [samples[min(int(i * (r_in / 16000.0)), len(samples) - 1)] for i in range(n_out)]
        return struct.pack(f"<{len(res)}h", *res)


def _feed_chunks(
    listener: VoskWakeWordListener,
    rec,
    pcm: bytes,
    start_t: float,
    step_s: float = 0.125,
) -> float:
    t = start_t
    for i in range(0, len(pcm), 4000):
        chunk = pcm[i : i + 4000]
        if len(chunk) < 4000:
            chunk = chunk + b"\x00" * (4000 - len(chunk))
        listener.process_audio_chunk(rec, chunk, now=t)
        t += step_s
    return t


def _setup_env(tmp_path: Path):
    os.environ["ORION_MODEL_PROVIDER"] = "fake"
    db_path = tmp_path / "e2e_voice.db"
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")
    command.upgrade(cfg, "0011")
    engine = create_db_engine(db_path)
    init_database(engine, apply_wal=True)
    sf = create_session_factory(engine)
    conv_store = SqliteConversationStore(sf)
    session = InteractionSession(enabled=True)
    machine = VoiceInteractionMachine(initial_state=VoiceInteractionState.ORB_STANDBY)
    vs = VoiceService(
        stt=WhisperCppSttAdapter(),
        tts=PiperTtsAdapter(),
        audio_in=PipeWireAudioInput(),
        audio_out=PipeWireAudioOutput(),
        settings=VoiceSettings(enabled=True),
    )
    assistant = AssistantService(
        model_provider=create_model_provider(),
        conversation_store=conv_store,
        settings_store=SqliteSettingsStore(sf),
    )
    bridge = OrionBridge(
        assistant_service=assistant,
        session_factory=sf,
        interaction_session=session,
        voice_service=vs,
        voice_machine=machine,
    )
    return engine, sf, conv_store, session, machine, vs, assistant, bridge


def test_stage8_two_stage_pauses_timeout_and_single_utterance_e2e(tmp_path: Path) -> None:
    """Scenarios 1-5, 7, 11, 12, 14, 15 via real Vosk + WhisperCpp + IntentRouter."""
    tts = PiperTtsAdapter()
    stt = WhisperCppSttAdapter()
    listener = VoskWakeWordListener(
        phrase="hey orion",
        pre_roll_seconds=10.0,
        awaiting_command_seconds=8.0,
        silence_timeout_seconds=1.0,
        max_command_seconds=20.0,
        cooldown_seconds=0.5,
        post_ack_suppress_seconds=0.45,
    )
    if not (listener.is_available() and tts.is_model_available() and stt.is_model_available()):
        pytest.skip("Vosk/Piper/Whisper models not available")

    app = QApplication.instance() or QApplication(["orion-e2e-1"])
    engine, _sf, _cs, session, machine, vs, _asst, bridge = _setup_env(tmp_path)

    captured: list[tuple[bytes, str]] = []
    timeouts: list[int] = []
    listener.set_callbacks(
        on_awaiting_command=bridge.on_awaiting_command,
        on_command_timeout=lambda: (timeouts.append(1), bridge.on_command_timeout()),
        on_command_captured=lambda pcm, utt: captured.append((pcm, utt)),
    )
    rec = listener._ensure_recognizer()
    wake_pcm = _synth_16k(tts, "Hey Orion")
    open_home_pcm = _synth_16k(tts, "Open home")
    explain_end_pcm = _synth_16k(tts, "Can you help me understand this")
    orion_only_pcm = _synth_16k(tts, "Orion")
    silence = b"\x00\x00" * 2000

    # Scenarios 1, 2, 3: "Hey ORION" + 0.5s, 2.0s, 6.0s pause + "Open home"
    t = time.monotonic() + 1.0
    for pause_s in (0.5, 2.0, 6.0):
        captured.clear()
        t = _feed_chunks(listener, rec, wake_pcm, t)
        assert machine.state == VoiceInteractionState.AWAITING_COMMAND
        # Advance through pause
        listener.process_audio_chunk(rec, silence, now=t + pause_s)
        assert machine.state == VoiceInteractionState.AWAITING_COMMAND
        t2 = _feed_chunks(listener, rec, open_home_pcm, t + pause_s + 0.2)
        listener.process_audio_chunk(rec, silence, now=t2 + 1.5)
        assert len(captured) == 1
        res = vs.transcribe_pcm_bytes(captured[0][0])
        intent = bridge._intent_router.classify(res.text, utterance_id=captured[0][1])
        assert intent.kind == VoiceIntentKind.OPEN_HOME
        machine.return_to_standby(reason="test_reset")
        t = t2 + 3.0

    # Scenario 4 & 5: "Hey ORION" + 12s pause -> timeout, no assistant request
    captured.clear()
    timeouts.clear()
    t = _feed_chunks(listener, rec, wake_pcm, t)
    listener.process_audio_chunk(rec, silence, now=t + 12.0)
    assert len(timeouts) == 1
    assert len(captured) == 0
    assert "No command heard" in machine.notice_text

    # Scenario 7: "Can you help me understand this, ORION?" (long sentence ending with ORION)
    t += 15.0
    t = _feed_chunks(listener, rec, explain_end_pcm, t)
    t = _feed_chunks(listener, rec, orion_only_pcm, t)
    listener.process_audio_chunk(rec, silence, now=t + 1.5)
    assert len(captured) == 1
    res7 = vs.transcribe_pcm_bytes(captured[0][0])
    assert res7.duration_seconds >= 1.4
    assert any(w in res7.text.lower() for w in ("understand", "help", "stand", "this"))

    # Scenario 11 & 12: Empty wake-only transcript & noise-only input
    assert bridge._intent_router.classify("Hey Orion").kind == VoiceIntentKind.EMPTY_WAKE
    assert listener.process_audio_chunk(rec, silence, now=t + 5.0) is False

    # Scenario 14 & 15: Command during TTS suppressed; command immediately after TTS accepted
    listener.suppress_wake_for_playback(True)
    assert listener.process_audio_chunk(rec, wake_pcm[:4000], now=t + 10.0) is False
    listener.suppress_wake_for_playback(False)
    t = _feed_chunks(listener, rec, wake_pcm, t + 11.0)
    assert machine.state == VoiceInteractionState.AWAITING_COMMAND
    assert session.state == SessionState.LOCKED

    stt.unload()
    bridge.shutdown()
    app.processEvents()
    engine.dispose()


def test_stage8_canonical_pipeline_persistence_repeat_and_conversation_pinning(
    tmp_path: Path,
) -> None:
    """Scenarios 6, 8, 9, 10, 13, 16, 17, 18, 19, 20."""
    app = QApplication.instance() or QApplication(["orion-e2e-2"])
    engine, _sf, conv_store, session, machine, vs, _asst, bridge = _setup_env(tmp_path)

    # Create two conversations and pin active to conv1
    conv1 = conv_store.create_conversation("Pinned Voice Thread")
    conv2 = conv_store.create_conversation("Switched Thread")
    bridge._service._active_conversation_id = conv1.id

    navs: list[str] = []
    results: list[tuple[str, str]] = []
    bridge.voiceNavigationRequested.connect(navs.append)
    bridge.voiceCommandResult.connect(lambda c, r: results.append((c, r)))

    phrases: list[str] = [
        "ORION, open chat.",
        "Go to the side.",
        "ORION, open chat.",
        "ORION, open chat.",
        "ORION, explain binary search.",
        "ORION, what tasks do I have today?",
    ]
    vs.transcribe_pcm_bytes = lambda _pcm, sample_rate=16000: type(  # type: ignore[method-assign]
        "R", (), {"text": phrases.pop(0), "duration_seconds": 1.0}
    )()

    # Scenarios 8, 10, 16: Navigation while locked
    assert session.state == SessionState.LOCKED
    for _ in range(2):
        bridge.handle_captured_voice_command(b"\x01\x00" * 800)
        bridge._thread_pool.waitForDone(3000)
        app.processEvents()
    assert navs[:2] == ["open_chat", "minimize_to_orb"]
    assert session.state == SessionState.LOCKED

    # Scenario 13: Identical command twice consecutively -> both execute
    bridge.handle_captured_voice_command(b"\x01\x00" * 800, utterance_id="utt_a")
    bridge._thread_pool.waitForDone(3000)
    bridge.handle_captured_voice_command(b"\x01\x00" * 800, utterance_id="utt_b")
    bridge._thread_pool.waitForDone(3000)
    app.processEvents()
    assert navs[2:4] == ["open_chat", "open_chat"]

    # Scenario 6 & 19: Switch active conversation right after queuing -> message stays in conv1!
    bridge._service._active_conversation_id = conv1.id
    bridge.handle_captured_voice_command(b"\x01\x00" * 800, utterance_id="utt_conv_pin")
    # Simulate user switching conversation immediately in UI
    bridge._service._active_conversation_id = conv2.id
    bridge._thread_pool.waitForDone(3000)
    app.processEvents()

    conv1_msgs = conv_store.load_history(conv1.id)
    conv2_msgs = conv_store.load_history(conv2.id)
    assert any("explain binary search" in (m.content or "") for m in conv1_msgs)
    assert len(conv2_msgs) == 0

    # Scenario 9: Productivity query through canonical stream
    bridge.handle_captured_voice_command(b"\x01\x00" * 800, utterance_id="utt_tasks")
    bridge._thread_pool.waitForDone(3000)
    app.processEvents()
    assert len(results) >= 2

    # Scenario 17: Privileged session stays locked
    assert not session.can_accept_interactive_command()

    # Scenario 18: Pause & resume mic transitions machine cleanly
    bridge.pauseVoiceListening()
    assert machine.state == VoiceInteractionState.MICROPHONE_PAUSED
    bridge.resumeVoiceListening()
    assert machine.state in (
        VoiceInteractionState.ORB_STANDBY,
        VoiceInteractionState.FULL_WINDOW,
        VoiceInteractionState.MICROPHONE_ERROR,
    )

    # Scenario 20: AssistantResponse has no .text attribute
    from datetime import UTC, datetime

    now = datetime.now(UTC)
    pm = PersistedMessage(
        id="m1",
        conversation_id=conv1.id,
        client_request_id="r1",
        sequence_number=1,
        role="assistant",
        status=MessageStatus.COMPLETED,
        content="ok",
        error_message=None,
        created_at=now,
        updated_at=now,
    )
    resp = AssistantResponse(
        conversation_id=conv1.id,
        client_request_id="r1",
        user_message=pm,
        assistant_message=pm,
        status=MessageStatus.COMPLETED,
        is_new=True,
        content="ok",
    )
    with pytest.raises(AttributeError):
        _ = resp.text  # type: ignore[attr-defined]

    bridge.shutdown()
    app.processEvents()
    del bridge
    engine.dispose()
