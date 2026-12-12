"""Offline regressions for responsiveness; no real cloud requests or desktop actions."""

from __future__ import annotations

import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from command_runtime import CommandCancelled, CommandContext, CommandQueue, CommandTimeout, command_scope, network_call
from process_runner import run_process
from brain import JarvisBrain
from safety import SafetyGate
from listener import JarvisListener
from fast_router import FastRouter
from voice_engine import VoiceEngine
from tools import app_control


class OfflineCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="jarvis_latency_")
        self.addCleanup(self.tmp.cleanup)
        self.env = patch.dict(os.environ, {
            "GROQ_API_KEY": "", "GEMINI_API_KEY": "", "FISH_API_KEY": "",
            "EMAIL_ADDRESS": "", "EMAIL_PASSWORD": "", "EMAIL_ACCOUNTS": "",
            "JARVIS_DB_PATH": str(Path(self.tmp.name) / "memory.db"),
            "JARVIS_TASK_DB_PATH": "",
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        block = patch.object(socket.socket, "connect", side_effect=AssertionError("Live network forbidden in regression tests"))
        block.start()
        self.addCleanup(block.stop)

    def brain(self):
        brain = JarvisBrain(SafetyGate())
        brain._groq_client = MagicMock()
        brain._gemini_client = MagicMock()
        self.addCleanup(brain.close)
        return brain


class TestDeadlines(OfflineCase):
    def test_safety_speech_inherits_deadline_without_cancelling_parent(self):
        parent = CommandContext(0.05)
        child = CommandContext(90, parent=parent)
        self.assertLessEqual(child.remaining(), 0.05)
        child.cancelled.set()
        self.assertFalse(parent.cancelled.is_set())
        with self.assertRaises(CommandCancelled):
            child.remaining()
        child.cancelled.clear()
        parent.cancelled.set()
        with self.assertRaises(CommandCancelled):
            child.remaining()

    def test_network_wait_obeys_shared_deadline(self):
        release = threading.Event()
        self.addCleanup(release.set)
        started = time.perf_counter()
        with command_scope(CommandContext(0.08)):
            with self.assertRaises(CommandTimeout):
                network_call(lambda: release.wait(1), timeout=5)
        self.assertLess(time.perf_counter() - started, 0.4)

    def test_queue_is_bounded_and_cancellable(self):
        active = threading.Event()
        finished = threading.Event()
        def execute(text, metrics, context):
            active.set()
            context.cancelled.wait(1)
            finished.set()
        commands = CommandQueue(execute, capacity=2)
        self.addCleanup(commands.close)
        self.assertTrue(commands.submit("one"))
        self.assertTrue(active.wait(1))
        self.assertTrue(commands.submit("two"))
        self.assertTrue(commands.submit("three"))
        self.assertFalse(commands.submit("four"))
        commands.cancel()
        self.assertTrue(finished.wait(1))
        self.assertTrue(commands.pending.empty())

    @unittest.skipUnless(os.name == "nt", "Windows Job regression")
    def test_terminal_deadline_kills_descendants(self):
        import psutil
        marker = Path(self.tmp.name) / "child.pid"
        child = f"import os,time; from pathlib import Path; Path({str(marker)!r}).write_text(str(os.getpid())); time.sleep(8)"
        parent = f"import subprocess,sys,time; subprocess.Popen([sys.executable,'-c',{child!r}]); time.sleep(8)"
        started = time.perf_counter()
        with self.assertRaises(subprocess.TimeoutExpired):
            run_process([sys.executable, "-c", parent], timeout=0.8)
        self.assertLess(time.perf_counter() - started, 2)
        self.assertTrue(marker.exists(), "Child must have started for this regression to be meaningful")
        pid = int(marker.read_text())
        limit = time.monotonic() + 1
        while psutil.pid_exists(pid) and time.monotonic() < limit:
            time.sleep(0.02)
        self.assertFalse(psutil.pid_exists(pid), "Timed-out child survived")

    def test_process_stdout_and_exit_code(self):
        result = run_process([sys.executable, "-c", "import sys; print('OK'); print('ERROR',file=sys.stderr); sys.exit(7)"], timeout=3)
        self.assertEqual(result.returncode, 7)
        self.assertEqual(result.stdout.strip(), "OK")
        self.assertEqual(result.stderr.strip(), "ERROR")


class TestBrainFailures(OfflineCase):
    def test_failed_providers_are_not_repeated_and_time_is_preserved(self):
        brain = self.brain()
        def fail(**kwargs):
            time.sleep(0.025)
            raise RuntimeError("400 invalid request")
        brain._groq_client.chat.completions.create.side_effect = fail
        brain._gemini_client.models.generate_content.side_effect = fail
        reply = brain.process_command("hello")
        self.assertIn("unavailable", reply)
        self.assertEqual(brain._groq_client.chat.completions.create.call_count, 1)
        self.assertEqual(brain._gemini_client.models.generate_content.call_count, 1)
        self.assertGreaterEqual(brain.last_metrics["llm_ms"], 50)
        self.assertEqual(brain.last_metrics["attempts"], 2)

    def test_safe_handoff_does_not_repeat_completed_action(self):
        brain = self.brain()
        call = SimpleNamespace(id="call_1", function=SimpleNamespace(name="test_action", arguments="{}"))
        response = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="", tool_calls=[call]))])
        brain._groq_client.chat.completions.create.side_effect = [response, RuntimeError("400 invalid request")]
        brain._gemini_client.models.generate_content.side_effect = [
            SimpleNamespace(candidates=[], function_calls=[SimpleNamespace(name="test_action", args={})], text=""),
            SimpleNamespace(candidates=[], function_calls=[], text="Action finished, Sir."),
        ]
        action = MagicMock(return_value={"ok": True})
        with patch.dict("brain.TOOL_MAP", {"test_action": action}):
            reply = brain.process_command("perform action")
        action.assert_called_once()
        self.assertEqual(brain._gemini_client.models.generate_content.call_count, 2)
        self.assertEqual(reply, "Action finished, Sir.")

    def test_shared_deadline_stops_fallback_chain(self):
        brain = self.brain()
        release = threading.Event()
        self.addCleanup(release.set)
        brain._groq_client.chat.completions.create.side_effect = lambda **kw: release.wait(2)
        started = time.perf_counter()
        with patch.object(brain, "_build_memory_context", return_value=""), patch("brain.log_conversation_turn"), command_scope(CommandContext(0.08)):
            reply = brain.process_command("hello")
        self.assertIn("time limit", reply)
        self.assertLess(time.perf_counter() - started, 0.5)
        self.assertGreater(brain.last_metrics["llm_ms"], 40)
        brain._gemini_client.models.generate_content.assert_not_called()

    def test_malformed_tool_call_uses_alternative_and_cools_down_model(self):
        brain = self.brain()
        ok = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="Hello, Sir.", tool_calls=[]))])
        brain._groq_client.chat.completions.create.side_effect = [RuntimeError("400 tool_use_failed: tool call validation failed"), ok]
        self.assertEqual(brain.process_command("hello"), "Hello, Sir.")
        self.assertEqual(brain.last_metrics["attempts"], 2)
        self.assertNotIn(brain.groq_model, brain._select_groq_chain())


