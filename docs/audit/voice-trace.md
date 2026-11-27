# ORION Voice Pipeline Audit Trace (Stage 0)

Branch: `voice-refactor` (from `milestone-4.14-foundation` @ `4691a39`)

## 1. Current End-to-End Execution Path

1. **Application Startup (`orion/main.py`):**
   - Instantiates `LocalSpeakerVerifier` and `VoskWakeWordListener(phrase="hey orion")` (`orion/main.py:258-259`).
   - Instantiates `VoiceInteractionMachine` (`orion/main.py:260-266`) and `InteractionSession` (`orion/main.py:267-271`), which immediately starts `VoskWakeWordListener` if `enabled=True` and `is_available()`.
   - Instantiates `VoiceService` with `WhisperCppSttAdapter`, `PiperTtsAdapter`, `PipeWireAudioInput`, `PipeWireAudioOutput`, `HeavyWorkGate`, `on_ptt_active_changed`, and `on_tts_active_changed` (`orion/main.py:286-294`).
   - Instantiates `OrionBridge` (`orion/main.py:345-359`) and wires `wake_word_listener.set_callbacks(on_detected=..., on_command_captured=bridge.handle_captured_voice_command, on_error=...)` (`orion/main.py:382-386`).

2. **Microphone Capture & Wake Detection (`orion/infrastructure/voice/wake_word.py`):**
   - `VoskWakeWordListener._run_loop()` spawns `pw-cat --record --raw --rate 16000 --channels 1 --format s16 -`.
   - `process_audio_chunk()` appends `4000`-byte (`0.125 s`) chunks to `self._rolling_buffer` (`maxlen=28` -> `3.5 s`) and feeds them to `KaldiRecognizer` with grammar `["hey orion", "orion", "[unk]"]`.
   - On `matches_phrase()`, `_begin_command_capture()` snapshots `_rolling_buffer`, sets `_capturing_command = True`, and calls `on_detected()`.
   - Subsequent chunks collect in `_command_chunks` until RMS VAD silence (`1.2 s` if post-wake speech seen, **`1.8 s` if no post-wake speech seen**) or `max_command_seconds` (`10.0 s`).
   - `_finish_command_capture()` invokes `on_command_captured(pcm_bytes)` -> `OrionBridge.handle_captured_voice_command(pcm_bytes)`.

3. **Command Processing & Assistant Dispatch (`orion/ui/qt_bridge.py`):**
   - `handle_captured_voice_command()` (`qt_bridge.py:2320-2380`) runs `_run()` on `QThreadPool`.
   - Calls `VoiceService.transcribe_pcm_bytes(pcm_s16le)` -> `WhisperCppSttAdapter.transcribe()`.
   - Calls `VoiceIntentRouter.classify(transcript)` (`intent_router.py:114-149`).
   - Navigation intents emit `voiceNavigationRequested` and call `_speak_if_enabled()`.
   - Conversational intents call `self._service.send_message(intent.normalized_text)` (`qt_bridge.py:2372`) and read `assistant_resp.text` (`qt_bridge.py:2373`).

4. **UI & Presentation (`orion/ui/qml/Main.qml`, `OrionState.qml`):**
   - `OrionState.qml` connects `onWakeWordDetected`, `onVoiceNavigationRequested`, `onVoiceCommandResult`.
   - `Main.qml` renders `persistentMicBar` and `orionOrbWindow`.

---

## 2. Current Component Ownership Map

