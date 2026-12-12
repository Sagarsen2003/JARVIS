"""Ultra-Fast Non-Blocking SpeechRecognition Listener with Sleep/Wake & Direct Voice Mode."""

from __future__ import annotations

import collections
from concurrent.futures import ThreadPoolExecutor
import logging
import os
import re
import threading
import time
from typing import Any, Callable, Optional

import numpy as np
import speech_recognition as sr

from voice_engine import _compute_spectrum_bands

try:
    from groq import Groq
except Exception:  # pragma: no cover
    Groq = None

logger = logging.getLogger("jarvis.listener")

SAMPLE_RATE = 16000
CHUNK_SAMPLES = 1024  # 64ms per frame
CHUNK_SECONDS = CHUNK_SAMPLES / SAMPLE_RATE
ECHO_TAIL_SECONDS = 0.65

WAKE_PHRASE_RE = re.compile(
    r"^(?:wake\s+up\s+jarvis|hey\s+jarvis|ok(?:ay)?\s+jarvis|jarvis)\b[\s,.:!?-]*",
    flags=re.IGNORECASE,
)
SLEEP_PHRASE_RE = re.compile(
    r"^(?:(?:hey\s+)?jarvis[\s,]+)?(?:go\s+to\s+sleep|sleep\s+jarvis|sleep\s+mode|hide\s+to\s+tray|minimize\s+to\s+tray)[.!?]*$",
    flags=re.IGNORECASE,
)


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


