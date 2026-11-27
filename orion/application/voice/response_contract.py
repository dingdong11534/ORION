"""Typed response-contract extraction and correlation-ID error helpers for voice."""

from orion.application.contracts import AssistantResponse, MessageStatus


class VoiceResponseContractError(RuntimeError):
    """Raised when an assistant response is missing, failed, pending, or interrupted."""

    def __init__(self, message: str, *, status: MessageStatus | None = None) -> None:
        super().__init__(message)
        self.status = status


def extract_assistant_reply(response: object) -> str:
    """Validate an AssistantResponse contract and return its completed text content.

    Never assumes arbitrary objects expose `.text` or `.content`.
    """
    if not isinstance(response, AssistantResponse):
        raise VoiceResponseContractError(
            f"Unexpected assistant response type: {type(response).__name__}"
        )

    msg = response.assistant_message
    status = response.status
    if status == MessageStatus.COMPLETED:
        return (response.content or msg.content or "").strip()
    if status == MessageStatus.FAILED:
        raise VoiceResponseContractError(
            msg.error_message or "Assistant request failed.",
            status=status,
        )
    if status == MessageStatus.INTERRUPTED:
        partial = (response.content or msg.content or "").strip()
        if partial:
            return partial
        raise VoiceResponseContractError(
            "Assistant request was interrupted.",
            status=status,
        )
    if status == MessageStatus.PENDING:
        raise VoiceResponseContractError(
            "Assistant request is still pending.",
            status=status,
        )
    raise VoiceResponseContractError(f"Unhandled assistant message status: {status}")
