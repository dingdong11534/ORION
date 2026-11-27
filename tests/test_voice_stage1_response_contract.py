"""Stage 1 Regression Tests: AssistantResponse contract and correlation-ID error reporting."""

import logging
import os
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest
from alembic.config import Config
from PySide6.QtWidgets import QApplication

from alembic import command
from orion.application.assistant_service import AssistantService
from orion.application.contracts import AssistantResponse, MessageStatus, PersistedMessage
from orion.application.voice.contracts import TranscriptionResult, VoiceSettings
from orion.application.voice.response_contract import (
    VoiceResponseContractError,
    extract_assistant_reply,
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


def _make_msg(
    status: MessageStatus, content: str | None = None, err: str | None = None
) -> PersistedMessage:
    now = datetime.now(UTC)
    return PersistedMessage(
        id="msg_1",
        conversation_id="conv_1",
        client_request_id="req_1",
        sequence_number=2,
        role="assistant",
        status=status,
        content=content,
        error_message=err,
        created_at=now,
        updated_at=now,
    )


def test_assistant_response_has_no_text_attr_and_contract_handles_all_statuses() -> None:
    now = datetime.now(UTC)
    user_msg = PersistedMessage(
        id="msg_u",
        conversation_id="conv_1",
        client_request_id="req_1",
        sequence_number=1,
        role="user",
        status=MessageStatus.COMPLETED,
        content="Explain binary search",
        error_message=None,
        created_at=now,
        updated_at=now,
    )
    completed = AssistantResponse(
        conversation_id="conv_1",
        client_request_id="req_1",
        user_message=user_msg,
        assistant_message=_make_msg(MessageStatus.COMPLETED, "Binary search halves the range."),
        status=MessageStatus.COMPLETED,
        is_new=True,
        content="Binary search halves the range.",
    )
    # Reproduce confirmed Finding 1: AssistantResponse does NOT expose .text
    with pytest.raises(AttributeError):
        _ = completed.text  # type: ignore[attr-defined]

    assert extract_assistant_reply(completed) == "Binary search halves the range."

    failed = AssistantResponse(
        conversation_id="conv_1",
        client_request_id="req_1",
        user_message=user_msg,
        assistant_message=_make_msg(MessageStatus.FAILED, None, "Ollama timeout"),
        status=MessageStatus.FAILED,
        is_new=True,
        content="",
    )
    with pytest.raises(VoiceResponseContractError, match="Ollama timeout"):
        extract_assistant_reply(failed)

    pending = AssistantResponse(
        conversation_id="conv_1",
        client_request_id="req_1",
        user_message=user_msg,
        assistant_message=_make_msg(MessageStatus.PENDING, None),
        status=MessageStatus.PENDING,
        is_new=True,
        content="",
    )
    with pytest.raises(VoiceResponseContractError, match="pending"):
        extract_assistant_reply(pending)

    interrupted = AssistantResponse(
        conversation_id="conv_1",
        client_request_id="req_1",
        user_message=user_msg,
        assistant_message=_make_msg(MessageStatus.INTERRUPTED, None),
        status=MessageStatus.INTERRUPTED,
        is_new=True,
        content="",
    )
    with pytest.raises(VoiceResponseContractError, match="interrupted"):
        extract_assistant_reply(interrupted)

    with pytest.raises(VoiceResponseContractError, match="Unexpected assistant response type"):
        extract_assistant_reply({"text": "not a contract"})


def test_voice_command_uses_assistant_message_content_and_logs_correlation_id(
    tmp_path: Path, caplog
) -> None:
    os.environ["ORION_MODEL_PROVIDER"] = "fake"
    db_path = tmp_path / "stage1.db"
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")
    command.upgrade(cfg, "0011")
    engine = create_db_engine(db_path)
    init_database(engine, apply_wal=True)
    sf = create_session_factory(engine)

    app = QApplication.instance() or QApplication(["orion-stage1"])
    assistant = AssistantService(
        model_provider=create_model_provider(),
        conversation_store=SqliteConversationStore(sf),
        settings_store=SqliteSettingsStore(sf),
    )

    class _StubVoiceService(VoiceService):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.phrases = ["ORION explain binary search", "ORION explain merge sort"]

        def transcribe_pcm_bytes(
            self, pcm_s16le: bytes, *, sample_rate: int = 16000
        ) -> TranscriptionResult:
            return TranscriptionResult(text=self.phrases.pop(0), duration_seconds=1.0)

    vs = _StubVoiceService(
        stt=WhisperCppSttAdapter(),
        tts=PiperTtsAdapter(),
        audio_in=PipeWireAudioInput(),
        audio_out=PipeWireAudioOutput(),
        settings=VoiceSettings(enabled=False),
    )
    bridge = OrionBridge(assistant_service=assistant, session_factory=sf, voice_service=vs)

    results: list[tuple[str, str]] = []
    bridge.voiceCommandResult.connect(lambda cmd, resp: results.append((cmd, resp)))

    bridge.handle_captured_voice_command(b"\x01\x00" * 1000)
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline and not results:
        app.processEvents()
        time.sleep(0.05)

    assert len(results) == 1
    assert results[0][0] == "ORION explain binary search"
    assert results[0][1] != ""
    assert "Unable to process request" not in results[0][1]

    # Now verify original exception + correlation ID logging on failure
    errors: list[tuple[str, str]] = []
    bridge.voiceError.connect(lambda code, msg: errors.append((code, msg)))

    def _boom(*_args, **_kwargs):
        raise RuntimeError("Simulated backend crash XYZ")

    assistant.stream_message = _boom  # type: ignore[method-assign]
    qb_logger = logging.getLogger("orion.ui.qt_bridge")
    qb_logger.disabled = False
    qb_logger.addHandler(caplog.handler)
    caplog.set_level(logging.ERROR, logger="orion.ui.qt_bridge")
    bridge.handle_captured_voice_command(b"\x01\x00" * 1000)
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline and not errors:
        app.processEvents()
        time.sleep(0.05)

    assert len(errors) == 1
    assert "Diagnostic reference:" in errors[0][1]
    assert "Simulated backend crash XYZ" not in errors[0][1]
    assert "Simulated backend crash XYZ" in caplog.text

    bridge.shutdown()
    del bridge
    engine.dispose()
