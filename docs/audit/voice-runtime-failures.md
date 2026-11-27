# ORION Voice Runtime Failures Audit (Part 0)

Branch: `voice-refactor` (from `f9ef104`)

## 1. `QObject: Cannot create children for a parent that is in a different thread.`

- **Reproduced Warning:**
  `QObject: Cannot create children for a parent that is in a different thread. (Parent is OrionBridge(...), parent's thread is QThread(...), current thread is QThread(...))`
- **Actual Call Path:**
  `VoskWakeWordListener._run_loop()` (background thread `orion-wake-word`)
  → `VoskWakeWordListener._finish_command_capture()` (`orion/infrastructure/voice/wake_word.py`)
  → `OrionBridge.handle_captured_voice_command()` (`orion/ui/qt_bridge.py:2385`)
  → `OrionBridge._start_worker()` (`orion/ui/qt_bridge.py:988`)
  → `WorkerSignals(parent=self)` (`orion/ui/qt_bridge.py:1001`)
- **Root Cause:**
  `OrionBridge` is owned by the Qt GUI main thread. `VoskWakeWordListener` invokes `on_command_captured`, `on_detected`, `on_awaiting_command`, `on_command_timeout`, and `on_error` directly on the `orion-wake-word` Python thread. Calling `_start_worker()` on that thread creates `WorkerSignals(parent=self)` with a cross-thread QObject parent and mutates `_active_workers` / `_is_busy` off the Qt thread.

## 2. Stop Button Failures

- **Actual QML Controls:**
  - `Main.qml:778-790` (`orbMicButton`): Only checks `orion.voiceState === "recording"` (manual push-to-talk) and calls `stopVoiceRecording()` or `startVoiceRecording()`.
  - `Main.qml:482-539` (`persistentMicBar`): Only has `Pause Mic` (`toggleVoiceListening()`) and `Mute` (`setTtsMuted()`), with **no Stop control**.
  - `qt_bridge.py:2069` (`cancelVoiceRecording`) & `2092` (`stopSpeaking`): Only act on `VoiceService` push-to-talk or TTS; neither cancels `VoskWakeWordListener` `awaiting_command`/`capturing_command`, nor invalidates active voice utterance IDs / `CancellationToken` during Whisper transcription or assistant processing.
- **Root Cause:**
  Stop controls were wired only to manual push-to-talk (`voiceState === "recording"`), ignoring `AWAITING_COMMAND`, `COMMAND_CAPTURE`, `COMMAND_PROCESSING`, and `RESPONDING` phases of the voice-first pipeline.

## 3. Lack of Real-Time Interaction Feedback & Transcript Visibility

- **Actual Call Path:**
  `VoskWakeWordListener` → `VoiceInteractionMachine` → `voiceMachineChanged` → `Main.qml` (`micShortBadge`, `micStatusText`).
- **Root Cause:**
  1. No unified event/stage feed (`WAKE_DETECTED`, `AWAITING_COMMAND`, `COMMAND_STARTED`, `COMMAND_AUDIO_COMPLETE`, `TRANSCRIPTION_STARTED`, `TRANSCRIPTION_COMPLETED`, `INTENT_RECOGNIZED`, `ACTION_STARTED`, `ACTION_COMPLETED`, `ASSISTANT_PROCESSING`, `ASSISTANT_RESPONSE_READY`, `TTS_STARTED`, `TTS_COMPLETED`, `COMMAND_CANCELLED`, `RETURNED_TO_STANDBY`) carrying one interaction/utterance ID.
  2. `lastVoiceCommand` is only emitted *after* the entire turn completes (`voice_command_done`), so the user sees no transcript immediately after Whisper finishes, no intent label, and no action confirmation.

## 4. Unreliable Command Execution & Silent Failures

- **Root Cause:**
  1. Cross-thread `_start_worker()` violation and lack of queued signal handoff from `orion-wake-word` to `OrionBridge`.
  2. Worker exceptions or empty/short Whisper outputs are not surfaced with stage-by-stage correlation IDs in the orb/header.
  3. No explicit cancellation token / invalidated utterance-ID guard prevents stale post-cancel worker results from executing navigation or TTS.

## 5. Repeated Whisper Model Reloads (`whisper_init_from_file_with_params_no_state`)

- **Actual Call Path:**
  `VoiceService.transcribe_pcm_bytes()` (`voice_service.py:232`) → loads `WhisperCppSttAdapter` → `VoiceService._speak_if_enabled()` → `VoiceService.speak_text()` (`voice_service.py:286`) calls `self._stt.unload()`.
- **Root Cause:**
  `VoiceService.speak_text()` unconditionally calls `self._stt.unload()` on every spoken response, evicting `ggml-tiny.en.bin` (`~77 MB`) from memory immediately after every turn so the next command must reload Whisper from disk.