class JarvisListener:
    """Fast SpeechRecognition listener supporting Direct Voice, Wake-Word, and Sleeping Tray Watch."""

    def __init__(
        self,
        on_command: Optional[Callable[[str], None]] = None,
        on_interrupt: Optional[Callable[[], None]] = None,
        on_wake: Optional[Callable[[str], None]] = None,
        on_sleep: Optional[Callable[[], None]] = None,
        is_speaking_fn: Optional[Callable[[], bool]] = None,
        spectrum_cb: Optional[Callable[[list[float], float], None]] = None,
        state_cb: Optional[Callable[..., None]] = None,
        on_stop_playback: Optional[Callable[[], None]] = None,
    ) -> None:
        self._on_command = on_command
        self._on_interrupt = on_interrupt
        self._on_stop_playback = on_stop_playback or on_interrupt
        self._on_wake = on_wake
        self._on_sleep = on_sleep
        self._is_speaking_fn = is_speaking_fn
        self._spectrum_cb = spectrum_cb
        self._state_cb = state_cb

        self.wake_word = (os.getenv("WAKE_WORD", "jarvis").strip() or "jarvis").lower()
        self.wake_word_required = _env_bool("WAKE_WORD_REQUIRED", False)
        self.stt_language = os.getenv("STT_LANGUAGE", "en").strip() or "en"
        self.groq_stt_model = os.getenv("GROQ_STT_MODEL", "whisper-large-v3-turbo").strip() or "whisper-large-v3-turbo"
        self.groq_api_key = os.getenv("GROQ_API_KEY", "").strip()
        self._groq_client: Optional[Any] = (
            Groq(api_key=self.groq_api_key, timeout=5.0, max_retries=0)
            if (Groq is not None and self.groq_api_key and self.groq_api_key != "your_groq_api_key_here")
            else None
        )
        self.pause_threshold = float(os.getenv("MIC_PAUSE_THRESHOLD", "0.5") or "0.5")
        self.non_speaking_duration = float(os.getenv("MIC_NON_SPEAKING_DURATION", "0.35") or "0.35")
        self.phrase_limit = float(os.getenv("MIC_PHRASE_LIMIT", "8.0") or "8.0")
        self.min_energy = float(os.getenv("MIC_MIN_ENERGY", "180.0") or "180.0")
        self.max_energy = float(os.getenv("MIC_MAX_ENERGY", "900.0") or "900.0")
        dev_env = os.getenv("MIC_DEVICE_INDEX", "").strip()
        self.device_index = int(dev_env) if dev_env.isdigit() else None

        self.recognizer = sr.Recognizer()
        self.recognizer.dynamic_energy_threshold = True
        self.recognizer.dynamic_energy_adjustment_damping = 0.15
        self.recognizer.dynamic_energy_adjustment_ratio = 1.5
        self.recognizer.pause_threshold = self.pause_threshold
        self.recognizer.non_speaking_duration = self.non_speaking_duration
        self.recognizer.operation_timeout = 3.0
        self.last_stt_ms: float = 0.0
        self.last_stt_provider: str = ""
        self.last_stt_metrics: dict[str, Any] = {}
        self._command_metrics = threading.local()

        self._running = False
        self._muted = False
        self._sleeping = False
        self._thread: Optional[threading.Thread] = None
        self._stt_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="JarvisSTT")
        self._stt_inflight = threading.Semaphore(1)
        self._command_busy = threading.Lock()
        self._manual_listen_event = threading.Event()
        self._confirm_lock = threading.Lock()
        self._confirm_mode = False
        self._confirm_result: Optional[bool] = None
        self._confirm_event: Optional[threading.Event] = None
        self._last_spoke_ended_at = 0.0
        self._was_speaking = False

    def set_callbacks(
        self,
        on_command: Optional[Callable[[str], None]] = None,
        on_interrupt: Optional[Callable[[], None]] = None,
        on_wake: Optional[Callable[[str], None]] = None,
        on_sleep: Optional[Callable[[], None]] = None,
        is_speaking_fn: Optional[Callable[[], bool]] = None,
        spectrum_cb: Optional[Callable[[list[float], float], None]] = None,
        state_cb: Optional[Callable[..., None]] = None,
    ) -> None:
        if on_command is not None:
            self._on_command = on_command
        if on_interrupt is not None:
            self._on_interrupt = on_interrupt
        if on_wake is not None:
            self._on_wake = on_wake
        if on_sleep is not None:
            self._on_sleep = on_sleep
        if is_speaking_fn is not None:
            self._is_speaking_fn = is_speaking_fn
        if spectrum_cb is not None:
            self._spectrum_cb = spectrum_cb
        if state_cb is not None:
            self._state_cb = state_cb

    @property
    def is_muted(self) -> bool:
        return self._muted

    @property
    def is_sleeping(self) -> bool:
        return self._sleeping

    def set_sleeping(self, sleeping: bool) -> None:
        self._sleeping = bool(sleeping)

    def toggle_mute(self) -> bool:
        self._muted = not self._muted
        if self._state_cb:
            self._state_cb(mic_active=not self._muted)
        return self._muted

    def toggle_wake_mode(self) -> bool:
        """Toggle between Direct Voice Mode (no wake word) and Wake-Word Mode."""
        self.wake_word_required = not self.wake_word_required
        return self.wake_word_required

    def trigger_listen_now(self) -> None:
        """Immediately trigger Push-to-Talk capture (<64ms latency)."""
        if self._muted:
            self._muted = False
            if self._state_cb:
                self._state_cb(mic_active=True)
        self._manual_listen_event.set()

    def transcribe_audio_data(self, audio: sr.AudioData) -> str:
        """Transcribe AudioData in <250ms via Groq whisper-large-v3-turbo, with 3s Google fallback."""
        t0 = time.perf_counter()
        groq_key = os.getenv("GROQ_API_KEY", "").strip()
        if self._groq_client is None and groq_key and groq_key != "your_groq_api_key_here" and Groq is not None:
            self._groq_client = Groq(api_key=groq_key, timeout=5.0, max_retries=0)

        if self._groq_client is not None:
            try:
                wav_bytes = audio.get_wav_data(convert_rate=SAMPLE_RATE, convert_width=2)
                lang = self.stt_language.split("-")[0].lower() if self.stt_language else "en"
                res = self._groq_client.audio.transcriptions.create(
                    file=("speech.wav", wav_bytes, "audio/wav"),
                    model=self.groq_stt_model,
                    language=lang,
                    response_format="json",
                    temperature=0.0,
                )
                text = (getattr(res, "text", None) or "").strip()
                if text:
                    stt_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                    self.last_stt_ms = stt_ms
                    self.last_stt_provider = f"groq:{self.groq_stt_model}"
                    self.last_stt_metrics = {"stt_ms": stt_ms, "provider": self.last_stt_provider}
                    return text
            except Exception as exc:
                logger.warning("Groq Whisper STT failed (%s); falling back to Google Speech (3s timeout).", exc)

        prev_timeout = getattr(self.recognizer, "operation_timeout", None)
        self.recognizer.operation_timeout = 3.0
        try:
            google_lang = "en-US" if self.stt_language == "en" else self.stt_language
            text = self.recognizer.recognize_google(audio, language=google_lang)
            clean = str(text or "").strip()
            stt_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            self.last_stt_ms = stt_ms
            self.last_stt_provider = "google"
            self.last_stt_metrics = {"stt_ms": stt_ms, "provider": "google"}
            return clean
        except sr.UnknownValueError:
            self.last_stt_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            self.last_stt_provider = "google:empty"
            self.last_stt_metrics = {"stt_ms": self.last_stt_ms, "provider": "google:empty"}
            return ""
        except sr.RequestError as exc:
            self.last_stt_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            self.last_stt_provider = "google:error"
            self.last_stt_metrics = {"stt_ms": self.last_stt_ms, "provider": "google:error"}
            logger.warning("Google Speech API request error: %s", exc)
            return ""
        except Exception as exc:
            self.last_stt_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            self.last_stt_provider = "stt:error"
            self.last_stt_metrics = {"stt_ms": self.last_stt_ms, "provider": "stt:error"}
            logger.warning("STT error: %s", exc)
            return ""
        finally:
            self.recognizer.operation_timeout = prev_timeout if prev_timeout is not None else 3.0

    def _extract_wake_command(self, transcript: str) -> tuple[bool, str]:
        """Match 'wake up jarvis', 'hey jarvis', or 'jarvis' and return trailing command."""
        clean = (transcript or "").strip()
        if not clean:
            return False, ""
        m = WAKE_PHRASE_RE.search(clean)
        if m:
            return True, clean[m.end():].strip()
        pattern = rf"\b(?:wake\s+up\s+|hey[\s,]+|ok(?:ay)?[\s,]+)?{re.escape(self.wake_word)}\b[\s,.:!?-]*"
        match = re.search(pattern, clean, flags=re.IGNORECASE)
        if not match:
            return False, ""
        return True, clean[match.end():].strip()

    def _strip_optional_wake(self, transcript: str) -> str:
        """Strip optional leading 'Wake up Jarvis' / 'Hey Jarvis' / 'Jarvis'."""
        clean = (transcript or "").strip()
        if not clean:
            return ""
        stripped = WAKE_PHRASE_RE.sub("", clean).strip()
        if stripped != clean:
            return stripped
        pattern = rf"^(?:hey[\s,]+|ok(?:ay)?[\s,]+)?{re.escape(self.wake_word)}\b[\s,.:!?-]*"
        return re.sub(pattern, "", clean, flags=re.IGNORECASE).strip()

    def _is_sleep_command(self, transcript: str) -> bool:
        return bool(SLEEP_PHRASE_RE.fullmatch((transcript or "").strip()))

    def _parse_confirmation(self, text: str) -> Optional[bool]:
        low = text.lower().strip()
        if re.search(r"\b(no|nope|cancel|abort|stop|negative|don't|do not)\b", low):
            return False
        if re.search(r"\b(yes|yeah|yep|confirm|confirmed|proceed|go ahead|do it|affirmative)\b", low):
            return True
        return None

    def listen_for_confirmation(self, timeout_s: float = 15.0, done_event: Optional[threading.Event] = None) -> Optional[bool]:
        """Wait for a spoken Yes/Confirm or No/Cancel response without wake word."""
        ev = threading.Event()
        with self._confirm_lock:
            if done_event is not None and done_event.is_set():
                return None
            self._confirm_mode = True
            self._confirm_result = None
            self._confirm_event = ev

        signaled = ev.wait(timeout=timeout_s)
        with self._confirm_lock:
            res = self._confirm_result if signaled and self._confirm_event is ev else None
            if self._confirm_event is ev:
                self._confirm_mode = False
                self._confirm_result = None
                self._confirm_event = None
        return res

    def cancel_confirmation(self) -> None:
        """Release voice confirmation when the HUD resolved it or the task stopped."""
        with self._confirm_lock:
            self._confirm_mode = False
            self._confirm_result = None
            if self._confirm_event is not None:
                self._confirm_event.set()

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(target=self._loop, daemon=True, name="JarvisListener")
        self._thread.start()

    def stop(self) -> None:
        self._running = False
        self.cancel_confirmation()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.5)
        self._stt_pool.shutdown(wait=False, cancel_futures=True)

    @staticmethod
    def _chunk_energy(raw_bytes: bytes) -> tuple[float, np.ndarray]:
        i16 = np.frombuffer(raw_bytes, dtype=np.int16)
        if i16.size == 0:
            return 0.0, np.zeros(0, dtype=np.float32)
        f32 = i16.astype(np.float32)
        rms_int = float(np.sqrt(np.mean(np.square(f32))))
        return rms_int, f32 / 32768.0

    def _clamp_threshold(self) -> None:
        self.recognizer.energy_threshold = max(
            self.min_energy,
            min(self.max_energy, float(self.recognizer.energy_threshold)),
        )

    def _update_dynamic_threshold(self, rms_energy: float) -> None:
        if not self.recognizer.dynamic_energy_threshold:
            return
        damping = self.recognizer.dynamic_energy_adjustment_damping ** CHUNK_SECONDS
        target = rms_energy * self.recognizer.dynamic_energy_adjustment_ratio
        self.recognizer.energy_threshold = self.recognizer.energy_threshold * damping + target * (1.0 - damping)
        self._clamp_threshold()

    def _read_chunk(self, raw_stream: Any) -> bytes:
        return raw_stream.read(CHUNK_SAMPLES)

    def _capture_utterance_chunks(
        self,
        raw_stream: Any,
        preroll: list[bytes],
        initial_timeout: float = 4.5,
        max_phrase_s: float = 8.0,
        emit_spectrum: bool = True,
        interrupt_on_manual: bool = False,
    ) -> Optional[sr.AudioData]:
        """Capture an utterance with ultra-fast 0.5s pause cutoff and max 8s limit."""
        capture_start = time.perf_counter()
        frames: list[bytes] = list(preroll)
        speech_started = len(preroll) > 0
        silence_chunks = 0
        pause_chunks = max(3, int(round(self.pause_threshold / CHUNK_SECONDS)))
        onset_limit_chunks = max(5, int(round(initial_timeout / CHUNK_SECONDS)))
        max_chunks = max(10, int(round(max_phrase_s / CHUNK_SECONDS)))

        for idx in range(max_chunks):
            if not self._running:
                break
            if interrupt_on_manual and self._manual_listen_event.is_set():
                return None

            raw = self._read_chunk(raw_stream)
            energy, f32 = self._chunk_energy(raw)
            if emit_spectrum and self._spectrum_cb and f32.size >= 64:
                bands, norm_rms = _compute_spectrum_bands(f32)
                self._spectrum_cb(bands, norm_rms)

            frames.append(raw)
            if energy >= self.recognizer.energy_threshold:
                speech_started = True
                silence_chunks = 0
            elif speech_started:
                silence_chunks += 1
                if silence_chunks >= pause_chunks:
                    break
            else:
                self._update_dynamic_threshold(energy)
                if idx >= onset_limit_chunks:
                    break

        if emit_spectrum and self._spectrum_cb:
            self._spectrum_cb([0.02] * 32, 0.0)

        if not speech_started:
            return None
        min_bytes = int(SAMPLE_RATE * 0.25) * 2
        pcm_bytes = b"".join(frames)
        if len(pcm_bytes) < min_bytes:
            return None
        audio = sr.AudioData(pcm_bytes, SAMPLE_RATE, 2)
        audio.capture_ms = (time.perf_counter() - capture_start) * 1000
        return audio

    def consume_command_metrics(self) -> dict[str, Any]:
        metrics = getattr(self._command_metrics, "value", {})
        self._command_metrics.value = {}
        return dict(metrics)

    def _dispatch_command(self, text: str) -> None:
        if not self._on_command:
            return
        # The app callback only enqueues work; the mic/STT thread never executes it.
        self._on_command(text)

    def _process_standby_audio_async(self, audio: sr.AudioData, manual: bool = False) -> None:
        """Transcribe standby audio in worker thread (handles sleeping wake-up, sleep, & direct commands)."""
        cmd_to_run = ""
        just_wake_word = False
        waking_from_sleep = False
        going_to_sleep = False

        try:
            stt_start = time.perf_counter()
            transcript = self.transcribe_audio_data(audio)
            self._command_metrics.value = {
                "stt_ms": (time.perf_counter() - stt_start) * 1000,
                "capture_ms": getattr(audio, "capture_ms", 0.0),
            }
            if not transcript:
                if not self._sleeping and not self.wake_word_required and self._state_cb:
                    self._state_cb(state="STANDBY", header_status="VOICE ONLY")
                return

            if self._confirm_mode:
                decision = self._parse_confirmation(transcript)
                if decision is not None:
                    with self._confirm_lock:
                        if self._confirm_event is not None:
                            self._confirm_result = decision
                            self._confirm_event.set()
                return

            if self._is_sleep_command(transcript):
                going_to_sleep = True
            elif self._sleeping:
                # While minimized in tray, wake ONLY on 'wake up jarvis', 'hey jarvis', or 'jarvis'
                wake_hit, after_wake = self._extract_wake_command(transcript)
                if not wake_hit:
                    return
                logger.info("Tray wake phrase matched in %r", transcript)
                waking_from_sleep = True
                self._sleeping = False
                if after_wake:
                    cmd_to_run = after_wake
                else:
                    just_wake_word = True
            elif self.wake_word_required and not manual:
                wake_hit, after_wake = self._extract_wake_command(transcript)
                if not wake_hit:
                    return
                logger.info("Wake word matched in %r", transcript)
                if after_wake:
                    cmd_to_run = after_wake
                else:
                    just_wake_word = True
            else:
                cleaned = self._strip_optional_wake(transcript)
                if cleaned:
                    cmd_to_run = cleaned
                elif re.search(rf"\b{re.escape(self.wake_word)}\b", transcript, flags=re.IGNORECASE):
                    just_wake_word = True
                else:
                    cmd_to_run = transcript
        finally:
            self._stt_inflight.release()

        if going_to_sleep:
            self._sleeping = True
            if self._on_sleep:
                self._on_sleep()
            return

        if waking_from_sleep and self._on_wake:
            self._on_wake(cmd_to_run)
            if not cmd_to_run:
                self.trigger_listen_now()
            return

        if just_wake_word:
            self.trigger_listen_now()
            return

        if not cmd_to_run:
            return

        if re.fullmatch(r"(stop|halt|cancel|quiet|never\s*mind)[.!?]*", cmd_to_run.lower()):
            if self._on_interrupt:
                self._on_interrupt()
            if self._state_cb:
                self._state_cb(state="STANDBY", header_status="VOICE ONLY", transcript="Standing by.")
            return

        if self._state_cb:
            self._state_cb(transcript=f'"{cmd_to_run}"')
        self._dispatch_command(cmd_to_run)

    def _loop(self) -> None:
        consecutive_errors = 0
        preroll: collections.deque[bytes] = collections.deque(maxlen=5)

        while self._running:
            try:
                with sr.Microphone(device_index=self.device_index, sample_rate=SAMPLE_RATE, chunk_size=CHUNK_SAMPLES) as source:
                    raw_stream = source.stream
                    self.recognizer.adjust_for_ambient_noise(source, duration=0.35)
                    self._clamp_threshold()
                    logger.info(
                        "SpeechRecognition calibrated (energy=%.1f, pause=%.2fs, non_speak=%.2fs, limit=%.1fs, sleeping=%s)",
                        self.recognizer.energy_threshold,
                        self.pause_threshold,
                        self.non_speaking_duration,
                        self.phrase_limit,
                        self._sleeping,
                    )
                    consecutive_errors = 0
                    if self._state_cb and not self._sleeping:
                        self._state_cb(mic_active=not self._muted)

                    while self._running:
                        raw = self._read_chunk(raw_stream)

                        is_speaking = self._is_speaking_fn() if self._is_speaking_fn else False
                        if self._was_speaking and not is_speaking:
                            self._last_spoke_ended_at = time.monotonic()
                        self._was_speaking = is_speaking

                        # 1. Immediate Push-to-Talk ("TALK" button or post-wake trigger)
                        if self._manual_listen_event.is_set():
                            self._manual_listen_event.clear()
                            if is_speaking and self._on_stop_playback:
                                self._on_stop_playback()
                            if self._state_cb:
                                self._state_cb(
                                    state="LISTENING",
                                    header_status="LISTENING",
                                    transcript="Listening...",
                                )
                            audio = self._capture_utterance_chunks(
                                raw_stream,
                                preroll=[],
                                initial_timeout=5.5,
                                max_phrase_s=self.phrase_limit,
                                emit_spectrum=True,
                                interrupt_on_manual=False,
                            )
                            if audio is None:
                                if self._state_cb:
                                    self._state_cb(
                                        state="STANDBY",
                                        header_status="VOICE ONLY",
                                        transcript="No speech detected, sir.",
                                    )
                                continue
                            if self._state_cb:
                                self._state_cb(state="THINKING...", header_status="THINKING")
                            if self._stt_inflight.acquire(blocking=False):
                                self._stt_pool.submit(self._process_standby_audio_async, audio, True)
                            elif self._state_cb:
                                self._state_cb(ticker="TRANSCRIBING PREVIOUS UTTERANCE // TRY AGAIN MOMENTARILY")
                            continue

                        if self._muted:
                            continue

                        in_echo_guard = is_speaking or (time.monotonic() - self._last_spoke_ended_at < ECHO_TAIL_SECONDS)
                        if in_echo_guard:
                            preroll.clear()
                            continue

                        energy, _ = self._chunk_energy(raw)
                        preroll.append(raw)

                        # 2. Tier-2 safety confirmation without wake word
                        if self._confirm_mode:
                            if energy >= self.recognizer.energy_threshold:
                                audio = self._capture_utterance_chunks(
                                    raw_stream,
                                    preroll=list(preroll),
                                    initial_timeout=3.5,
                                    max_phrase_s=3.5,
                                    emit_spectrum=True,
                                )
                                preroll.clear()
                                if audio is not None:
                                    text = self.transcribe_audio_data(audio)
                                    decision = self._parse_confirmation(text)
                                    if decision is not None:
                                        with self._confirm_lock:
                                            if self._confirm_event is not None:
                                                self._confirm_result = decision
                                                self._confirm_event.set()
                            else:
                                self._update_dynamic_threshold(energy)
                            continue

                        # 3. Standby voice capture (Sleeping Tray Wake-Watch OR Direct/Wake Active Mode)
                        if energy >= self.recognizer.energy_threshold:
                            direct = (not self._sleeping) and (not self.wake_word_required)
                            if direct and self._state_cb:
                                self._state_cb(
                                    state="LISTENING",
                                    header_status="LISTENING",
                                    transcript="Listening...",
                                )
                            audio = self._capture_utterance_chunks(
                                raw_stream,
                                preroll=list(preroll),
                                initial_timeout=1.5,
                                max_phrase_s=4.5 if self._sleeping else self.phrase_limit,
                                emit_spectrum=direct,
                                interrupt_on_manual=True,
                            )
                            preroll.clear()
                            if audio is not None and self._stt_inflight.acquire(blocking=False):
                                if direct and self._state_cb:
                                    self._state_cb(state="THINKING...", header_status="THINKING")
                                self._stt_pool.submit(self._process_standby_audio_async, audio)
                            elif direct and self._state_cb:
                                self._state_cb(state="STANDBY", header_status="VOICE ONLY")
                        else:
                            self._update_dynamic_threshold(energy)

            except Exception as exc:
                consecutive_errors += 1
                logger.error("Microphone stream error in listener (%d): %r", consecutive_errors, exc)
                if consecutive_errors >= 5:
                    if self._state_cb:
                        self._state_cb(mic_active=False, ticker=f"MIC ERROR: {exc or type(exc).__name__}")
                    break
                time.sleep(1.0)