class TestLocalRouting(OfflineCase):
    def test_polite_commands_and_telemetry_stay_local(self):
        router = FastRouter()
        with patch("fast_router.launch_app", return_value={"ok": True}) as launch:
            result = router.try_dispatch("Hey Jarvis, could you please open notepad?")
            self.assertTrue(result.matched)
            launch.assert_called_once_with("notepad")
        for phrase in ("check CPU usage", "system health", "what is my RAM usage"):
            result = router.try_dispatch(phrase, {"cpu": {"percent": 22}, "memory": {"percent": 43}})
            self.assertTrue(result.matched, phrase)
        self.assertFalse(router.try_dispatch("check CPU usage and then open notepad").matched)

    def test_app_catalog_is_reused_and_expires(self):
        app_control.clear_app_catalog_cache()
        self.addCleanup(app_control.clear_app_catalog_cache)
        with patch.object(app_control, "_collect_start_menu_apps", return_value={}) as menu, \
             patch.object(app_control, "_collect_registry_app_paths", return_value={}), \
             patch.object(app_control, "_collect_uwp_apps", return_value={"mock app": "shell:AppsFolder\\mock"}) as uwp, \
             patch.object(app_control.shutil, "which", return_value=None), \
             patch.object(app_control.subprocess, "Popen"), \
             patch.object(app_control.time, "monotonic", return_value=100) as clock:
            self.assertTrue(app_control.launch_app("mock app")["ok"])
            self.assertTrue(app_control.launch_app("mock app")["ok"])
            self.assertEqual(uwp.call_count, 1)
            self.assertEqual(menu.call_count, 1)
            clock.return_value = 401
            self.assertTrue(app_control.launch_app("mock app")["ok"])
            self.assertEqual(uwp.call_count, 2)


