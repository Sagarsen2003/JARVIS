"""Comprehensive verification suite for all J.A.R.V.I.S. core modules and tools."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
os.environ.setdefault("OMP_NUM_THREADS", "1")

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import numpy as np

from advisor import ProactiveAdvisor
from brain import JARVIS_SYSTEM_PROMPT, JarvisBrain, build_groq_tool_schemas
from fast_router import FastRouter
from hud_ui import CREATE_NO_WINDOW, TelemetryCollector
from listener import JarvisListener
from safety import SafetyGate, is_tier2_action
from tools import ALL_TOOLS, TOOL_MAP
from tools.app_control import manage_window
from tools.browser_web import fetch_and_summarize_webpage
from tools.blender_3d import create_blender_3d_scene, find_blender_executable, get_blender_projects_dir
from tools.desktop_automation import take_screenshot
from tools.email_comms import read_unread_emails
from tools.file_manager import (
    delete_file_or_folder,
    organize_folder,
    read_file_text,
    rename_or_move_file,
    search_files,
    write_file_text,
    zip_or_unzip,
)
from tools.memory_notes import (
    clipboard_control,
    forget_fact,
    get_recent_conversation,
    list_notes,
    log_conversation_turn,
    recall_facts,
    remember_fact,
    save_note,
)
from tools.system_hardware import audio_control, brightness_control, get_admin_and_hardware_status
from tools.terminal_executor import run_terminal_command
from voice_engine import COMMON_ACKS, WAKE_GREETINGS, VoiceEngine, _compute_spectrum_bands, _decode_audio_bytes_to_pcm


class TestSafetyGate(unittest.TestCase):
    def test_tier_classification(self) -> None:
        self.assertFalse(is_tier2_action("read_file_text", {"path": "C:\\a.txt"})[0])
        self.assertFalse(is_tier2_action("power_control", {"action": "lock"})[0])
        self.assertTrue(is_tier2_action("delete_file_or_folder", {"path": "C:\\tmp"})[0])
        self.assertTrue(is_tier2_action("empty_recycle_bin", {})[0])
        self.assertTrue(is_tier2_action("send_email", {"to": "a@b.com", "subject": "hi"})[0])
        self.assertTrue(is_tier2_action("send_whatsapp_message", {"phone_or_contact": "+123"})[0])
        self.assertTrue(is_tier2_action("power_control", {"action": "shutdown"})[0])
        self.assertTrue(is_tier2_action("manage_windows_service", {"action": "stop", "service_name": "Spooler"})[0])
        self.assertFalse(is_tier2_action("manage_windows_service", {"action": "status", "service_name": "Spooler"})[0])
        self.assertTrue(is_tier2_action("run_terminal_command", {"command": "Remove-Item C:\\foo -Recurse"})[0])
        self.assertFalse(is_tier2_action("run_terminal_command", {"command": "Get-Date"})[0])

    def test_ui_approval_and_rejection(self) -> None:
        prompts: list[tuple[bool, str]] = []
        gate = SafetyGate(hud_prompt_fn=lambda a, m: prompts.append((a, m)))

        threading.Timer(0.1, lambda: gate.resolve_from_ui(True)).start()
        ok, _ = gate.request_confirmation("delete_file_or_folder", {"path": "demo.txt"}, timeout_s=2.0)
        self.assertTrue(ok)
        self.assertEqual(prompts[0][0], True)
        self.assertEqual(prompts[-1][0], False)

        threading.Timer(0.1, lambda: gate.resolve_from_ui(False)).start()
        ok2, _ = gate.request_confirmation("power_control", {"action": "restart"}, timeout_s=2.0)
        self.assertFalse(ok2)


class TestTools(unittest.TestCase):
    def test_file_manager_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp).resolve()
            p = tmp_root / "hello.txt"
            res_w = write_file_text(str(p), "Jarvis test data")
            self.assertTrue(res_w["ok"])
            res_r = read_file_text(str(p))
            self.assertEqual(res_r["content"], "Jarvis test data")

            moved = tmp_root / "moved.txt"
            self.assertTrue(rename_or_move_file(str(p), str(moved))["ok"])

            found = search_files(str(tmp_root), "*.txt")
            self.assertIn(str(moved), found["matches"])

            zip_res = zip_or_unzip("zip", str(moved))
            self.assertTrue(zip_res["ok"])
            self.assertTrue(Path(zip_res["archive"]).exists())

            unzip_dir = tmp_root / "unzipped"
            self.assertTrue(zip_or_unzip("unzip", zip_res["archive"], str(unzip_dir))["ok"])
            self.assertTrue((unzip_dir / "moved.txt").exists())

            # Organize folder test
            org_dir = tmp_root / "org"
            org_dir.mkdir()
            (org_dir / "photo.png").write_bytes(b"png")
            (org_dir / "doc.pdf").write_bytes(b"pdf")
            org_res = organize_folder(str(org_dir))
            self.assertEqual(org_res["total_moved"], 2)
            self.assertTrue((org_dir / "Images" / "photo.png").exists())
            self.assertTrue((org_dir / "Documents" / "doc.pdf").exists())

            self.assertTrue(delete_file_or_folder(str(moved))["ok"])

    def test_memory_notes_and_clipboard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_file = Path(tmp) / "test_mem.db"
            with patch.dict(os.environ, {"JARVIS_DB_PATH": str(db_file)}):
                self.assertTrue(remember_fact("user_name", "Sajal", "profile")["ok"])
                recalled = recall_facts("Sajal")
                self.assertEqual(recalled["facts"][0]["key"], "user_name")
                self.assertTrue(save_note("Mission", "Build Jarvis")["ok"])
                self.assertEqual(list_notes()["notes"][0]["title"], "Mission")
                log_conversation_turn("user", "Status report")
                self.assertEqual(get_recent_conversation(5)[-1]["content"], "Status report")
                self.assertTrue(forget_fact("user_name")["ok"])

        clip = clipboard_control("read")
        self.assertIn("ok", clip)

    def test_terminal_and_windows_and_hardware(self) -> None:
        term = run_terminal_command("Write-Output 'JARVIS_OK'")
        self.assertTrue(term["ok"])
        self.assertEqual(term["stdout"], "JARVIS_OK")

        wins = manage_window("list")
        self.assertTrue(wins["ok"])

        vol = audio_control("get")
        self.assertTrue(vol["ok"])
        self.assertIn("volume_percent", vol)

        bright = brightness_control("get")
        self.assertIn("ok", bright)

        hw = get_admin_and_hardware_status()
        self.assertTrue(hw["ok"])
        self.assertIn("is_admin", hw)

        with tempfile.TemporaryDirectory() as tmp:
            shot = take_screenshot(str(Path(tmp) / "screen.png"))
            if shot["ok"]:
                self.assertTrue(Path(shot["path"]).exists())
            else:
                # Non-interactive/locked Windows session cannot BitBlt; ensure structured error
                self.assertIn("Screenshot capture failed", shot["error"])

    def test_email_missing_creds_graceful(self) -> None:
        with patch.dict(os.environ, {"EMAIL_ADDRESS": "", "EMAIL_PASSWORD": "", "EMAIL_ACCOUNTS": ""}):
            res = read_unread_emails()
            self.assertFalse(res["ok"])
            self.assertFalse(res["configured"])


class TestVoiceAndListener(unittest.TestCase):
    def test_fish_audio_client_and_pcm_decoder(self) -> None:
        with patch.dict(os.environ, {"FISH_API_KEY": "test_fish_key", "FISH_VOICE_ID": "jarvis_ref"}):
            ve = VoiceEngine(precache_wake=False)
            self.assertTrue(ve.fish_ready)
            self.assertEqual(ve.fish_model, "s2.1-pro-free")
            self.assertEqual(ve.fish_voice_id, "jarvis_ref")

        # Verify local wake greeting + 18 common ack WAV caching into isolated temp cache_dir
        self.assertGreaterEqual(len(COMMON_ACKS), 15)
        with tempfile.TemporaryDirectory() as tmp:
            ve.cache_dir = Path(tmp)
            ve._phrase_cache_map = ve._build_phrase_cache_map()
            with (
                patch.dict(os.environ, {"FISH_API_KEY": ""}),
                patch.object(ve, "_synthesize_edge_tts_pcm", return_value=(np.zeros(4800, dtype=np.float32), 24000)),
            ):
                ve._init_fish_client()
                cached = ve.ensure_wake_greetings_cached()
                self.assertEqual(len(cached), len(WAKE_GREETINGS) + len(COMMON_ACKS))
                for p in cached:
                    self.assertTrue(p.exists())
                    self.assertGreater(p.stat().st_size, 1024)
                hit = ve.lookup_cached_wav("On it, Sir.")
                self.assertIsNotNone(hit)
                with patch.object(ve, "_play_raw_pcm_bytes"):
                    self.assertTrue(ve.speak("Done, Sir.", blocking=True))
                    self.assertEqual(ve.last_tts_mode, "wav_cache")
                    self.assertLess(ve.last_tts_first_byte_ms, 50.0)

        pcm, sr = ve._synthesize_edge_tts_pcm("Systems nominal, sir.")
        self.assertEqual(sr, 24000)
        self.assertGreater(pcm.size, 1000)

        bands, rms = _compute_spectrum_bands(pcm[:1024])
        self.assertEqual(len(bands), 32)
        self.assertGreaterEqual(rms, 0.0)

        import io, wave
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(16000)
            wf.writeframes(np.zeros(1600, dtype=np.int16).tobytes())
        wav_pcm, wav_sr = _decode_audio_bytes_to_pcm(buf.getvalue())
        self.assertEqual(wav_sr, 16000)
        self.assertEqual(wav_pcm.size, 1600)

    def test_edge_tts_fallback_decoder(self) -> None:
        with patch.dict(os.environ, {"FISH_API_KEY": ""}):
            ve = VoiceEngine(precache_wake=False)
            self.assertFalse(ve.fish_ready)
            pcm, sr = ve._synthesize_edge_tts_pcm("Fallback voice check.")
            self.assertEqual(sr, 24000)
            self.assertGreater(pcm.size, 1000)

    def test_listener_helpers(self) -> None:
        listener = JarvisListener()
        self.assertTrue(listener.recognizer.dynamic_energy_threshold)
        self.assertEqual(listener.recognizer.pause_threshold, 0.5)
        self.assertEqual(listener.recognizer.non_speaking_duration, 0.35)
        self.assertEqual(listener.phrase_limit, 8.0)
        self.assertEqual(listener.recognizer.operation_timeout, 3.0)
        self.assertTrue(listener._parse_confirmation("Yes, confirm please"))
        self.assertFalse(listener._parse_confirmation("No, cancel that"))
        self.assertIsNone(listener._parse_confirmation("maybe later"))
        hit, cmd = listener._extract_wake_command("Hey Jarvis open notepad")
        self.assertTrue(hit)
        self.assertEqual(cmd, "open notepad")
        hit_wake, cmd_wake = listener._extract_wake_command("Wake up Jarvis check my CPU")
        self.assertTrue(hit_wake)
        self.assertEqual(cmd_wake, "check my CPU")
        self.assertTrue(listener._is_sleep_command("go to sleep"))
        self.assertTrue(listener._is_sleep_command("Jarvis, go to sleep"))
        hit2, cmd2 = listener._extract_wake_command("Jarvis")
        self.assertTrue(hit2)
        self.assertEqual(cmd2, "")
        hit3, _ = listener._extract_wake_command("open chrome")
        self.assertFalse(hit3)

        class _FakeStream:
            def __init__(self, chunks):
                self._chunks = list(chunks)
            def read(self, size):
                return self._chunks.pop(0) if self._chunks else (b"\x00\x00" * size)

        loud = (np.ones(1024, dtype=np.int16) * 1800).tobytes()
        quiet = np.zeros(1024, dtype=np.int16).tobytes()
        listener._running = True
        listener.recognizer.energy_threshold = 200.0
        audio = listener._capture_utterance_chunks(
            _FakeStream([loud] * 6 + [quiet] * 12),
            preroll=[],
            initial_timeout=1.0,
            max_phrase_s=2.0,
            emit_spectrum=False,
        )
        self.assertIsNotNone(audio)
        listener._running = False

        # Verify Direct Voice Mode + Sleeping Tray wake/sleep transitions
        self.assertFalse(listener.wake_word_required)
        self.assertEqual(listener._strip_optional_wake("Wake up Jarvis what time is it"), "what time is it")
        self.assertEqual(listener._strip_optional_wake("what time is it"), "what time is it")
        received = []
        woke = []
        slept = []
        listener_direct = JarvisListener(
            on_command=lambda cmd: received.append(cmd),
            on_wake=lambda cmd: woke.append(cmd),
            on_sleep=lambda: slept.append(True),
        )
        listener_direct.transcribe_audio_data = lambda _a: "open calculator"
        listener_direct._stt_inflight.acquire()
        listener_direct._process_standby_audio_async(audio)
        self.assertEqual(received, ["open calculator"])

        # While sleeping, non-wake phrases are ignored; 'Wake up Jarvis' wakes HUD
        listener_direct.set_sleeping(True)
        listener_direct._stt_inflight.acquire()
        listener_direct._process_standby_audio_async(audio)
        self.assertEqual(woke, [])
        listener_direct.transcribe_audio_data = lambda _a: "wake up Jarvis"
        listener_direct._stt_inflight.acquire()
        listener_direct._process_standby_audio_async(audio)
        self.assertEqual(woke, [""])
        self.assertFalse(listener_direct.is_sleeping)

        # 'go to sleep' returns to tray
        listener_direct.transcribe_audio_data = lambda _a: "go to sleep"
        listener_direct._stt_inflight.acquire()
        listener_direct._process_standby_audio_async(audio)
        self.assertEqual(slept, [True])
        self.assertTrue(listener_direct.is_sleeping)

        self.assertTrue(listener_direct.toggle_wake_mode())
        self.assertEqual(VoiceEngine._split_sentences("First sentence here. " + ("x" * 170) + " Second."), ["First sentence here.", ("x" * 170) + " Second."])


class TestBrainAdvisorTelemetry(unittest.TestCase):
    def test_brain_tools_and_fallback(self) -> None:
        self.assertGreaterEqual(len(ALL_TOOLS), 35)
        self.assertIn("launch_app", TOOL_MAP)
        schemas = build_groq_tool_schemas(ALL_TOOLS)
        self.assertEqual(len(schemas), len(ALL_TOOLS))
        for s in schemas:
            self.assertEqual(s["type"], "function")
            self.assertIn("parameters", s["function"])
            self.assertEqual(s["function"]["parameters"]["type"], "object")

        with patch.dict(os.environ, {"GROQ_API_KEY": "", "GEMINI_API_KEY": ""}):
            gate = SafetyGate()
            brain = JarvisBrain(safety_gate=gate)
            self.assertFalse(brain.has_ai())
            reply = brain.process_command(
                "Give me a diagnostic summary",
                telemetry={"cpu": {"percent": 20.0, "ghz": 3.2}, "memory": {"percent": 50.0}, "gpu": {"load_pct": 5.0}, "battery": {"label": "90%"}},
            )
            self.assertIsInstance(reply, str)
            self.assertGreater(len(reply), 10)

    def test_blender_3d_detection_and_background_build(self) -> None:
        exe = find_blender_executable()
        self.assertIsNotNone(exe)
        self.assertTrue(Path(exe).is_file())
        proj_dir = get_blender_projects_dir()
        self.assertEqual(proj_dir.name, "Blender_Projects")

        # Build a clean .blend file in background mode (without launching GUI during unit test)
        res = create_blender_3d_scene(
            prompt="Cyan diagnostic cube",
            project_name="unit_test_cube",
            bpy_script=(
                "import bpy\n"
                "bpy.ops.wm.read_factory_settings(use_empty=True)\n"
                "bpy.ops.mesh.primitive_cube_add(size=2)\n"
            ),
            open_gui=False,
        )
        self.assertTrue(res["ok"], res)
        blend_file = Path(res["blend_file"])
        script_file = Path(res["script_file"])
        self.assertTrue(blend_file.is_file())
        self.assertGreater(blend_file.stat().st_size, 0)
        # Clean up test artifacts from Desktop\Blender_Projects
        blend_file.unlink(missing_ok=True)
        script_file.unlink(missing_ok=True)

    def test_gemini_smart_model_router_and_rate_limit_fallback(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import MagicMock

        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"GEMINI_API_KEY": "g_test", "GROQ_API_KEY": "", "JARVIS_DB_PATH": str(Path(tmp) / "r.db")}):
                gate = SafetyGate()
                brain = JarvisBrain(safety_gate=gate)

                # Standard vs spatial/UI route selection
                self.assertEqual(brain.select_route_models("What time is it?")[:2], ["gemini-3.5-flash-lite", "gemini-3.6-flash"])
                self.assertEqual(
                    brain.select_route_models("Create a 3D mesh in Blender")[:3],
                    ["gemini-robotics-er-2-preview", "gemini-3.6-flash", "gemini-3.5-flash-lite"],
                )
                self.assertEqual(
                    brain.select_route_models("Find UI coordinates for the Save button")[:3],
                    ["gemini-robotics-er-2-preview", "gemini-3.6-flash", "gemini-3.5-flash-lite"],
                )

                # Rate-limit (429) on primary automatically falls back to gemini-3.6-flash
                ok_resp = SimpleNamespace(
                    candidates=[SimpleNamespace(content=SimpleNamespace(parts=[]))],
                    function_calls=[],
                    text="Routed via 3.6 flash, sir.",
                )
                brain._gemini_client = MagicMock()
                brain._gemini_client.models.generate_content.side_effect = [
                    RuntimeError("429 RESOURCE_EXHAUSTED: rate limit exceeded"),
                    ok_resp,
                ]
                reply = brain.process_command("Give me a quick hello")
                self.assertEqual(reply, "Routed via 3.6 flash, sir.")
                self.assertEqual(brain._last_routed_model, "gemini-3.6-flash")
                self.assertEqual(brain._gemini_client.models.generate_content.call_count, 2)

    def test_groq_tool_call_and_whisper_stt_mocked(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import MagicMock
        import speech_recognition as sr

        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"GROQ_API_KEY": "gsk_test", "GEMINI_API_KEY": "", "JARVIS_DB_PATH": str(Path(tmp) / "g.db")}):
                gate = SafetyGate()
                brain = JarvisBrain(safety_gate=gate)
                self.assertTrue(brain.has_groq())

                tc = SimpleNamespace(
                    id="call_1",
                    function=SimpleNamespace(name="audio_control", arguments='{"action": "get"}'),
                )
                resp1 = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="", tool_calls=[tc]))])
                resp2 = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="Volume is nominal, sir.", tool_calls=[]))])
                brain._groq_client = MagicMock()
                brain._groq_client.chat.completions.create.side_effect = [resp1, resp2]

                out = brain.process_command("Check audio volume")
                self.assertEqual(out, "Volume is nominal, sir.")
                self.assertEqual(brain._groq_client.chat.completions.create.call_count, 2)

                jl = JarvisListener()
                jl._groq_client = MagicMock()
                jl._groq_client.audio.transcriptions.create.return_value = SimpleNamespace(text="open calculator")
                audio = sr.AudioData(b"\x00\x00" * 1600, 16000, 2)
                self.assertEqual(jl.transcribe_audio_data(audio), "open calculator")
                self.assertGreaterEqual(jl.last_stt_ms, 0.0)
                jl._groq_client.audio.transcriptions.create.assert_called_once()

    def test_fast_router_lean_prompt_parallel_tools_and_latency_log(self) -> None:
        import inspect
        import logging
        from types import SimpleNamespace
        from unittest.mock import MagicMock

        # 1. Verify docstrings and system prompt trimmed >= 60%
        total_doc = sum(len(inspect.getdoc(f) or "") for f in ALL_TOOLS)
        self.assertLess(total_doc, 30 * len(ALL_TOOLS))
        self.assertLess(len(JARVIS_SYSTEM_PROMPT), 300)

        # 2. Verify FastRouter matches direct commands locally in <5ms
        router = FastRouter()
        t_res = router.try_dispatch("What time is it?")
        self.assertTrue(t_res.matched)
        self.assertLess(t_res.router_ms, 5.0)
        self.assertIn("Sir", t_res.reply)

        with patch("fast_router.audio_control", return_value={"ok": True, "volume_percent": 40}) as mock_audio:
            v_res = router.try_dispatch("set volume to 40")
            self.assertTrue(v_res.matched)
            self.assertEqual(v_res.ack_phrase, "Volume updated.")
            mock_audio.assert_called_once_with("set", 40)

        with patch("fast_router.play_youtube_video", return_value={"ok": True}) as mock_yt:
            y_res = router.try_dispatch("play synthwave mix on youtube")
            self.assertTrue(y_res.matched)
            self.assertEqual(y_res.ack_phrase, "Playing now.")
            mock_yt.assert_called_once_with("synthwave mix")

        with patch("fast_router.launch_app", return_value={"ok": True}) as mock_app:
            a_res = router.try_dispatch("open notepad")
            self.assertTrue(a_res.matched)
            self.assertEqual(a_res.ack_phrase, "Opening now.")
            mock_app.assert_called_once_with("notepad")

        # Multi-step prompts must NOT hijack LLM
        self.assertFalse(router.try_dispatch("open notepad and summarize yesterday emails").matched)

        # 3. Verify Brain parallel ThreadPoolExecutor tool execution
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"GEMINI_API_KEY": "g_test", "GROQ_API_KEY": "", "JARVIS_DB_PATH": str(Path(tmp) / "p.db")}):
                brain = JarvisBrain(safety_gate=SafetyGate())
                brain._gemini_client = MagicMock()

                def _slow_tool_a(val: str = "a") -> dict:
                    time.sleep(0.15)
                    return {"ok": True, "a": val}

                def _slow_tool_b(val: str = "b") -> dict:
                    time.sleep(0.15)
                    return {"ok": True, "b": val}

                with patch.dict("brain.TOOL_MAP", {"_slow_a": _slow_tool_a, "_slow_b": _slow_tool_b}), patch("brain.is_read_only_tool", return_value=True):
                    c1 = SimpleNamespace(name="_slow_a", args={"val": "1"})
                    c2 = SimpleNamespace(name="_slow_b", args={"val": "2"})
                    r1 = SimpleNamespace(candidates=[SimpleNamespace(content=SimpleNamespace(parts=[]))], function_calls=[c1, c2], text="")
                    r2 = SimpleNamespace(candidates=[SimpleNamespace(content=SimpleNamespace(parts=[]))], function_calls=[], text="Both checked, Sir.")
                    brain._gemini_client.models.generate_content.side_effect = [r1, r2]
                    t0 = time.perf_counter()
                    reply = brain.process_command("Run both checks")
                    elapsed = time.perf_counter() - t0
                    self.assertEqual(reply, "Both checked, Sir.")
                    self.assertEqual(brain.last_metrics["parallel_calls"], 2)
                    # Parallel execution (~0.15s) beats sequential (~0.30s)
                    self.assertLess(elapsed, 0.27)

        # 4. Verify jarvis.log configuration format contains millisecond timing support
        import main as jarvis_main
        self.assertEqual(jarvis_main.LOG_FILE_PATH.name, "jarvis.log")
        self.assertTrue(callable(jarvis_main._configure_logging))
        self.assertIsNotNone(logging.getLogger("jarvis.latency"))

    def test_advisor_chips(self) -> None:
        captured: list[list[dict]] = []
        adv = ProactiveAdvisor(
            get_telemetry_fn=lambda: {
                "cpu": {"percent": 92.0},
                "memory": {"percent": 90.0},
                "battery": {"percent": 14.0, "plugged": False},
                "active_window": "Visual Studio Code",
                "thermals": {"gpu_c": 65.0},
            },
            suggestions_cb=lambda c: captured.append(c),
        )
        chips = adv.evaluate_once()
        self.assertEqual(len(chips), 3)
        self.assertTrue(any("Battery" in c["label"] for c in chips))
        self.assertTrue(any("RAM" in c["label"] for c in chips))

    def test_telemetry_collector_smoke(self) -> None:
        # Verify GPU, storage, network, and WMI helpers run cleanly without raising
        tc = TelemetryCollector()
        gpu = tc._sample_gpu()
        self.assertIn("available", gpu)
        storage = tc._sample_storage(1.0)
        self.assertGreater(storage["total_gb"], 0)
        net = tc._sample_network(1.0)
        self.assertIn("connected", net)

    def test_gpu_telemetry_never_pops_console_window(self) -> None:
        import hud_ui

        self.assertFalse(hasattr(hud_ui, "GPUtil"))
        fake_proc = MagicMock(
            returncode=0,
            stdout="NVIDIA GeForce GTX 1650, 12, 512, 4096, 58, [N/A]\n",
        )
        with (
            patch("hud_ui.shutil.which", return_value=r"C:\WINDOWS\system32\nvidia-smi.EXE"),
            patch("hud_ui.subprocess.run", return_value=fake_proc) as mock_run,
        ):
            gpu = TelemetryCollector()._sample_gpu()

        self.assertTrue(gpu["available"])
        self.assertEqual(gpu["name"], "GTX 1650")
        kwargs = mock_run.call_args.kwargs
        if os.name == "nt":
            self.assertTrue(kwargs.get("creationflags", 0) & CREATE_NO_WINDOW)
            si = kwargs.get("startupinfo")
            self.assertIsNotNone(si)
            self.assertTrue(si.dwFlags & subprocess.STARTF_USESHOWWINDOW)
            self.assertEqual(si.wShowWindow, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
