"""Pure deterministic voice intent classification with utterance-ID deduplication."""

import re
import threading
from dataclasses import dataclass
from enum import StrEnum

from orion.application.voice.text_cleaner import sanitize_stt_transcript


class VoiceIntentKind(StrEnum):
    """Deterministic voice command categories."""

    OPEN_HOME = "open_home"
    OPEN_CHAT = "open_chat"
    OPEN_KNOWLEDGE = "open_knowledge"
    OPEN_WORKSPACE = "open_workspace"
    OPEN_PRODUCTIVITY = "open_productivity"
    MINIMIZE_TO_ORB = "minimize_to_orb"
    SHOW_MAIN_WINDOW = "show_main_window"
    PAUSE_LISTENING = "pause_listening"
    AMBIGUOUS = "ambiguous"
    EMPTY_WAKE = "empty_wake"
    CONVERSATIONAL = "conversational"


@dataclass(frozen=True, slots=True)
class VoiceIntentResult:
    """Normalized intent classification result."""

    kind: VoiceIntentKind
    normalized_text: str
    clarification_prompt: str = ""
    is_duplicate: bool = False


_WAKE_VARIANTS = r"(?:hey|ok|okay|hi|hello)?\s*\borion\b"


def normalize_voice_transcript(text: str) -> str:
    """Normalize punctuation/case and strip ORION address phrases at start, middle, or end."""
    sanitized = sanitize_stt_transcript(text)
    cleaned = re.sub(r"[^a-z0-9\s']+", " ", sanitized.lower())
    cleaned = " ".join(cleaned.split())
    cleaned = re.sub(rf"^{_WAKE_VARIANTS}[\s,]*", "", cleaned)
    cleaned = re.sub(r"[\s,]*\borion\b$", "", cleaned)
    # Remove isolated mid-sentence vocative ", orion," if present
    cleaned = re.sub(r"\s+\borion\b\s+", " ", cleaned)
    return " ".join(cleaned.split())


_INTENT_PATTERNS: list[tuple[VoiceIntentKind, tuple[re.Pattern[str], ...]]] = [
    (
        VoiceIntentKind.OPEN_HOME,
        (
            re.compile(
                r"^(?:please\s+)?(?:open|show|go to)\s+(?:the\s+|my\s+|your\s+)?home(?:\s+screen|\s+page)?$"
            ),
            re.compile(r"^(?:please\s+)?show\s+(?:the\s+)?main\s+screen$"),
        ),
    ),
    (
        VoiceIntentKind.OPEN_CHAT,
        (
            re.compile(
                r"^(?:please\s+)?(?:open|show|go to)\s+(?:the\s+|my\s+)?(?:chat|conversations?)$"
            ),
        ),
    ),
    (
        VoiceIntentKind.OPEN_KNOWLEDGE,
        (
            re.compile(
                r"^(?:please\s+)?(?:open|show|go to)\s+(?:the\s+|my\s+)?knowledge(?:\s+base|\s+page)?$"
            ),
        ),
    ),
    (
        VoiceIntentKind.OPEN_WORKSPACE,
        (
            re.compile(
                r"^(?:please\s+)?(?:open|show|go to)\s+(?:the\s+|my\s+)?workspace(?:\s+page)?$"
            ),
        ),
    ),
    (
        VoiceIntentKind.OPEN_PRODUCTIVITY,
        (
            re.compile(
                r"^(?:please\s+)?(?:open|show|go to)\s+(?:the\s+|my\s+)?(?:productivity|tasks|habits)(?:\s+page)?$"
            ),
        ),
    ),
    (
        VoiceIntentKind.MINIMIZE_TO_ORB,
        (
            re.compile(r"^(?:please\s+)?(?:go|move)\s+(?:back\s+)?to\s+(?:the\s+)?(?:side|orb)$"),
            re.compile(r"^(?:please\s+)?minimize\s+(?:to\s+)?(?:the\s+)?orb$"),
            re.compile(r"^(?:please\s+)?stay\s+as\s+(?:an?\s+)?orb$"),
        ),
    ),
    (
        VoiceIntentKind.SHOW_MAIN_WINDOW,
        (
            re.compile(r"^(?:please\s+)?open\s+(?:the\s+|your\s+)?main\s+(?:window|screen)$"),
            re.compile(r"^(?:please\s+)?show\s+(?:the\s+)?main\s+window$"),
            re.compile(r"^(?:please\s+)?open\s+orion$"),
            re.compile(r"^open$"),
        ),
    ),
    (
        VoiceIntentKind.PAUSE_LISTENING,
        (
            re.compile(r"^(?:please\s+)?stop\s+listening$"),
            re.compile(r"^(?:please\s+)?pause\s+(?:the\s+)?(?:mic|microphone|listening)$"),
        ),
    ),
]


class VoiceIntentRouter:
    """Pure deterministic intent classifier using utterance-ID deduplication."""

    def __init__(self, *, max_seen_ids: int = 256) -> None:
        self._max_seen_ids = max(16, int(max_seen_ids))
        self._lock = threading.Lock()
        self._seen_utterance_ids: list[str] = []

    def classify(self, transcript: str, *, utterance_id: str | None = None) -> VoiceIntentResult:
        if utterance_id:
            with self._lock:
                if utterance_id in self._seen_utterance_ids:
                    return VoiceIntentResult(
                        kind=VoiceIntentKind.CONVERSATIONAL,
                        normalized_text="",
                        is_duplicate=True,
                    )
                self._seen_utterance_ids.append(utterance_id)
                if len(self._seen_utterance_ids) > self._max_seen_ids:
                    self._seen_utterance_ids.pop(0)

        sanitized = sanitize_stt_transcript(transcript)
        raw_lower = " ".join(re.sub(r"[^a-z0-9\s']+", " ", sanitized.lower()).split())
        if raw_lower in ("open orion", "please open orion"):
            norm = raw_lower
        else:
            norm = normalize_voice_transcript(sanitized)

        if not norm:
            return VoiceIntentResult(
                kind=VoiceIntentKind.EMPTY_WAKE,
                normalized_text="",
            )

        matched: list[VoiceIntentKind] = []
        for kind, patterns in _INTENT_PATTERNS:
            if any(p.match(norm) for p in patterns):
                matched.append(kind)

        if len(matched) == 1:
            return VoiceIntentResult(kind=matched[0], normalized_text=norm)
        if len(matched) > 1:
            return VoiceIntentResult(
                kind=VoiceIntentKind.AMBIGUOUS,
                normalized_text=norm,
                clarification_prompt="Could you clarify which screen or action you want?",
            )

        return VoiceIntentResult(kind=VoiceIntentKind.CONVERSATIONAL, normalized_text=norm)