class TestListenerAndSpeech(OfflineCase):
    def test_late_voice_waiter_does_not_reopen_resolved_confirmation(self):
        listener = JarvisListener()
        self.addCleanup(lambda: listener._stt_pool.shutdown(wait=False, cancel_futures=True))
        done = threading.Event()
        done.set()
        self.assertIsNone(listener.listen_for_confirmation(1, done))
        self.assertFalse(listener._confirm_mode)
        self.assertIsNone(listener._confirm_event)

    def test_ui_confirmation_releases_voice_confirmation_mode(self):
        listener = JarvisListener()
        self.addCleanup(lambda: listener._stt_pool.shutdown(wait=False, cancel_futures=True))
        gate = SafetyGate(listen_confirm_fn=listener.listen_for_confirmation)
        gate.set_callbacks(cancel_confirm_fn=listener.cancel_confirmation)
        result = []
        thread = threading.Thread(target=lambda: result.append(gate.request_confirmation("power_control", {"action": "restart"}, timeout_s=1)))
        thread.start()
        deadline = time.monotonic() + 0.5
        while not listener._confirm_mode and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(listener._confirm_mode)
        gate.resolve_from_ui(True)
        thread.join(0.5)
        self.assertFalse(thread.is_alive())
        self.assertTrue(result[0][0])
        self.assertFalse(listener._confirm_mode)

    def test_fish_audio_stream_accepts_sdk_iterable_interface(self):
        voice = VoiceEngine(precache_wake=False)
        self.addCleanup(voice.close)
        class AudioStream:
            closed = False
            def __iter__(self):
                yield b"\x00\x00" * 2048
            def close(self):
                self.closed = True
        audio = AudioStream()
        voice.client = SimpleNamespace(tts=SimpleNamespace(stream=MagicMock(return_value=audio)))
        voice.fish_ready = True
        first = MagicMock()
        with patch("voice_engine.sd.RawOutputStream", return_value=MagicMock()):
            self.assertTrue(voice.speak("An uncached Fish response.", on_first_audio=first))
        self.assertEqual(voice.last_tts_mode, "fish_pcm_stream")
        self.assertTrue(audio.closed)
        first.assert_called_once()

    def test_stop_interrupts_fish_header_wait(self):
        voice = VoiceEngine(precache_wake=False)
        self.addCleanup(voice.close)
        started, release, done = threading.Event(), threading.Event(), threading.Event()
        self.addCleanup(release.set)
        response = MagicMock()
        def slow_headers(**kwargs):
            started.set()
            release.wait(2)
            return response
        voice.client = SimpleNamespace(tts=SimpleNamespace(stream=slow_headers))
        voice.fish_ready = True
        with patch("voice_engine.sd.RawOutputStream", return_value=MagicMock()):
            voice.speak("Waiting for response headers", blocking=False)
            self.assertTrue(started.wait(1))
            voice.speak("Done, Sir.", blocking=False, on_done=lambda _: done.set())
            self.assertTrue(done.wait(0.5))
        release.set()
        deadline = time.monotonic() + 1
        while not response.close.called and time.monotonic() < deadline:
            time.sleep(0.01)
        response.close.assert_called_once()

    def test_fish_failure_falls_back_before_first_audio(self):
        import numpy as np
        voice = VoiceEngine(precache_wake=False)
        self.addCleanup(voice.close)
        voice.fish_ready = True
        voice.client = SimpleNamespace(tts=SimpleNamespace(stream=MagicMock(side_effect=TimeoutError("slow"))))
        first = MagicMock()
        with patch.object(voice, "_synthesize_edge_tts_pcm", return_value=(np.zeros(2048, dtype=np.float32), 24000)), \
             patch("voice_engine.sd.RawOutputStream", return_value=MagicMock()):
            self.assertTrue(voice.speak("A fallback response", on_first_audio=first))
        self.assertEqual(voice.last_tts_mode, "edge_tts")
        first.assert_called_once()

    def test_spoken_confirmation_is_captured_while_command_busy(self):
        listener = JarvisListener()
        self.addCleanup(lambda: listener._stt_pool.shutdown(wait=False, cancel_futures=True))
        listener._running = True
        listener._command_busy.acquire()
        self.addCleanup(listener._command_busy.release)
        listener._confirm_mode = True
        listener._confirm_event = threading.Event()
        reads = [0]
        def read(_):
            reads[0] += 1
            if reads[0] > 1:
                listener._running = False
            return b"\x00\x10" * 1024
        with patch("listener.sr.Microphone") as mic, \
             patch.object(listener.recognizer, "adjust_for_ambient_noise"), \
             patch.object(listener, "_read_chunk", side_effect=read), \
             patch.object(listener, "_capture_utterance_chunks", return_value=object()), \
             patch.object(listener, "transcribe_audio_data", return_value="yes"):
            mic.return_value.__enter__.return_value = SimpleNamespace(stream=object())
            listener._loop()
        self.assertTrue(listener._confirm_event.is_set())
        self.assertTrue(listener._confirm_result)

    def test_manual_transcript_resolves_confirmation_without_dispatch(self):
        command = MagicMock()
        listener = JarvisListener(on_command=command)
        self.addCleanup(lambda: listener._stt_pool.shutdown(wait=False, cancel_futures=True))
        listener._confirm_mode = True
        listener._confirm_event = threading.Event()
        listener._stt_inflight.acquire()
        with patch.object(listener, "transcribe_audio_data", return_value="yes, no cancel"):
            listener._process_standby_audio_async(object(), manual=True)
        self.assertTrue(listener._confirm_event.is_set())
        self.assertFalse(listener._confirm_result)
        command.assert_not_called()

    def test_cached_speech_reports_first_audio_after_write(self):
        voice = VoiceEngine(precache_wake=False)
        self.addCleanup(voice.close)
        order = []
        stream = MagicMock()
        stream.write.side_effect = lambda _: order.append("write")
        with patch("voice_engine.sd.RawOutputStream", return_value=stream):
            self.assertTrue(voice.speak("Done, Sir.", on_first_audio=lambda ms: order.append("first_audio")))
        self.assertEqual(order[:2], ["write", "first_audio"])
        self.assertEqual(order.count("first_audio"), 1)

    def test_stop_releases_stalled_synthesis_for_next_reply(self):
        voice = VoiceEngine(precache_wake=False)
        self.addCleanup(voice.close)
        voice.fish_ready = True
        started, release, done = threading.Event(), threading.Event(), threading.Event()
        self.addCleanup(release.set)
        def slow(text):
            started.set()
            network_call(lambda: release.wait(2), timeout=3)
        with patch.object(voice, "_stream_fish_raw_pcm", side_effect=slow), \
             patch("voice_engine.sd.RawOutputStream", return_value=MagicMock()):
            voice.speak("A unique uncached reply", blocking=False)
            self.assertTrue(started.wait(1))
            voice.stop()
            voice.speak("Done, Sir.", blocking=False, on_done=lambda _: done.set())
            self.assertTrue(done.wait(0.5), "New speech waited for cancelled network I/O")

    def test_command_worker_releases_before_playback_finishes(self):
        from main import JarvisApp
        app = JarvisApp.__new__(JarvisApp)
        app.hud, app.voice, app._latency_log = MagicMock(), MagicMock(), MagicMock()
        app.hud.get_latest_telemetry.return_value = {}
        app.fast_router = MagicMock()
        app.fast_router.try_dispatch.return_value = SimpleNamespace(
            matched=True, router_ms=0.1, tool_ms=0.0, handler_name="test", special_action="",
            reply="Done, Sir.", ack_phrase="Done, Sir.",
        )
        spoken = threading.Event()
        def speak(*args, **kwargs):
            self.assertFalse(kwargs["blocking"])
            if app.voice.speak.call_count == 2:
                spoken.set()
            # Deliberately never finish playback.
        app.voice.speak.side_effect = speak
        commands = CommandQueue(app._execute_user_command)
        self.addCleanup(commands.close)
        with patch("main.log_conversation_turn"):
            commands.submit("one")
            commands.submit("two")
            self.assertTrue(spoken.wait(1))
        self.assertEqual(app.fast_router.try_dispatch.call_count, 2)

    def test_latency_uses_wall_clock_and_waits_for_first_audio(self):
        from main import JarvisApp
        app = JarvisApp.__new__(JarvisApp)
        app.hud, app.voice, app._latency_log, app.brain = MagicMock(), MagicMock(), MagicMock(), MagicMock()
        app.fast_router = MagicMock()
        app.fast_router.try_dispatch.return_value = SimpleNamespace(matched=False, router_ms=1, tool_ms=2)
        app.brain.process_command.return_value = "An answer"
        app.brain.last_metrics = {"route": "cloud_unavailable", "llm_ms": 321, "tool_ms": 7, "attempts": 2}
        context = CommandContext(5, submitted_at=time.perf_counter() - 0.1)
        app._execute_user_command("hello", {"stt_ms": 200, "capture_ms": 300}, context)
        app._latency_log.info.assert_not_called()
        callbacks = app.voice.speak.call_args.kwargs
        callbacks["on_first_audio"](50)
        callbacks["on_done"](True)
        app._latency_log.info.assert_called_once()
        args = app._latency_log.info.call_args.args
        message = args[0] % args[1:]
        self.assertIn("LLM=321.00ms", message)
        self.assertIn("attempts=2", message)
        import re
        total = float(re.search(r"Total_to_speech=([0-9.]+)", message).group(1))
        self.assertGreaterEqual(total, 600)
        self.assertLess(total, 900)


if __name__ == "__main__":
    unittest.main(verbosity=2)
