"""Offline 'Hey ORION' / 'ORION' wake-word listener, rolling buffer, and local speaker verifier."""

import io
import json
import logging
import math
import os
import re
import shutil
import struct
import subprocess
import threading
import time
import uuid
import wave
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from orion.infrastructure.voice.audio_io import StreamingDcBlocker

logger = logging.getLogger(__name__)

_WAKE_BOUNDARY_RE = re.compile(r"\b(?:hey\s+)?orion\b")


def _voice_data_dir() -> Path:
    base = os.environ.get("XDG_DATA_HOME", "").strip()
    root = Path(base) if base else (Path.home() / ".local" / "share")
    return (root / "orion" / "voice").resolve()


def _normalize_phrase_text(text: str) -> str:
    cleaned = re.sub(r"[^a-z0-9\s]+", " ", (text or "").lower())
    return " ".join(cleaned.split())


def pcm_to_wav_bytes(pcm_s16le: bytes, *, sample_rate: int = 16000, channels: int = 1) -> bytes:
    """Wrap raw 16-bit PCM bytes into an in-memory WAV container."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(2)
        w.setframerate(sample_rate)
        w.writeframes(pcm_s16le)
    return buf.getvalue()


class VoskWakeWordListener:
    """Single-stream PipeWire (pw-cat) + Vosk wake-word detector with two-stage & single-utterance capture."""

    def __init__(
        self,
        *,
        model_dir: Path | None = None,
        phrase: str = "hey orion",
        cooldown_seconds: float = 2.5,
        pre_roll_seconds: float = 10.0,
        awaiting_command_seconds: float = 8.0,
        silence_timeout_seconds: float = 1.0,
        max_command_seconds: float = 20.0,
        vad_rms_threshold: float = 80.0,
        post_ack_suppress_seconds: float = 0.45,
        noise_onset_multiplier: float = 2.2,
        noise_onset_margin: float = 50.0,
        noise_endpoint_multiplier: float = 1.65,
        noise_endpoint_margin: float = 35.0,
        min_onset_chunks: int = 2,
        on_detected: Callable[[], None] | None = None,
        on_awaiting_command: Callable[[int], None] | None = None,
        on_command_started: Callable[[], None] | None = None,
        on_command_timeout: Callable[[], None] | None = None,
        on_command_captured: Callable[[bytes, str], None] | None = None,
        on_error: Callable[[str], None] | None = None,
    ) -> None:
        self._model_dir = model_dir or (_voice_data_dir() / "vosk" / "vosk-model-small-en-us-0.15")
        self._phrase = _normalize_phrase_text(phrase)
        self._cooldown_seconds = max(0.5, float(cooldown_seconds))
        self._chunk_seconds = 0.125  # 4000 bytes at 16kHz s16le mono
        self._pre_roll_chunks = max(8, int(pre_roll_seconds / self._chunk_seconds))
        self._awaiting_command_seconds = max(2.0, float(awaiting_command_seconds))
        self._silence_timeout_seconds = max(0.4, float(silence_timeout_seconds))
        self._max_command_seconds = max(3.0, float(max_command_seconds))
        self._vad_rms_threshold = float(vad_rms_threshold)
        self._post_ack_suppress_seconds = max(0.0, float(post_ack_suppress_seconds))
        self._noise_onset_multiplier = max(1.1, float(noise_onset_multiplier))
        self._noise_onset_margin = max(0.0, float(noise_onset_margin))
        self._noise_endpoint_multiplier = max(1.0, float(noise_endpoint_multiplier))
        self._noise_endpoint_margin = max(0.0, float(noise_endpoint_margin))
        self._min_onset_chunks = max(1, int(min_onset_chunks))

        self._on_detected = on_detected
        self._on_awaiting_command = on_awaiting_command
        self._on_command_started = on_command_started
        self._on_command_timeout = on_command_timeout
        self._on_command_captured = on_command_captured
        self._on_error = on_error

        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._proc: subprocess.Popen[bytes] | None = None
        self._model: Any = None
        self._running = False
        self._paused_for_ptt = False
        self._paused_by_user = False
        self._suppressed_for_tts = False
        self._tts_resume_at = 0.0

        # Audio preprocessing, startup transient guard, and adaptive noise-floor estimator
        self._dc_blocker = StreamingDcBlocker(coeff=0.995)
        self._prev_raw_mean = 0.0
        self._has_prev_raw_mean = False
        self._transient_streak = 0
        self._dc_settle_cooldown = 0
        self._idle_rms_window: deque[float] = deque(maxlen=48)
        self._steady_idle_window: deque[float] = deque(maxlen=16)
        self._noise_floor_rms: float | None = None

        # Rolling buffer holds (chunk_bytes, rms) tuples in memory only
        self._rolling_buffer: deque[tuple[bytes, float]] = deque(maxlen=self._pre_roll_chunks)
        self._phase = "idle"  # "idle" | "awaiting_command" | "capturing_command"
        self._command_chunks: list[bytes] = []
        self._command_active_chunks = 0
        self._command_peak_rms = 0.0
        self._await_ring: deque[tuple[bytes, float]] = deque(maxlen=8)
        self._await_onset_streak = 0
        self._idle_speech_hangover = 0
        self._vosk_was_active = False
        self._partial_orion_streak = 0
        self._await_started_at = 0.0
        self._saw_post_wake_silence = False
        self._last_countdown_emitted = -1
        self._capture_started_at = 0.0
        self._last_speech_at = 0.0

        self._last_trigger_monotonic = 0.0
        self._last_wake_at = ""
        self._last_init_at = ""
        self._current_rms = 0.0
        self._last_error = ""
        self._capture_status = "stopped"

    def _clear_active_state_locked(self) -> None:
        """Reset transient phase/capture buffers (caller holds self._lock)."""
        self._phase = "idle"
        self._command_chunks.clear()
        self._command_active_chunks = 0
        self._command_peak_rms = 0.0
        self._await_ring.clear()
        self._await_onset_streak = 0
        self._idle_speech_hangover = 0
        self._vosk_was_active = False
        self._partial_orion_streak = 0
        self._rolling_buffer.clear()
        self._steady_idle_window.clear()

    def _reset_stream_preprocessing(self) -> None:
        """Reset DC blocker, transient tracking, and ambient baseline on stream open."""
        self._dc_blocker.reset()
        self._prev_raw_mean = 0.0
        self._has_prev_raw_mean = False
        self._transient_streak = 0
        self._dc_settle_cooldown = 0
        self._idle_rms_window.clear()
        self._steady_idle_window.clear()
        self._noise_floor_rms = None
        self._clear_active_state_locked()

    def _compute_vad_thresholds(self) -> tuple[float, float]:
        """Return (onset_threshold, endpoint_threshold) with hysteresis from noise floor."""
        nf = self._noise_floor_rms
        if nf is None or nf < 1.0:
            onset = self._vad_rms_threshold
            endpoint = max(10.0, self._vad_rms_threshold * 0.65)
            return onset, endpoint
        onset = max(
            self._vad_rms_threshold,
            nf * self._noise_onset_multiplier + self._noise_onset_margin,
        )
        raw_endpoint = nf * self._noise_endpoint_multiplier + self._noise_endpoint_margin
        endpoint = max(self._vad_rms_threshold * 0.65, min(onset * 0.85, raw_endpoint))
        return onset, endpoint

    @property
    def speech_onset_threshold(self) -> float:
        with self._lock:
            return self._compute_vad_thresholds()[0]

    @property
    def speech_endpoint_threshold(self) -> float:
        with self._lock:
            return self._compute_vad_thresholds()[1]

    @property
    def noise_floor_rms(self) -> float:
        with self._lock:
            return self._noise_floor_rms or 0.0

    def _update_noise_floor(self, rms: float) -> None:
        """Update idle ambient noise-floor estimate without letting speech inflate it."""
        if rms < 1.0:
            return
        cur_nf = self._noise_floor_rms
        ambient_cap = 500.0 if cur_nf is None else max(500.0, cur_nf * 1.65)
        if rms <= ambient_cap:
            self._steady_idle_window.append(rms)
            self._idle_rms_window.append(rms)
        elif rms <= 1200.0:
            self._steady_idle_window.append(rms)
            if len(self._steady_idle_window) >= 14:
                lo = min(self._steady_idle_window)
                hi = max(self._steady_idle_window)
                if lo >= 1.0 and (hi / lo) <= 2.2:
                    self._idle_rms_window.extend(self._steady_idle_window)
        else:
            # Active speech (>1200 RMS) interrupts any continuous steady-ambient run
            # so speech chunks can never bootstrap a speech-level noise floor.
            self._steady_idle_window.clear()

        if self._idle_rms_window:
            vals = sorted(self._idle_rms_window)
            self._noise_floor_rms = vals[len(vals) // 2]

    def set_callbacks(
        self,
        *,
        on_detected: Callable[[], None] | None = None,
        on_awaiting_command: Callable[[int], None] | None = None,
        on_command_started: Callable[[], None] | None = None,
        on_command_timeout: Callable[[], None] | None = None,
        on_command_captured: Callable[[bytes, str], None] | None = None,
        on_error: Callable[[str], None] | None = None,
    ) -> None:
        with self._lock:
            if on_detected is not None:
                self._on_detected = on_detected
            if on_awaiting_command is not None:
                self._on_awaiting_command = on_awaiting_command
            if on_command_started is not None:
                self._on_command_started = on_command_started
            if on_command_timeout is not None:
                self._on_command_timeout = on_command_timeout
            if on_command_captured is not None:
                self._on_command_captured = on_command_captured
            if on_error is not None:
                self._on_error = on_error

    def _capture_backend(self) -> str:
        if shutil.which("pw-cat"):
            return "pipewire (pw-cat)"
        if shutil.which("arecord"):
            return "alsa (arecord)"
        return "none"

    def is_available(self) -> bool:
        try:
            import vosk  # noqa: F401
        except ImportError:
            return False
        return self._capture_backend() != "none" and self._model_dir.is_dir()

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._running

    @property
    def is_paused_by_user(self) -> bool:
        with self._lock:
            return self._paused_by_user

    def get_diagnostics(self) -> dict[str, Any]:
        with self._lock:
            thread_alive = bool(self._thread is not None and self._thread.is_alive())
            if self._paused_by_user:
                status = "paused"
            elif self._paused_for_ptt:
                status = "paused_for_ptt"
            elif self._suppressed_for_tts:
                status = "suppressed_for_tts"
            elif self._phase != "idle":
                status = self._phase
            elif self._last_error:
                status = "error"
            elif self._running and thread_alive:
                status = "listening"
            elif not self.is_available():
                status = "unavailable"
            else:
                status = self._capture_status
            model_status = (
                "loaded"
                if self._model is not None
                else ("available" if self._model_dir.is_dir() else "missing")
            )
            onset_thresh, endpoint_thresh = self._compute_vad_thresholds()
            return {
                "input_source": self._capture_backend(),
                "capture_status": status,
                "sample_rate": 16000,
                "channels": 1,
                "current_rms": round(self._current_rms, 1),
                "noise_floor_rms": round(self._noise_floor_rms or 0.0, 1),
                "onset_threshold_rms": round(onset_thresh, 1),
                "endpoint_threshold_rms": round(endpoint_thresh, 1),
                "model_status": model_status,
                "model_path": str(self._model_dir),
                "thread_alive": thread_alive,
                "command_capturing": self._phase == "capturing_command",
                "paused_by_user": self._paused_by_user,
                "last_wake_at": self._last_wake_at,
                "last_init_at": self._last_init_at,
                "last_error": self._last_error,
            }

    def start(self) -> None:
        with self._lock:
            if self._paused_by_user:
                self._capture_status = "paused"
                return
            if self._running:
                return
            if not self.is_available():
                self._capture_status = "unavailable"
                self._last_error = f"Wake-word model or capture tool missing at {self._model_dir}"
                raise RuntimeError(self._last_error)
            self._paused_for_ptt = False
            self._last_error = ""
            self._capture_status = "starting"
            self._stop_event.clear()
            self._running = True
            self._thread = threading.Thread(
                target=self._run_loop, name="orion-wake-word", daemon=True
            )
            self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        with self._lock:
            proc = self._proc
            thread = self._thread
            self._running = False
            self._clear_active_state_locked()
            self._capture_status = "paused" if self._paused_by_user else "stopped"
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=3)
        with self._lock:
            self._proc = None
            self._thread = None

    def cancel_active_capture(self) -> bool:
        """Abort awaiting_command or capturing_command and discard unfinished PCM."""
        with self._lock:
            was_active = self._phase != "idle"
            self._clear_active_state_locked()
        return was_active

    def pause_by_user(self) -> None:
        with self._lock:
            self._paused_by_user = True
        self.stop()

    def resume_by_user(self) -> None:
        with self._lock:
            self._paused_by_user = False
        if self.is_available():
            self.start()

    def pause_for_ptt(self) -> None:
        with self._lock:
            self._paused_for_ptt = True
        self.stop()

    def resume_after_ptt(self) -> None:
        with self._lock:
            self._paused_for_ptt = False
            paused_user = self._paused_by_user
        if not paused_user and self.is_available():
            self.start()

    def suppress_wake_for_playback(self, suppressed: bool) -> None:
        with self._lock:
            self._suppressed_for_tts = bool(suppressed)
            if suppressed:
                self._clear_active_state_locked()
            else:
                self._tts_resume_at = time.monotonic() + self._post_ack_suppress_seconds

    def _build_capture_cmd(self) -> list[str]:
        if shutil.which("pw-cat"):
            return [
                "pw-cat",
                "--record",
                "--raw",
                "--rate",
                "16000",
                "--channels",
                "1",
                "--format",
                "s16",
                "-",
            ]
        if shutil.which("arecord"):
            return ["arecord", "-q", "-t", "raw", "-f", "S16_LE", "-r", "16000", "-c", "1", "-"]
        raise RuntimeError("No audio capture backend found.")

    def _ensure_recognizer(self) -> Any:
        import vosk

        vosk.SetLogLevel(-1)
        if self._model is None:
            self._model = vosk.Model(str(self._model_dir))
        phrases = list({self._phrase, "orion", "[unk]"})
        grammar = json.dumps(phrases)
        return vosk.KaldiRecognizer(self._model, 16000, grammar)

    def matches_phrase(self, text: str) -> bool:
        normalized = _normalize_phrase_text(text)
        if not normalized:
            return False
        return bool(_WAKE_BOUNDARY_RE.search(normalized))

    def _classify_wake_hypothesis(self, text: str) -> tuple[bool, str]:
        """Classify a Vosk hypothesis as ``(is_wake, mode)`` while filtering onset noise.

        Final/partial non-phrase hypotheses such as ``"orion [unk]"`` or ``"[unk] orion hey"``
        often arise from speech-onset phoneme confusions (e.g. ``"Can you..."`` or ``"Open..."``)
        followed by unrelated words and are rejected here unless the full wake phrase is present.
        """
        raw = (text or "").strip().lower()
        if not raw or not self.matches_phrase(raw):
            return False, ""
        norm = _normalize_phrase_text(raw)
        if self._phrase and self._phrase in norm:
            return True, "phrase"
        if raw.endswith("[unk]"):
            return False, ""
        tokens = norm.split()
        if not tokens or tokens[-1] != "orion" or tokens[-2:] == ["orion", "orion"]:
            return False, ""
        return True, ("trailing_orion" if raw.startswith("[unk]") else "onset_orion")

    def _measure_pcm_rms(self, data: bytes) -> float:
        count = len(data) // 2
        if count == 0:
            return 0.0
        samples = struct.unpack(f"<{count}h", data[: count * 2])
        return math.sqrt(sum(s * s for s in samples) / count)

    def _consume_dc_transient(self, raw_mean: float, ac_rms: float) -> bool:
        """Detect hardware capture startup DC steps so they do not pollute buffers or noise floor."""
        dc_jump = abs(raw_mean - self._prev_raw_mean) if self._has_prev_raw_mean else 0.0
        is_large_dc = abs(raw_mean) >= 350.0 and abs(raw_mean) > ac_rms
        is_step_edge = (
            self._has_prev_raw_mean and abs(self._prev_raw_mean) >= 500.0 and dc_jump >= 1000.0
        )
        self._prev_raw_mean = raw_mean
        self._has_prev_raw_mean = True

        if is_large_dc and self._transient_streak < 14:
            self._transient_streak += 1
            self._dc_settle_cooldown = 1
            return True
        if is_step_edge or self._dc_settle_cooldown > 0:
            self._dc_settle_cooldown = max(0, self._dc_settle_cooldown - 1)
            return True
        self._transient_streak = 0
        return False

    def _extract_pre_wake_utterance(
        self, buf: list[tuple[bytes, float]]
    ) -> tuple[list[bytes], int, float]:
        """Extract only the final contiguous utterance reaching wake, plus short lead-in."""
        if not buf:
            return [], 0, 0.0
        _onset_thresh, endpoint_thresh = self._compute_vad_thresholds()
        quiet_run = 0
        found_speech = False
        earliest_speech_idx = len(buf)
        for idx in range(len(buf) - 1, -1, -1):
            _chunk, rms = buf[idx]
            if rms >= endpoint_thresh:
                found_speech = True
                earliest_speech_idx = idx
                quiet_run = 0
            elif found_speech:
                quiet_run += 1
                if quiet_run >= 16:  # >= 2.0s silence gap separates earlier unrelated audio
                    break
        if not found_speech:
            return [], 0, 0.0
        start_idx = max(0, earliest_speech_idx - 4)
        sliced = buf[start_idx:]
        active_chunks = sum(
            max(1, len(chunk) // 4000) for chunk, rms in sliced if rms >= endpoint_thresh
        )
        peak_rms = max((rms for _chunk, rms in sliced), default=0.0)
        return [chunk for chunk, _rms in sliced], active_chunks, peak_rms

    def _trim_pre_roll_utterance(self, buf: list[tuple[bytes, float]]) -> list[bytes]:
        """Trim leading silence so long sentences are preserved without dead air."""
        chunks, _active, _peak = self._extract_pre_wake_utterance(buf)
        return chunks

    def _has_substantive_pre_wake_speech(
        self, trimmed: list[bytes], *, active_speech_chunks: int | None = None
    ) -> bool:
        # Standalone "Hey ORION" has <= 6 active speech chunks (~0.75s) before match.
        # Longer active speech indicates a pre-wake command/sentence like "Open chat, ORION?".
        if active_speech_chunks is not None:
            return active_speech_chunks > 7
        return len(trimmed) > 10

    def _begin_wake_handling(self, rec: Any, now: float) -> bool:
        with self._lock:
            if self._phase != "idle":
                return False
            if (now - self._last_trigger_monotonic) < self._cooldown_seconds:
                return False
            self._last_trigger_monotonic = now
            self._last_wake_at = datetime.now(UTC).isoformat()
            trimmed, active_pre_chunks, peak_pre_rms = self._extract_pre_wake_utterance(
                list(self._rolling_buffer)
            )
            self._rolling_buffer.clear()
            self._steady_idle_window.clear()
            self._await_ring.clear()
            self._await_onset_streak = 0
            self._idle_speech_hangover = 0
            self._vosk_was_active = False
            self._partial_orion_streak = 0

            if self._has_substantive_pre_wake_speech(
                trimmed, active_speech_chunks=active_pre_chunks
            ):
                self._phase = "capturing_command"
                self._command_chunks = trimmed
                self._command_active_chunks = active_pre_chunks
                self._command_peak_rms = peak_pre_rms
                self._capture_started_at = now
                self._last_speech_at = now
                await_cb = None
                started_cb = self._on_command_started
            else:
                self._phase = "awaiting_command"
                self._command_chunks = []
                self._command_active_chunks = 0
                self._command_peak_rms = 0.0
                self._await_started_at = now
                self._saw_post_wake_silence = False
                self._last_countdown_emitted = math.ceil(self._awaiting_command_seconds)
                await_cb = self._on_awaiting_command
                started_cb = None
            detect_cb = self._on_detected

        rec.Reset()
        if detect_cb is not None:
            detect_cb()
        if started_cb is not None:
            started_cb()
        if await_cb is not None:
            await_cb(math.ceil(self._awaiting_command_seconds))
        return True

    def _finish_command_capture(self, rec: Any) -> bytes | None:
        with self._lock:
            if self._phase != "capturing_command":
                return None
            onset_thresh, _endpoint_thresh = self._compute_vad_thresholds()
            pcm_bytes = b"".join(self._command_chunks)
            has_speech = (
                bool(pcm_bytes)
                and len(pcm_bytes) >= 640
                and (
                    self._command_active_chunks >= 2
                    or self._command_peak_rms >= (onset_thresh * 1.5)
                )
            )
            self._command_chunks.clear()
            self._command_active_chunks = 0
            self._command_peak_rms = 0.0
            self._phase = "idle"
            captured_cb = self._on_command_captured
            timeout_cb = self._on_command_timeout

        rec.Reset()
        if not has_speech:
            if timeout_cb is not None:
                timeout_cb()
            return None
        if captured_cb is not None:
            captured_cb(pcm_bytes, f"utt_{uuid.uuid4().hex[:10]}")
        return pcm_bytes

    def _process_awaiting_chunk(
        self, rec: Any, filtered_data: bytes, rms: float, cur_time: float
    ) -> bool:
        timeout_cb = None
        await_cb = None
        rem_int = 0
        with self._lock:
            onset_thresh, endpoint_thresh = self._compute_vad_thresholds()
            elapsed_await = cur_time - self._await_started_at
            self._await_ring.append((filtered_data, rms))
            frame_count = max(1, len(filtered_data) // 4000)

            if rms < endpoint_thresh:
                self._saw_post_wake_silence = True
                self._await_onset_streak = 0
            elif rms >= onset_thresh:
                self._await_onset_streak += frame_count

            speech_ready = (
                elapsed_await >= self._post_ack_suppress_seconds
                and (self._saw_post_wake_silence or elapsed_await >= 0.65)
                and (
                    self._await_onset_streak >= self._min_onset_chunks
                    or (self._saw_post_wake_silence and rms >= (onset_thresh * 1.5))
                )
            )
            if speech_ready:
                ring = list(self._await_ring)
                first_idx = len(ring) - 1
                for idx in range(len(ring) - 1, -1, -1):
                    if ring[idx][1] >= endpoint_thresh:
                        first_idx = idx
                    else:
                        break
                lead_start = first_idx
                for _ in range(2):
                    if lead_start > 0 and ring[lead_start - 1][1] < endpoint_thresh:
                        lead_start -= 1
                    else:
                        break
                seed_items = ring[lead_start:]
                self._phase = "capturing_command"
                self._command_chunks = [c for c, _r in seed_items]
                self._command_active_chunks = sum(
                    max(1, len(c) // 4000) for c, r in seed_items if r >= onset_thresh
                )
                self._command_peak_rms = max((r for _c, r in seed_items), default=rms)
                self._await_ring.clear()
                self._await_onset_streak = 0
                self._capture_started_at = cur_time
                self._last_speech_at = cur_time
                started_cb = self._on_command_started
                break_to_cb = True
            else:
                started_cb = None
                break_to_cb = False

        if break_to_cb:
            if started_cb is not None:
                started_cb()
            return False

        with self._lock:
            if elapsed_await >= self._awaiting_command_seconds:
                self._clear_active_state_locked()
                timeout_cb = self._on_command_timeout
            else:
                rem_int = max(1, math.ceil(self._awaiting_command_seconds - elapsed_await))
                if rem_int != self._last_countdown_emitted:
                    self._last_countdown_emitted = rem_int
                    await_cb = self._on_awaiting_command

        if await_cb is not None:
            await_cb(rem_int)
        if timeout_cb is not None:
            rec.Reset()
            timeout_cb()
        return False

    def _process_capturing_chunk(
        self, rec: Any, filtered_data: bytes, rms: float, cur_time: float
    ) -> bool:
        with self._lock:
            onset_thresh, endpoint_thresh = self._compute_vad_thresholds()
            self._command_chunks.append(filtered_data)
            self._command_peak_rms = max(self._command_peak_rms, rms)
            if rms >= endpoint_thresh:
                self._last_speech_at = cur_time
                if rms >= onset_thresh:
                    self._command_active_chunks += max(1, len(filtered_data) // 4000)
            elapsed = cur_time - self._capture_started_at
            silence_elapsed = cur_time - self._last_speech_at
            should_finish = (
                elapsed >= self._max_command_seconds
                or silence_elapsed >= self._silence_timeout_seconds
            )
        if should_finish:
            self._finish_command_capture(rec)
        return False

    def process_audio_chunk(
        self,
        rec: Any,
        data: bytes,
        *,
        now: float | None = None,
    ) -> bool:
        """Process one 16kHz s16le PCM chunk through DC removal, adaptive VAD, and Vosk wake."""
        cur_time = time.monotonic() if now is None else now

        with self._lock:
            if self._suppressed_for_tts or self._paused_by_user or cur_time < self._tts_resume_at:
                return False
            filtered_data, raw_mean, rms = self._dc_blocker.process_chunk(data)
            self._current_rms = rms
            if self._consume_dc_transient(raw_mean, rms):
                return False
            phase = self._phase

        if phase == "awaiting_command":
            return self._process_awaiting_chunk(rec, filtered_data, rms, cur_time)

        if phase == "capturing_command":
            return self._process_capturing_chunk(rec, filtered_data, rms, cur_time)

        with self._lock:
            self._rolling_buffer.append((filtered_data, rms))
            self._update_noise_floor(rms)
            _onset_thresh, endpoint_thresh = self._compute_vad_thresholds()
            was_active = self._vosk_was_active
            prior_chunks = (
                list(self._rolling_buffer)[:-1]
                if (not was_active and rms >= endpoint_thresh)
                else []
            )
            flush_final_on_silence = False
            if rms < 1.0:
                if self._vosk_was_active and self._partial_orion_streak >= 1:
                    flush_final_on_silence = True
                if self._idle_speech_hangover > 0:
                    self._idle_speech_hangover -= 1
                if self._idle_speech_hangover == 0 and self._vosk_was_active:
                    self._vosk_was_active = False
                    self._partial_orion_streak = 0
                    should_reset = True
                else:
                    should_reset = False
                should_decode = False
            elif rms >= endpoint_thresh:
                self._idle_speech_hangover = 16  # 2.0s active decode window after speech energy
                self._vosk_was_active = True
                should_decode = True
                should_reset = False
            elif self._idle_speech_hangover > 0:
                self._idle_speech_hangover -= 1
                should_decode = True
                should_reset = False
            else:
                if self._vosk_was_active and self._partial_orion_streak >= 1:
                    flush_final_on_silence = True
                should_reset = self._vosk_was_active
                self._vosk_was_active = False
                self._partial_orion_streak = 0
                should_decode = False

        if flush_final_on_silence:
            fin_text = json.loads(rec.FinalResult() or "{}").get("text", "")
            self._partial_orion_streak = 0
            if self._classify_wake_hypothesis(fin_text)[0]:
                return self._begin_wake_handling(rec, cur_time)
            if should_reset:
                rec.Reset()
                return False

        if should_reset:
            rec.Reset()
            return False
        if not should_decode:
            return False

        # Warm Vosk with up to 2 pre-onset lead-in chunks when waking from quiet idle
        for lead_chunk, _lead_rms in prior_chunks[-2:]:
            rec.AcceptWaveform(lead_chunk)

        n_frames = max(1, len(filtered_data) // 4000)
        matched = False
        if rec.AcceptWaveform(filtered_data):
            res = json.loads(rec.Result() or "{}")
            text = res.get("text", "")
            matched = self._classify_wake_hypothesis(text)[0]
            self._partial_orion_streak = 0
        else:
            part = json.loads(rec.PartialResult() or "{}")
            partial_text = part.get("partial", "")
            is_wake_cand, mode = self._classify_wake_hypothesis(partial_text)
            if is_wake_cand:
                self._partial_orion_streak += n_frames
                if mode == "phrase":
                    required_streak = 2
                elif mode == "trailing_orion":
                    required_streak = 3
                else:
                    # Utterance-initial bare "orion" needs 4 chunks (~0.50s) so brief
                    # onset hypotheses ("Open..."/"Can you..." -> "orion" -> "[unk]") don't misfire.
                    required_streak = 4
                if self._partial_orion_streak >= required_streak:
                    matched = True
                    self._partial_orion_streak = 0
            else:
                self._partial_orion_streak = 0

        if matched:
            return self._begin_wake_handling(rec, cur_time)
        return False

    def test_microphone_rms(self, duration_seconds: float = 0.5) -> float:
        if self.is_running:
            return self.get_diagnostics()["current_rms"]
        cmd = self._build_capture_cmd()
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            target_bytes = int(16000 * 2 * max(0.1, duration_seconds))
            assert proc.stdout is not None
            data = proc.stdout.read(target_bytes)
            _filtered, _raw_mean, rms = StreamingDcBlocker().process_chunk(data)
            with self._lock:
                self._current_rms = rms
            return rms
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()

    def _run_loop(self) -> None:
        try:
            rec = self._ensure_recognizer()
            cmd = self._build_capture_cmd()
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            with self._lock:
                self._proc = proc
                self._reset_stream_preprocessing()
                self._capture_status = "listening"
                self._last_init_at = datetime.now(UTC).isoformat()

            assert proc.stdout is not None
            chunk_bytes = 4000
            while not self._stop_event.is_set():
                data = proc.stdout.read(chunk_bytes)
                if not data:
                    break
                self.process_audio_chunk(rec, data)

            if not self._stop_event.is_set() and proc.poll() not in (0, None):
                err = ""
                if proc.stderr is not None:
                    err = proc.stderr.read().decode("utf-8", errors="replace").strip()
                msg = err or f"Wake-word capture exited with code {proc.returncode}"
                with self._lock:
                    self._last_error = msg
                    self._capture_status = "error"
                if self._on_error is not None:
                    self._on_error(msg)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Wake-word listener error: %s", exc)
            with self._lock:
                self._last_error = str(exc)
                self._capture_status = "error"
            if self._on_error is not None:
                self._on_error(str(exc))
        finally:
            with self._lock:
                proc = self._proc
                self._proc = None
                self._running = False
                self._phase = "idle"
                self._command_chunks.clear()
                self._command_active_chunks = 0
                self._command_peak_rms = 0.0
                self._await_ring.clear()
                self._await_onset_streak = 0
                if self._capture_status == "listening":
                    self._capture_status = "paused" if self._paused_by_user else "stopped"
            if proc is not None and proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    proc.kill()


@dataclass(frozen=True, slots=True)
class SpeakerVerificationStatus:
    """Honest status of local owner speaker verification."""

    enrolled: bool
    reason: str


class LocalSpeakerVerifier:
    """Explicit local speaker verifier (disabled by default until owner enrolls)."""

    def __init__(self, *, voiceprint_path: Path | None = None, threshold: float = 0.92) -> None:
        self._path = voiceprint_path or (_voice_data_dir() / "owner_voiceprint.json")
        self._threshold = threshold

    def is_enrolled(self) -> bool:
        if not self._path.is_file():
            return False
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            vec = data.get("profile")
            return isinstance(vec, list) and len(vec) == 8
        except (OSError, json.JSONDecodeError, ValueError):
            return False

    def status(self) -> SpeakerVerificationStatus:
        if self.is_enrolled():
            return SpeakerVerificationStatus(
                enrolled=True,
                reason="Owner voiceprint enrolled locally.",
            )
        return SpeakerVerificationStatus(
            enrolled=False,
            reason="Voice unlock disabled: no enrolled owner voiceprint (use manual Unlock).",
        )

    def enroll_from_pcm(self, pcm_s16le: bytes) -> None:
        vec = self._extract_features(pcm_s16le)
        if vec is None:
            raise ValueError("Sample too quiet or short for voiceprint enrollment.")
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._path.write_text(json.dumps({"profile": vec}), encoding="utf-8")
        self._path.chmod(0o600)

    def verify_owner(self, audio_sample: bytes) -> bool:
        if not self.is_enrolled():
            return False
        data = json.loads(self._path.read_text(encoding="utf-8"))
        ref = [float(x) for x in data["profile"]]
        cand = self._extract_features(audio_sample)
        if cand is None:
            return False
        dot = sum(a * b for a, b in zip(ref, cand, strict=True))
        norm_a = math.sqrt(sum(a * a for a in ref))
        norm_b = math.sqrt(sum(b * b for b in cand))
        if norm_a == 0.0 or norm_b == 0.0:
            return False
        return (dot / (norm_a * norm_b)) >= self._threshold

    @staticmethod
    def _extract_features(pcm_s16le: bytes) -> list[float] | None:
        if len(pcm_s16le) < 3200:
            return None
        count = len(pcm_s16le) // 2
        samples = struct.unpack(f"<{count}h", pcm_s16le[: count * 2])
        rms = math.sqrt(sum(s * s for s in samples) / count)
        if rms < 50.0:
            return None
        bands = [0.0] * 8
        step = max(1, count // 8)
        for idx in range(8):
            seg = samples[idx * step : (idx + 1) * step]
            if not seg:
                continue
            seg_rms = math.sqrt(sum(s * s for s in seg) / len(seg))
            bands[idx] = seg_rms / (rms + 1e-6)
        return bands