| Responsibility | Current Owner(s) | Notes / Duplication |
|---|---|---|
| Microphone capture (wake) | `VoskWakeWordListener._run_loop` (`pw-cat`) | Separate from `PipeWireAudioInput` |
| Microphone capture (PTT) | `PipeWireAudioInput` (`pw-record`) | Pauses wake listener via `on_ptt_active_changed` |
| Audio buffering | `VoskWakeWordListener._rolling_buffer` + `_command_chunks` | Only 3.5 s pre-roll |
| Wake detection | `VoskWakeWordListener.process_audio_chunk` | Coupled to segmentation & capture |
| Speech segmentation | `VoskWakeWordListener.process_audio_chunk` | Immediate capture; 1.8 s cutoff breaks two-stage |
| Interaction state | `VoiceInteractionMachine` + `VoskWakeWordListener._capturing_command` + `OrionBridge._voice_state` | Multiple overlapping state flags |
| Security state | `InteractionSession` | Independent (`LOCKED`/`UNLOCKED`) |
| Capture timeouts | `VoskWakeWordListener` (`1.2 s` / `1.8 s` / `10.0 s`) | No `AWAITING_COMMAND` 8 s window |
| Transcription | `VoiceService.transcribe_pcm_bytes` / `stop_recording_and_transcribe` -> `WhisperCppSttAdapter` | Serialized via `HeavyWorkGate` |
| Intent classification | `VoiceIntentRouter.classify` | Has `2.5 s` text-based dedup that drops repeated commands |
| Assistant requests (typed) | `OrionBridge.sendMessageWithScopeAndRequestId` -> `AssistantService.stream_message` | Passes scope, doc IDs, references, productivity callbacks |
| Assistant requests (voice) | `OrionBridge.handle_captured_voice_command` -> `AssistantService.send_message` | Bypasses scope, refs, productivity callbacks; reads `.text` |
| Navigation | `OrionState.qml` (`onVoiceNavigationRequested`) | Clean QML handler |
| TTS | `VoiceService.speak_text` -> `PiperTtsAdapter` + `PipeWireAudioOutput` | Suppresses wake via `on_tts_active_changed` |
| UI updates | `OrionBridge` signals + `Main.qml` / `SettingsPage.qml` | Missing `AWAITING_COMMAND` countdown & unified phase |

---

## 3. Confirmed Findings

1. **Finding 1 — `AssistantResponse` contract mismatch (`qt_bridge.py:2373` vs `contracts.py:242-250`):**
   - `AssistantResponse` has `assistant_message: PersistedMessage` (`assistant_message.content`, `assistant_message.status`, `assistant_message.error_message`), **not** `.text`. Accessing `assistant_resp.text` raises `AttributeError` on every conversational voice request, and the broad `except Exception` turns it into `"Unable to process request: ..."`.
2. **Finding 2 — Missing two-stage interaction (`wake_word.py:276-331`):**
   - `_begin_command_capture()` immediately enters command capture and aborts after `1.8 s` of post-wake silence (`not self._saw_post_wake_speech and silence_elapsed >= 1.8`), so `"Hey ORION"` -> 2 s pause -> `"Open home"` fails. There is no `AWAITING_COMMAND` state (~8 s window with countdown).
3. **Finding 3 — Divergent assistant request paths (`qt_bridge.py:1280-1342` vs `qt_bridge.py:2372`):**
   - Typed chat uses `AssistantService.stream_message()` with `KnowledgeScope`, `selected_document_ids`, `on_references`, `on_productivity_action`, `on_thinking`, and explicit `conversation_id`. Voice uses `self._service.send_message(intent.normalized_text)` with none of those capabilities or conversation-ID pinning.
4. **Finding 4 — Text/time duplicate suppression (`intent_router.py:114-127`):**
   - `VoiceIntentRouter.classify()` suppresses identical normalized transcripts within `2.5 s`, dropping legitimate consecutive repeated commands. Must use utterance/request identity instead.
5. **Finding 5 — Limited pre-roll (`wake_word.py:67`):**
   - `pre_roll_seconds = 3.5` (`28` chunks) can clip the beginning of longer sentences ending with `"ORION"`. Increasing bounded pre-roll to ~`10.0 s` (`~320 KB` at 16 kHz mono s16le) with energy-based utterance boundary trimming preserves long sentences without transcribing unrelated earlier silence.
