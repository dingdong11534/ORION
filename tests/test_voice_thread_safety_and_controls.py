"""Part 7 Tests: Qt Thread Safety, Stop/Cancel/Pause Controls, Feedback, and Whisper Reuse."""

import os
import threading
import time
from pathlib import Path

from alembic.config import Config
from PySide6.QtCore import QPoint, Qt, QUrl, qInstallMessageHandler
from PySide6.QtQml import QQmlApplicationEngine
from PySide6.QtQuick import QQuickItem
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from alembic import command
from orion.application.assistant_service import AssistantService
from orion.application.session import InteractionSession
from orion.application.voice.contracts import TranscriptionResult, VoiceSettings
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
from orion.infrastructure.voice.whispercpp_stt import WhisperCppSttAdapter
from orion.main import create_model_provider
from orion.ui.qt_bridge import OrionBridge


def _make_env(tmp_path: Path, *, voice_service=None, wake_word=None):
    os.environ["ORION_MODEL_PROVIDER"] = "fake"
    db_path = tmp_path / "part7.db"
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")
    command.upgrade(cfg, "0011")
    engine = create_db_engine(db_path)
    init_database(engine, apply_wal=True)
    sf = create_session_factory(engine)
    session = InteractionSession(enabled=True, wake_word=wake_word)
    machine = VoiceInteractionMachine(initial_state=VoiceInteractionState.ORB_STANDBY)
    assistant = AssistantService(
        model_provider=create_model_provider(),
        conversation_store=SqliteConversationStore(sf),
        settings_store=SqliteSettingsStore(sf),
    )
    bridge = OrionBridge(
        assistant_service=assistant,
        session_factory=sf,
        interaction_session=session,
        voice_service=voice_service,
        voice_machine=machine,
    )
    return engine, session, machine, bridge


def test_cross_thread_wake_callbacks_produce_zero_qt_thread_warnings(tmp_path: Path) -> None:
    """Background thread callbacks must marshal via QueuedConnection with zero QObject warnings."""
    qt_warnings: list[str] = []
    prev_handler = qInstallMessageHandler(
        lambda _mode, _ctx, msg: (
            qt_warnings.append(msg)
            if ("different thread" in msg or "Cannot create children" in msg or "QObject" in msg)
            else None
        )
    )
    try:
        app = QApplication.instance() or QApplication(["orion-thread-test"])

        class _StubVS(VoiceService):
            def transcribe_pcm_bytes(self, pcm_s16le: bytes, *, sample_rate: int = 16000):
                return TranscriptionResult(text="ORION open home", duration_seconds=0.5)

        vs = _StubVS(
            stt=WhisperCppSttAdapter(),
            tts=PiperTtsAdapter(),
            audio_in=PipeWireAudioInput(),
            audio_out=PipeWireAudioOutput(),
            settings=VoiceSettings(enabled=False),
        )
        engine, _session, _machine, bridge = _make_env(tmp_path, voice_service=vs)

        navs: list[str] = []
        events: list[tuple[str, str, str]] = []
        bridge.voiceNavigationRequested.connect(navs.append)
        bridge.voiceEventRecorded.connect(lambda u, e, d: events.append((u, e, d)))

        def _bg_wake_thread() -> None:
            bridge.notify_wake_word_detected()
            bridge.on_awaiting_command(8)
            bridge.on_command_started()
            bridge.handle_captured_voice_command(b"\x01\x00" * 1600, utterance_id="utt_bg_1")

        t = threading.Thread(target=_bg_wake_thread, name="test-wake-bg")
        t.start()
        t.join(timeout=3)

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and (not navs or not bridge.voiceIntentLabel):
            app.processEvents()
            time.sleep(0.03)
        bridge._thread_pool.waitForDone(3000)
        app.processEvents()

        assert navs == ["open_home"]
        event_names = [e[1] for e in events]
        assert "WAKE_DETECTED" in event_names
        assert "AWAITING_COMMAND" in event_names
        assert "COMMAND_STARTED" in event_names
        assert "COMMAND_AUDIO_COMPLETE" in event_names
        assert "TRANSCRIPTION_COMPLETED" in event_names
        assert "INTENT_RECOGNIZED" in event_names
        assert "ACTION_COMPLETED" in event_names
        assert bridge.voiceTranscript == "ORION open home"
        assert bridge.voiceIntentLabel == "open_home"
        assert qt_warnings == []

        bridge.shutdown()
        app.processEvents()
        engine.dispose()
    finally:
        qInstallMessageHandler(prev_handler)


