"""Fish Audio SDK Real-Time PCM Streaming + Pre-Cached Wake Greetings + Edge-TTS Fallback."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import io
import logging
import os
from pathlib import Path
import random
import re
import threading
import time
import wave

from command_runtime import (CommandCancelled, CommandContext, CommandTimeout, checkpoint,
    command_scope, current_context, in_context, network_call, remaining_timeout, setting_seconds)
from typing import Callable, Optional

os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
os.environ.setdefault("OMP_NUM_THREADS", "1")

import miniaudio
import numpy as np
import sounddevice as sd

try:
    from fishaudio import FishAudio, TTSConfig
except Exception:  # pragma: no cover
    FishAudio = None
    TTSConfig = None

try:
    import edge_tts
except Exception:  # pragma: no cover
    edge_tts = None

try:
    import soundfile as sf
except Exception:  # pragma: no cover
    sf = None

logger = logging.getLogger("jarvis.voice")

PCM_SAMPLE_RATE = 24000
WAKE_GREETINGS = [
    ("wake_online.wav", "Systems online, Sir."),
    ("wake_ready.wav", "Ready for your command."),
    ("wake_service.wav", "At your service, Sir."),
]
COMMON_ACKS = [
    ("ack_on_it.wav", "On it, Sir."),
    ("ack_done.wav", "Done, Sir."),
    ("ack_opening.wav", "Opening now."),
    ("ack_right_away.wav", "Right away."),
    ("ack_processing.wav", "Processing your request."),
    ("ack_closing.wav", "Closing now."),
    ("ack_playing.wav", "Playing now."),
    ("ack_volume_updated.wav", "Volume updated."),
    ("ack_audio_muted.wav", "Audio muted."),
    ("ack_audio_unmuted.wav", "Audio unmuted."),
    ("ack_brightness_updated.wav", "Brightness updated."),
    ("ack_screenshot_captured.wav", "Screenshot captured."),
    ("ack_standing_by.wav", "Standing by, Sir."),
    ("ack_tray.wav", "Standing by in the system tray, Sir."),
    ("ack_confirmed.wav", "Confirmed, Sir."),
    ("ack_understood.wav", "Understood, Sir."),
    ("ack_yes_sir.wav", "Yes, Sir."),
    ("ack_very_good.wav", "Very good, Sir."),
]


def _normalize_phrase_key(text: str) -> str:
    return re.sub(r"[^a-z0-9\s]", "", (text or "").lower()).strip()


def _clean_text_for_speech(text: str) -> str:
    """Strip markdown artifacts so TTS speaks natural prose."""
    cleaned = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text or "")
    cleaned = re.sub(r"`{1,3}[^`]*`{1,3}", "", cleaned)
    cleaned = cleaned.replace("**", "").replace("__", "").replace("*", "").replace("#", "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def _compute_spectrum_bands(samples: np.ndarray, num_bands: int = 32) -> tuple[list[float], float]:
    """Compute normalized RMS and log-spaced FFT energy bands for the HUD visualizer."""
    if samples.size == 0:
        return [0.0] * num_bands, 0.0
    rms = float(np.sqrt(np.mean(np.square(samples))))
    window = np.hanning(samples.size)
    fft_mag = np.abs(np.fft.rfft(samples * window))
    if fft_mag.size <= 2:
        return [min(1.0, rms * 4.0)] * num_bands, min(1.0, rms * 4.0)

    usable = fft_mag[1 : min(fft_mag.size, max(num_bands + 2, fft_mag.size // 2))]
    splits = np.array_split(usable, num_bands)
    raw_bands = np.array([float(np.mean(s)) if s.size else 0.0 for s in splits], dtype=np.float32)

    norm = np.log1p(raw_bands * 2.4) / 3.2
    norm = np.clip(norm, 0.02, 1.0)
    return [round(float(x), 3) for x in norm], round(min(1.0, rms * 3.8), 3)


def _decode_audio_bytes_to_pcm(audio_bytes: bytes) -> tuple[np.ndarray, int]:
    """Decode WAV/MP3/OGG/FLAC bytes into mono float32 PCM and sample rate."""
    if not audio_bytes:
        return np.zeros(0, dtype=np.float32), PCM_SAMPLE_RATE

    if audio_bytes[:4] == b"RIFF":
        if sf is not None:
            data, sr = sf.read(io.BytesIO(audio_bytes), dtype="float32", always_2d=False)
            if data.ndim > 1:
                data = np.mean(data, axis=1)
            return data.astype(np.float32), int(sr)
        with wave.open(io.BytesIO(audio_bytes), "rb") as wf:
            sr = wf.getframerate()
            n_channels = wf.getnchannels()
            raw = wf.readframes(wf.getnframes())
            pcm = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
            if n_channels > 1:
                pcm = pcm.reshape(-1, n_channels).mean(axis=1)
            return pcm, sr

    decoded = miniaudio.decode(
        audio_bytes,
        output_format=miniaudio.SampleFormat.FLOAT32,
        nchannels=1,
        sample_rate=PCM_SAMPLE_RATE,
    )
    pcm = np.frombuffer(decoded.samples, dtype=np.float32).copy()
    return pcm, PCM_SAMPLE_RATE


def _float32_to_wav_bytes(pcm: np.ndarray, sample_rate: int = PCM_SAMPLE_RATE) -> bytes:
    clipped = np.clip(pcm, -1.0, 1.0)
    int16_pcm = (clipped * 32767.0).astype(np.int16)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(int16_pcm.tobytes())
    return buf.getvalue()


class VoiceEngine:
    """Real-time Fish Audio PCM streaming TTS + cached wake WAVs + Edge-TTS fallback."""

    def __init__(
        self,
        spectrum_cb: Optional[Callable[[list[float], float], None]] = None,
        state_cb: Optional[Callable[..., None]] = None,
        precache_wake: bool = True,
    ) -> None:
        self.fish_api_key = os.getenv("FISH_API_KEY", "").strip()
        self.fish_voice_id = os.getenv("FISH_VOICE_ID", "").strip()
        self.fish_model = os.getenv("FISH_MODEL", "s2.1-pro-free").strip() or "s2.1-pro-free"
        self.edge_voice = os.getenv("EDGE_TTS_VOICE", "en-GB-RyanNeural").strip() or "en-GB-RyanNeural"
        dev_env = os.getenv("SPEAKER_DEVICE_INDEX", "").strip()
        self.device_index = int(dev_env) if dev_env.isdigit() else None
        self.cache_dir = Path(__file__).resolve().parent / "cache"

        self.client: Optional[FishAudio] = None
        self.fish_ready: bool = False
        self._init_fish_client()

        self._spectrum_cb = spectrum_cb
        self._state_cb = state_cb
        self._stop_event = threading.Event()
        self._first_byte_event = threading.Event()
        self._speak_lock = threading.Lock()
        self._request_lock = threading.RLock()
        self._request_context = None
        self._generation = 0
        self._first_audio_cb = None
        self._speech_started_at = 0.0
        self.is_speaking: bool = False
        self.last_tts_first_byte_ms: float = 0.0
        self.last_tts_mode: str = ""
        self._active_stream: Optional[sd.RawOutputStream] = None
        self._tts_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="JarvisTTS")
        self._phrase_cache_map: dict[str, tuple[Path, str]] = self._build_phrase_cache_map()

        if precache_wake:
            threading.Thread(target=self.ensure_wake_greetings_cached, daemon=True, name="WakeCache").start()

    def _build_phrase_cache_map(self) -> dict[str, tuple[Path, str]]:
        mapping: dict[str, tuple[Path, str]] = {}
        for fn, phrase in WAKE_GREETINGS + COMMON_ACKS:
            mapping[_normalize_phrase_key(phrase)] = (self.cache_dir / fn, phrase)
        # Concise short aliases mapped to existing cached clips
        mapping.setdefault("done", mapping[_normalize_phrase_key("Done, Sir.")])
        mapping.setdefault("on it", mapping[_normalize_phrase_key("On it, Sir.")])
        return mapping

    def lookup_cached_wav(self, phrase: str) -> Optional[tuple[Path, str]]:
        entry = self._phrase_cache_map.get(_normalize_phrase_key(phrase))
        if entry and entry[0].exists() and entry[0].stat().st_size > 1024:
            return entry
        return None

    def _init_fish_client(self) -> None:
        self.fish_api_key = os.getenv("FISH_API_KEY", "").strip()
        self.fish_voice_id = os.getenv("FISH_VOICE_ID", "").strip()
        if FishAudio is None or not self.fish_api_key:
            self.client = None
            self.fish_ready = False
            logger.info("FISH_API_KEY not set; using Edge-TTS (%s) fallback.", self.edge_voice)
            return
        try:
            self.client = FishAudio(api_key=self.fish_api_key, timeout=setting_seconds("JARVIS_TTS_REQUEST_TIMEOUT_SECONDS", 5))
            self.fish_ready = True
            logger.info("Fish Audio SDK initialized (model=%s, voice_id=%s).", self.fish_model, self.fish_voice_id or "default")
        except Exception as exc:
            self.client = None
            self.fish_ready = False
            logger.warning("Fish Audio client init failed (%s); Edge-TTS fallback active.", exc)

    def set_callbacks(
        self,
        spectrum_cb: Optional[Callable[[list[float], float], None]] = None,
        state_cb: Optional[Callable[..., None]] = None,
    ) -> None:
        if spectrum_cb is not None:
            self._spectrum_cb = spectrum_cb
        if state_cb is not None:
            self._state_cb = state_cb
        if self._state_cb:
            self._state_cb(
                voice_ready=self.fish_ready,
                voice_label=f"FISH AUDIO ({self.fish_model})" if self.fish_ready else f"EDGE-TTS ({self.edge_voice})",
            )

    def stop(self) -> None:
        """Immediately halt active speech synthesis or RawOutputStream playback."""
        with self._request_lock:
            self._generation += 1
            if self._request_context is not None:
                self._request_context.cancelled.set()
            self._stop_event.set()
        stream = self._active_stream
        if stream is not None:
            try:
                stream.abort()
            except Exception:
                pass
        if self._spectrum_cb:
            self._spectrum_cb([0.02] * 32, 0.0)

    def _cache_phrase_to_wav(self, filename: str, phrase: str) -> Optional[Path]:
        out_path = self.cache_dir / filename
        if out_path.exists() and out_path.stat().st_size > 1024:
            return out_path
        try:
            if self.fish_ready and self.client is not None:
                kwargs: dict[str, object] = {
                    "text": phrase,
                    "model": self.fish_model,
                    "format": "pcm",
                }
                if self.fish_voice_id:
                    kwargs["reference_id"] = self.fish_voice_id
                if TTSConfig is not None:
                    kwargs["config"] = TTSConfig(format="pcm", sample_rate=PCM_SAMPLE_RATE, latency="balanced")
                pcm_bytes = bytes(network_call(self.client.tts.convert, timeout=5, **kwargs))
                pcm_bytes = pcm_bytes[: (len(pcm_bytes) // 2) * 2]
                if pcm_bytes:
                    with wave.open(str(out_path), "wb") as wf:
                        wf.setnchannels(1)
                        wf.setsampwidth(2)
                        wf.setframerate(PCM_SAMPLE_RATE)
                        wf.writeframes(pcm_bytes)
            else:
                pcm, sr = self._synthesize_edge_tts_pcm(phrase)
                if pcm.size > 0:
                    out_path.write_bytes(_float32_to_wav_bytes(pcm, sr))
            if out_path.exists() and out_path.stat().st_size > 1024:
                return out_path
        except Exception as exc:
            logger.debug("Could not precache '%s': %s", filename, exc)
            try:
                pcm, sr = self._synthesize_edge_tts_pcm(phrase)
                if pcm.size > 0:
                    out_path.write_bytes(_float32_to_wav_bytes(pcm, sr))
                    if out_path.exists() and out_path.stat().st_size > 1024:
                        return out_path
            except Exception:
                pass
        return None

    def ensure_wake_greetings_cached(self) -> list[Path]:
        """Pre-generate local .wav wake greetings and 18 common acks for 0ms speech latency."""
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        cached_paths: list[Path] = []
        for filename, phrase in WAKE_GREETINGS + COMMON_ACKS:
            out = self._cache_phrase_to_wav(filename, phrase)
            if out is not None:
                cached_paths.append(out)
        if cached_paths:
            logger.info("Cached %d wake/ack WAV(s) in %s", len(cached_paths), self.cache_dir)
        return cached_paths

    def _play_wav_file(self, wav_path: Path, display_text: str, blocking: bool = False) -> bool:
        return self.speak(display_text, blocking=blocking, _wav_path=wav_path)

    def _mark_first_audio(self) -> None:
        if self._first_byte_event.is_set():
            return
        self.last_tts_first_byte_ms = round((time.perf_counter() - self._speech_started_at) * 1000, 2)
        self._first_byte_event.set()
        if self._first_audio_cb:
            self._first_audio_cb(self.last_tts_first_byte_ms)

    def play_cached_wake_greeting(self, blocking: bool = False) -> bool:
        """Play a pre-cached wake greeting .wav immediately (0ms synthesis latency)."""
        candidates = [(self.cache_dir / fn, text) for fn, text in WAKE_GREETINGS if (self.cache_dir / fn).exists()]
        if not candidates:
            return self.speak("Systems online, Sir.", blocking=blocking)

        wav_path, phrase = random.choice(candidates)
        return self._play_wav_file(wav_path, phrase, blocking=blocking)

    def play_cached_ack(self, phrase: str = "Done, Sir.", blocking: bool = False) -> bool:
        """Play a matching cached acknowledgment .wav in <5ms (or synthesize fallback if uncached)."""
        hit = self.lookup_cached_wav(phrase)
        if hit:
            return self._play_wav_file(hit[0], phrase, blocking=blocking)
        return self.speak(phrase, blocking=blocking)

    def _emit_int16_spectrum(self, aligned_bytes: bytes) -> None:
        if not self._spectrum_cb or not aligned_bytes:
            return
        i16 = np.frombuffer(aligned_bytes, dtype=np.int16)
        if i16.size < 64:
            return
        f32 = i16.astype(np.float32) / 32768.0
        bands, rms = _compute_spectrum_bands(f32)
        self._spectrum_cb(bands, rms)

    def _play_raw_pcm_bytes(self, raw_pcm_bytes: bytes, sample_rate: int = PCM_SAMPLE_RATE) -> None:
        """Play raw 16-bit mono PCM bytes through RawOutputStream while emitting live RMS/FFT."""
        if not raw_pcm_bytes or self._stop_event.is_set():
            return

        even_len = (len(raw_pcm_bytes) // 2) * 2
        if even_len == 0:
            return

        frame_bytes = 2048  # 1024 samples (~42ms at 24kHz)
        stream = sd.RawOutputStream(
            samplerate=sample_rate,
            channels=1,
            dtype="int16",
            blocksize=1024,
            device=self.device_index,
        )
        self._active_stream = stream
        try:
            stream.start()
            idx = 0
            while idx < even_len and not self._stop_event.is_set():
                end = min(even_len, idx + frame_bytes)
                chunk = raw_pcm_bytes[idx:end]
                self._emit_int16_spectrum(chunk)
                checkpoint()
                stream.write(chunk)
                self._mark_first_audio()
                idx = end
        finally:
            self._active_stream = None
            try:
                stream.stop()
                stream.close()
            except Exception:
                pass
            if self._spectrum_cb:
                self._spectrum_cb([0.02] * 32, 0.0)

    def _stream_fish_raw_pcm(self, text: str) -> None:
        """Stream raw 24kHz PCM chunks from Fish Audio directly into sounddevice.RawOutputStream."""
        if self.client is None:
            self._init_fish_client()
        if self.client is None:
            raise RuntimeError("Fish Audio API key is not configured.")

        cfg = (
            TTSConfig(format="pcm", sample_rate=PCM_SAMPLE_RATE, latency="balanced")
            if TTSConfig is not None
            else None
        )
        kwargs: dict[str, object] = {
            "text": text,
            "model": self.fish_model,
            "format": "pcm",
            "latency": "balanced",
        }
        if cfg is not None:
            kwargs["config"] = cfg
        if self.fish_voice_id:
            kwargs["reference_id"] = self.fish_voice_id

        request_timeout = setting_seconds("JARVIS_TTS_REQUEST_TIMEOUT_SECONDS", 5)
        audio_stream = network_call(self.client.tts.stream, timeout=request_timeout, **kwargs)
        try:
            stream = sd.RawOutputStream(
                samplerate=PCM_SAMPLE_RATE, channels=1, dtype="int16",
                blocksize=1024, device=self.device_index,
            )
        except Exception:
            audio_stream.close()
            raise
        self._active_stream = stream
        pending = bytearray()
        got_audio = False

        try:
            stream.start()
            sentinel = object()
            chunks = iter(audio_stream)
            while True:
                net_chunk = network_call(next, chunks, sentinel, timeout=request_timeout)
                if net_chunk is sentinel:
                    break
                if self._stop_event.is_set():
                    break
                if not net_chunk:
                    continue
                pending.extend(net_chunk)
                even_len = (len(pending) // 2) * 2
                if even_len == 0:
                    continue
                if not got_audio:
                    self.last_tts_mode = "fish_pcm_stream"
                got_audio = True
                aligned = bytes(pending[:even_len])
                del pending[:even_len]

                # Sub-slice to ~42ms blocks so HUD waveform pulses smoothly during large network chunks
                offset = 0
                while offset < even_len and not self._stop_event.is_set():
                    sub = aligned[offset : offset + 2048]
                    self._emit_int16_spectrum(sub)
                    checkpoint()
                    stream.write(sub)
                    self._mark_first_audio()
                    offset += 2048

            if not got_audio and not self._stop_event.is_set():
                raise RuntimeError("Fish Audio stream returned 0 audio bytes.")
            self.fish_ready = True
        finally:
            self._active_stream = None
            try:
                audio_stream.close()
            except Exception:
                pass
            try:
                stream.stop()
                stream.close()
            except Exception:
                pass
            if self._spectrum_cb:
                self._spectrum_cb([0.02] * 32, 0.0)

    def _synthesize_edge_tts_pcm(self, text: str) -> tuple[np.ndarray, int]:
        """Generate speech using Microsoft Edge-TTS (en-GB-RyanNeural) and decode MP3."""
        if edge_tts is None:
            raise RuntimeError("edge-tts package is not installed")

        async def _gather_mp3() -> bytes:
            comm = edge_tts.Communicate(text, self.edge_voice, connect_timeout=3, receive_timeout=5)
            buf = bytearray()
            async for chunk in comm.stream():
                checkpoint()
                if chunk.get("type") == "audio":
                    buf.extend(chunk["data"])
            return bytes(buf)

        loop = asyncio.new_event_loop()
        try:
            mp3_bytes = loop.run_until_complete(asyncio.wait_for(_gather_mp3(), timeout=remaining_timeout(10)))
        finally:
            loop.close()

        return _decode_audio_bytes_to_pcm(mp3_bytes)

    def _play_pcm_with_fft(self, pcm: np.ndarray, sample_rate: int) -> None:
        """Convert float32 PCM to int16 bytes and play through RawOutputStream with FFT sync."""
        if pcm.size == 0 or self._stop_event.is_set():
            return
        peak = float(np.max(np.abs(pcm)))
        if peak > 1.0:
            pcm = pcm / peak
        int16_bytes = (np.clip(pcm, -1.0, 1.0) * 32767.0).astype(np.int16).tobytes()
        self._play_raw_pcm_bytes(int16_bytes, sample_rate=sample_rate)

    @staticmethod
    def _split_sentences(text: str) -> list[str]:
        """Split long replies into natural spoken segments."""
        if len(text) <= 160:
            return [text]
        parts = [p.strip() for p in re.split(r"(?<=[.!?])\s+", text) if p.strip()]
        return parts or [text]

    def speak(self, text: str, blocking: bool = True, on_first_audio=None, on_done=None,
              _wav_path: Optional[Path] = None, deadline_context=None) -> bool:
        """Speak independently of command execution. New speech supersedes old speech."""
        clean = _clean_text_for_speech(text)
        if not clean:
            if on_done:
                on_done(False)
            return False
        cached = self.lookup_cached_wav(clean)
        wav_path = _wav_path or (cached[0] if cached else None)
        requested_at = time.perf_counter()
        context = CommandContext(setting_seconds("JARVIS_SPEECH_TIMEOUT_SECONDS", 90), parent=deadline_context)
        with self._request_lock:
            self.stop()
            self._request_context = context
            generation = self._generation

        def worker() -> bool:
            success = False
            try:
                with self._speak_lock, command_scope(context):
                    checkpoint()
                    with self._request_lock:
                        if generation != self._generation:
                            return False
                        self._stop_event = context.cancelled
                        self._first_byte_event.clear()
                        self._first_audio_cb = on_first_audio
                        self._speech_started_at = requested_at
                        self.last_tts_first_byte_ms = 0.0
                        self.last_tts_mode = ""
                        self.is_speaking = True
                    if self._state_cb:
                        self._state_cb(state="SPEAKING", header_status="SPEAKING", transcript=clean)
                    try:
                        if wav_path:
                            with wave.open(str(wav_path), "rb") as wf:
                                rate, raw = wf.getframerate(), wf.readframes(wf.getnframes())
                            self.last_tts_mode = "wav_cache"
                            self._play_raw_pcm_bytes(raw, sample_rate=rate)
                            success = not context.cancelled.is_set()
                            return success
                        if self.fish_ready or os.getenv("FISH_API_KEY", "").strip():
                            try:
                                self._stream_fish_raw_pcm(clean)
                                success = not context.cancelled.is_set()
                                return success
                            except (CommandCancelled, CommandTimeout):
                                raise
                            except Exception as exc:
                                if self._first_byte_event.is_set():
                                    # Do not replay a partially spoken reply from the beginning.
                                    logger.warning("Speech stream interrupted: %s", exc)
                                    return False
                                logger.warning("Fish Audio unavailable; using Edge-TTS: %s", exc)
                        segments = self._split_sentences(clean)
                        future = self._tts_pool.submit(in_context, context, self._synthesize_edge_tts_pcm, segments[0])
                        for idx in range(len(segments)):
                            checkpoint()
                            pcm, rate = network_call(future.result, timeout=10)
                            if idx + 1 < len(segments):
                                future = self._tts_pool.submit(in_context, context, self._synthesize_edge_tts_pcm, segments[idx + 1])
                            self.last_tts_mode = "edge_tts"
                            self._play_pcm_with_fft(pcm, rate)
                        success = not context.cancelled.is_set()
                        return success
                    finally:
                        self.is_speaking = False
                        self._first_audio_cb = None
                        if self._state_cb and generation == self._generation:
                            self._state_cb(state="STANDBY", header_status="VOICE ONLY")
            except (CommandCancelled, CommandTimeout):
                return False
            except Exception as exc:
                logger.warning("Speech failed: %s", exc)
                return False
            finally:
                if on_done:
                    on_done(success)

        if blocking:
            return worker()
        threading.Thread(target=worker, daemon=True, name="JarvisSpeak").start()
        return True

    def close(self) -> None:
        self.stop()
        self._tts_pool.shutdown(wait=False, cancel_futures=True)