def test_stop_controls_across_awaiting_capturing_processing_playback_and_stale_rejection(
    tmp_path: Path,
) -> None:
    """Stop works in awaiting, capturing, processing (rejects stale), and playback."""
    app = QApplication.instance() or QApplication(["orion-stop-test"])

    class _FakeWake:
        def __init__(self) -> None:
            self.running = True
            self.cancelled_calls = 0

        def is_available(self) -> bool:
            return True

        def start(self) -> None:
            self.running = True

        def stop(self) -> None:
            self.running = False

        def cancel_active_capture(self) -> bool:
            self.cancelled_calls += 1
            return True

        def pause_by_user(self) -> None:
            self.running = False

        def resume_by_user(self) -> None:
            self.running = True

    class _FakeOut(PipeWireAudioOutput):
        def __init__(self) -> None:
            super().__init__()
            self.stopped = 0

        def stop_playback(self) -> None:
            self.stopped += 1

    class _SlowVS(VoiceService):
        def transcribe_pcm_bytes(self, pcm_s16le: bytes, *, sample_rate: int = 16000):
            time.sleep(0.2)
            return TranscriptionResult(text="ORION open home", duration_seconds=0.5)

    wake = _FakeWake()
    out = _FakeOut()
    vs = _SlowVS(
        stt=WhisperCppSttAdapter(),
        tts=PiperTtsAdapter(),
        audio_in=PipeWireAudioInput(),
        audio_out=out,
        settings=VoiceSettings(enabled=True),
    )
    engine, _session, machine, bridge = _make_env(tmp_path, voice_service=vs, wake_word=wake)
    qml = QQmlApplicationEngine()
    qml.rootContext().setContextProperty("orion", bridge)
    qml.load(QUrl.fromLocalFile(str(Path("orion/ui/qml/Main.qml").resolve())))
    root = qml.rootObjects()[0]
    bridge._thread_pool.waitForDone(3000)
    app.processEvents()

    navs: list[str] = []
    bridge.voiceNavigationRequested.connect(navs.append)

    # 1. Stop during AWAITING_COMMAND via real QML headerVoiceStopButton click
    bridge.notify_wake_word_detected()
    bridge.on_awaiting_command(8)
    app.processEvents()
    stop_btn = root.findChild(QQuickItem, "headerVoiceStopButton")
    assert stop_btn is not None and stop_btn.isVisible()
    pt = stop_btn.mapToScene(
        QPoint(int(stop_btn.width() / 2), int(stop_btn.height() / 2))
    ).toPoint()
    QTest.mouseClick(root, Qt.LeftButton, Qt.NoModifier, pt)
    app.processEvents()
    assert wake.cancelled_calls >= 1
    assert machine.state == VoiceInteractionState.ORB_STANDBY
    assert "Command cancelled" in machine.notice_text

    # 2. Stop during COMMAND_PROCESSING -> stale STT/navigation result MUST be ignored!
    bridge.notify_wake_word_detected()
    bridge.on_command_started()
    bridge.handle_captured_voice_command(b"\x01\x00" * 800, utterance_id="utt_stale")
    app.processEvents()
    bridge.stopVoiceInteraction()
    bridge._thread_pool.waitForDone(3000)
    app.processEvents()
    assert navs == []  # stale result was rejected!

    # 3. Stop during RESPONDING (Piper playback)
    machine.transition(VoiceInteractionState.COMMAND_CAPTURE, reason="test")
    machine.transition(VoiceInteractionState.COMMAND_PROCESSING, reason="test")
    machine.transition(VoiceInteractionState.RESPONDING, reason="test_tts")
    bridge.stopVoiceInteraction()
    app.processEvents()
    assert out.stopped >= 1
    assert machine.state == VoiceInteractionState.ORB_STANDBY

    # 4. Pause & Resume mic
    bridge.pauseVoiceListening()
    assert wake.running is False
    assert machine.state == VoiceInteractionState.MICROPHONE_PAUSED
    bridge.resumeVoiceListening()
    assert wake.running is True
    assert machine.state == VoiceInteractionState.ORB_STANDBY

    root.close()
    bridge.shutdown()
    qml.deleteLater()
    app.processEvents()
    engine.dispose()


def test_whisper_model_not_unloaded_between_consecutive_tts_and_stt_turns() -> None:
    """Piper TTS must not evict Whisper between consecutive turns (120s idle timer owns unload)."""

    class _SpyStt:
        def __init__(self) -> None:
            self.unloads = 0

        def model_path(self) -> Path:
            return Path("/tmp/m")

        def is_model_available(self) -> bool:
            return True

        def transcribe(self, wav: Path) -> str:
            return "hello"

        def unload(self) -> None:
            self.unloads += 1

    class _SpyTts:
        def model_path(self) -> Path:
            return Path("/tmp/t")

        def is_model_available(self) -> bool:
            return True

        def synthesize_to_wav(self, text: str, wav_path: Path) -> None:
            wav_path.write_bytes(b"RIFF" + b"\x00" * 64)

        def unload(self) -> None:
            return None

    class _SpyOut:
        def is_playing(self) -> bool:
            return False

        def play_wav(self, wav_path: Path) -> None:
            return None

        def stop_playback(self) -> None:
            return None

    stt = _SpyStt()
    vs = VoiceService(
        stt=stt,
        tts=_SpyTts(),
        audio_in=PipeWireAudioInput(),
        audio_out=_SpyOut(),
        settings=VoiceSettings(enabled=True, idle_unload_seconds=120.0),
    )
    vs.transcribe_pcm_bytes(b"\x01\x00" * 1000)
    vs.speak_text("Hello there.")
    vs.transcribe_pcm_bytes(b"\x01\x00" * 1000)
    assert stt.unloads == 0
    vs.unload_idle_models()
    assert stt.unloads == 1
