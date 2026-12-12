"""Main Orchestrator for J.A.R.V.I.S. — Admin Core, System Tray (--minimized) & Ultra-Low Latency Pipeline."""

from __future__ import annotations

import argparse
import ctypes
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
os.environ.setdefault("OMP_NUM_THREADS", "1")

from dotenv import load_dotenv
from PyQt6.QtCore import Qt
from PyQt6.QtGui import QAction, QColor, QFont, QIcon, QPainter, QPen, QPixmap
from PyQt6.QtWidgets import QApplication, QMenu, QSystemTrayIcon

from advisor import ProactiveAdvisor
from brain import JarvisBrain
from command_runtime import CommandCancelled, CommandTimeout, CommandQueue, checkpoint, current_context
from fast_router import FastRouter
from hud_ui import JarvisHudWindow
from listener import JarvisListener
from safety import SafetyGate
from tools.memory_notes import log_conversation_turn
from tools.app_control import warm_app_catalog
from voice_engine import VoiceEngine

LOG_FILE_PATH = Path(__file__).resolve().parent / "jarvis.log"
RUNTIME_STATUS_PATH = Path(__file__).resolve().parent / "cache" / "runtime_status.json"


def _configure_logging() -> None:
    level_name = os.getenv("JARVIS_LOG_LEVEL", "INFO").upper()
    level = getattr(logging, level_name, logging.INFO)
    fmt = logging.Formatter(
        fmt="%(asctime)s.%(msecs)03d [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    file_handler = RotatingFileHandler(
        LOG_FILE_PATH,
        maxBytes=2 * 1024 * 1024,
        backupCount=2,
        encoding="utf-8",
    )
    file_handler.setFormatter(fmt)
    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(fmt)
    logging.basicConfig(
        level=level,
        handlers=[file_handler, stream_handler],
        force=True,
    )


def _is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def _relaunch_as_admin(minimized: bool = False) -> bool:
    """Request Windows Administrator privileges via UAC ShellExecuteW('runas')."""
    try:
        script_path = str(Path(__file__).resolve())
        args = [script_path, *[arg for arg in sys.argv[1:] if arg != "--elevated-child"], "--elevated-child"]
        params = subprocess.list2cmdline(args)
        show_cmd = 0 if minimized else 1
        execute = ctypes.windll.shell32.ShellExecuteW
        execute.restype = ctypes.c_void_p
        ret = execute(
            None,
            "runas",
            sys.executable,
            params,
            str(Path(__file__).resolve().parent),
            show_cmd,
        )
        return int(ret or 0) > 32
    except Exception as exc:
        logging.getLogger("jarvis.main").warning("UAC elevation skipped (%s)", exc)
        return False


def _write_runtime_status(state: str, is_admin: bool) -> None:
    """Publish this process's actual privilege level for launch diagnostics."""
    try:
        RUNTIME_STATUS_PATH.parent.mkdir(parents=True, exist_ok=True)
        temporary = RUNTIME_STATUS_PATH.with_suffix(f".{os.getpid()}.tmp")
        temporary.write_text(json.dumps({
            "pid": os.getpid(), "administrator": bool(is_admin), "state": state,
            "project": str(Path(__file__).resolve().parent), "updated_at": time.time(),
        }), encoding="utf-8")
        temporary.replace(RUNTIME_STATUS_PATH)
    except OSError as exc:
        logging.getLogger("jarvis.main").warning("Could not write launch status (%s)", exc)


def _create_jarvis_tray_icon() -> QIcon:
    """Paint a glowing cyan holographic 'J' arc-reactor tray icon dynamically."""
    pix = QPixmap(64, 64)
    pix.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pix)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)

    painter.setBrush(QColor(3, 13, 20, 240))
    painter.setPen(QPen(QColor(0, 240, 255), 3.5))
    painter.drawEllipse(4, 4, 56, 56)

    painter.setPen(QPen(QColor(255, 153, 0), 2.5))
    painter.drawArc(11, 11, 42, 42, 30 * 16, 130 * 16)
    painter.drawArc(11, 11, 42, 42, 210 * 16, 110 * 16)

    painter.setPen(QColor(230, 251, 255))
    font = QFont("Segoe UI", 24, QFont.Weight.Bold)
    painter.setFont(font)
    painter.drawText(pix.rect(), Qt.AlignmentFlag.AlignCenter, "J")
    painter.end()
    return QIcon(pix)


class JarvisApp:
    """Wires HUD, System Tray, Fish Audio RawOutputStream, SpeechRecognition Listener, Gemini Brain & Safety."""

    def __init__(self, test_hud: bool = False, minimized: bool = False, is_admin: bool = False) -> None:
        self.test_hud = test_hud
        self.minimized = minimized
        self.is_admin = is_admin
        self.ws_port = int(os.getenv("HUD_WS_PORT", "8765") or "8765")

        self.safety = SafetyGate()
        self.voice = VoiceEngine(precache_wake=True)
        self.fast_router = FastRouter()
        self.brain = JarvisBrain(safety_gate=self.safety)
        self._latency_log = logging.getLogger("jarvis.latency")
        self.hud = JarvisHudWindow(
            on_command=self.handle_user_command,
            on_stop_audio=self.stop_speaking,
            on_toggle_mic=self.toggle_mic,
            on_toggle_wake_mode=self.toggle_wake_mode,
            on_listen_now=self.listen_now,
            on_safety_decision=self.safety.resolve_from_ui,
            on_close_to_tray=self.handle_sleep_to_tray if not test_hud else None,
            start_minimized=minimized,
            ws_port=self.ws_port,
        )
        self.listener = JarvisListener(
            on_command=self.handle_user_command,
            on_interrupt=self.stop_speaking,
            on_stop_playback=self.voice.stop,
            on_wake=self.handle_wake_from_tray,
            on_sleep=self.handle_sleep_to_tray,
            is_speaking_fn=lambda: self.voice.is_speaking,
        )
        self.advisor = ProactiveAdvisor(
            get_telemetry_fn=self.hud.get_latest_telemetry,
            suggestions_cb=self.hud.update_suggestions,
            state_cb=self.hud.update_state,
        )

        self.voice.set_callbacks(
            spectrum_cb=self.hud.update_audio_spectrum,
            state_cb=self.hud.update_state,
        )
        self.listener.set_callbacks(
            spectrum_cb=self.hud.update_audio_spectrum,
            state_cb=self.hud.update_state,
        )
        self.brain._state_cb = self.hud.update_state
        self.safety.set_callbacks(
            speak_fn=lambda msg: self.voice.speak(msg, blocking=False, deadline_context=current_context()),
            listen_confirm_fn=self.listener.listen_for_confirmation,
            hud_prompt_fn=self.hud.show_safety_prompt,
            cancel_confirm_fn=self.listener.cancel_confirmation,
        )

        self.tray: QSystemTrayIcon | None = None
        self._setup_tray()
        self.commands = CommandQueue(self._execute_user_command)
        threading.Thread(target=warm_app_catalog, daemon=True, name="AppCatalogCache").start()

    def _setup_tray(self) -> None:
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return
        app = QApplication.instance()
        if app is not None:
            app.setQuitOnLastWindowClosed(False)

        tray = QSystemTrayIcon(_create_jarvis_tray_icon(), self.hud)
        tray.setToolTip("J.A.R.V.I.S. // System Core")

        menu = QMenu()
        act_wake = QAction("Wake / Show HUD", menu)
        act_listen = QAction("Listen Now", menu)
        act_sleep = QAction("Sleep to Tray", menu)
        act_quit = QAction("Quit JARVIS", menu)

        act_wake.triggered.connect(lambda: self.handle_wake_from_tray(""))
        act_listen.triggered.connect(self.listen_now)
        act_sleep.triggered.connect(self.handle_sleep_to_tray)
        act_quit.triggered.connect(self.quit_app)

        menu.addAction(act_wake)
        menu.addAction(act_listen)
        menu.addAction(act_sleep)
        menu.addSeparator()
        menu.addAction(act_quit)

        tray.setContextMenu(menu)
        tray.activated.connect(self._on_tray_activated)
        tray.show()
        self.tray = tray

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.DoubleClick,
            QSystemTrayIcon.ActivationReason.Trigger,
        ):
            if self.hud.isVisible():
                self.handle_sleep_to_tray()
            else:
                self.handle_wake_from_tray("")

    def quit_app(self) -> None:
        self.hud._force_quit = True
        app = QApplication.instance()
        if app is not None:
            app.quit()

    def handle_wake_from_tray(self, trailing_cmd: str = "") -> None:
        """Unhide/focus HUD and play pre-cached wake greeting (0ms latency)."""
        self.listener.set_sleeping(False)
        self.hud.wake_and_focus()
        if trailing_cmd:
            self.voice.play_cached_wake_greeting(blocking=False)
            threading.Thread(target=self.handle_user_command, args=(trailing_cmd,), daemon=True).start()
        else:
            self.voice.play_cached_wake_greeting(blocking=False)

    def handle_sleep_to_tray(self) -> None:
        """Hide HUD back into Windows System Tray to conserve RAM/CPU."""
        self.listener.set_sleeping(True)
        self.hud.sleep_to_tray()
        self.voice.speak("Standing by in the system tray, sir.", blocking=False)

    def stop_speaking(self) -> None:
        self.commands.cancel()
        self.safety.resolve_from_ui(False)
        self.voice.stop()
        self.hud.update_state(state="STANDBY", header_status="VOICE ONLY", transcript="Stopped. Ready for your next command.")

    def toggle_mic(self) -> None:
        if not self.listener._running:
            self.listener.start()
            self.hud.update_state(
                mic_active=True,
                wake_required=self.listener.wake_word_required,
                ticker="MICROPHONE ENABLED // SPEAK ANY COMMAND DIRECTLY",
            )
            return
        muted = self.listener.toggle_mute()
        self.hud.update_state(
            mic_active=not muted,
            ticker="MICROPHONE MUTED" if muted else "MICROPHONE ACTIVE // STANDBY DIRECT VOICE READY",
        )

    def toggle_wake_mode(self) -> None:
        wake_req = self.listener.toggle_wake_mode()
        self.hud.update_state(
            wake_required=wake_req,
            ticker="WAKE WORD MODE ('JARVIS' REQUIRED)" if wake_req else "DIRECT STANDBY VOICE MODE (NO WAKE WORD NEEDED)",
        )

    def listen_now(self) -> None:
        if not self.hud.isVisible():
            self.hud.wake_and_focus()
        self.listener.set_sleeping(False)
        if not self.listener._running:
            self.listener.start()
            time.sleep(0.35)
        self.listener.trigger_listen_now()

    def handle_user_command(self, text: str) -> None:
        clean = (text or "").strip()
        if not clean:
            return
        gate = getattr(self, "safety", None)
        if gate and gate.resolve_text(clean):
            self.listener.consume_command_metrics()
            return
        if clean.lower().strip(".!?") in ("stop", "halt", "cancel", "quiet", "never mind"):
            self.stop_speaking()
            return
        metrics = self.listener.consume_command_metrics()
        if clean.lower().strip(".!?") in ("task status", "show task status", "progress", "show progress"):
            status = self.brain.get_task_status()
            self.hud.update_state(transcript=status, ticker=status)
            return
        if not self.commands.submit(clean, metrics):
            self.hud.update_state(ticker="COMMAND QUEUE FULL // PRESS STOP TO CANCEL")
        else:
            self.hud.update_state(ticker=f"COMMAND RECEIVED: {clean[:64]}")

    def _execute_user_command(self, text, input_metrics, context) -> None:
        execution_start = time.perf_counter()
        queue_ms = (execution_start - context.submitted_at) * 1000
        stt_ms = float(input_metrics.get("stt_ms", 0.0))
        capture_ms = float(input_metrics.get("capture_ms", 0.0))
        metrics = {"route": "fast", "llm_ms": 0.0, "tool_ms": 0.0}
        router_ms = 0.0
        logged = threading.Event()

        def log_response(tts_ms=None, status="speech_started"):
            if logged.is_set():
                return
            logged.set()
            elapsed_ms = (time.perf_counter() - context.submitted_at) * 1000
            total = capture_ms + stt_ms + elapsed_ms
            self._latency_log.info(
                "[LATENCY] route=%s cmd=%r | Capture=%.2fms | STT=%.2fms | Queue=%.2fms | Router=%.2fms | LLM=%.2fms | Tool=%.2fms | TTS_first_byte=%s | Wall_since_submit=%.2fms | Total_to_speech=%s | status=%s | attempts=%d",
                metrics.get("route", "unknown"), text[:64], capture_ms, stt_ms, queue_ms, router_ms,
                metrics.get("llm_ms", 0.0), metrics.get("tool_ms", 0.0),
                f"{tts_ms:.2f}ms" if tts_ms is not None else "n/a", elapsed_ms,
                f"{total:.2f}ms" if status == "speech_started" else "n/a", status,
                metrics.get("attempts", 0),
            )

        try:
            checkpoint()
            self.voice.stop()
            telemetry = self.hud.get_latest_telemetry()
            fast = self.fast_router.try_dispatch(text, telemetry=telemetry)
            router_ms = fast.router_ms
            metrics["tool_ms"] = fast.tool_ms
            checkpoint()
            if fast.matched:
                metrics["route"] = f"fast:{fast.handler_name}"
                if fast.special_action == "sleep":
                    self.handle_sleep_to_tray()
                    log_response(status="sleep")
                    return
                if fast.special_action == "wake":
                    self.handle_wake_from_tray("")
                    log_response(status="wake")
                    return
                reply = fast.reply
                spoken = fast.ack_phrase or reply
                log_conversation_turn("user", text)
                log_conversation_turn("assistant", reply)
            else:
                self.hud.update_state(state="THINKING...", header_status="THINKING",
                                      transcript=f'"{text}"', ticker=f"PROCESSING: {text[:64]}")
                reply = self.brain.process_command(text, telemetry=telemetry)
                metrics.update(self.brain.last_metrics)
                metrics["tool_ms"] = metrics.get("tool_ms", 0.0) + fast.tool_ms
                spoken = reply
            if context.cancelled.is_set():
                log_response(status="cancelled")
                return
            if reply:
                self.hud.update_state(transcript=reply, ticker=f"JARVIS: {reply[:96]}")
                # The execution queue is released immediately. Speech owns its own
                # cancellable lifetime and reports first audio for this request only.
                self.voice.speak(spoken, blocking=False,
                                 on_first_audio=lambda ms: log_response(ms),
                                 on_done=lambda ok: log_response(status="no_audio"))
            else:
                log_response(status="no_reply")
        except CommandCancelled:
            log_response(status="cancelled")
        except CommandTimeout:
            self.hud.update_state(state="STANDBY", header_status="VOICE ONLY", transcript="Request timed out. Please try a smaller task.")
            log_response(status="timeout")
        except Exception:
            logging.getLogger("jarvis.main").exception("Command execution failed")
            self.hud.update_state(state="STANDBY", header_status="VOICE ONLY", transcript="That command failed. Please try again.")
            log_response(status="error")

    def start(self) -> int:
        admin_tag = "ADMIN" if self.is_admin else "STANDARD"
        brain_tag = self.brain.active_backend_label
        if self.voice.fish_ready:
            self.hud.update_state(
                voice_ready=True,
                voice_label=f"FISH PCM ({self.voice.fish_model})",
                ticker=f"{admin_tag} // FISH AUDIO ({self.voice.fish_model}) // {brain_tag}",
            )
        else:
            self.hud.update_state(
                voice_ready=False,
                voice_label=f"EDGE-TTS ({self.voice.edge_voice})",
                ticker=f"{admin_tag} // EDGE-TTS ({self.voice.edge_voice}) // {brain_tag}",
            )

        self.hud.update_state(wake_required=self.listener.wake_word_required)

        if self.minimized:
            # Silent low-RAM boot directly into Windows System Tray
            self.listener.set_sleeping(True)
            self.listener.start()
            self.advisor.start()
            logging.getLogger("jarvis.main").info("Booted silently in System Tray (--minimized, %s).", admin_tag)
        else:
            self.hud.show()
            self.advisor.start()
            if self.test_hud:
                self.hud.update_state(
                    mic_active=False,
                    transcript="TEST HUD mode (mic standby off). Click TALK/MIC or run launch_jarvis.bat for voice.",
                )
                threading.Thread(
                    target=lambda: (time.sleep(1.0), self.voice.play_cached_wake_greeting(blocking=True)),
                    daemon=True,
                    name="HudTestGreet",
                ).start()
            else:
                self.listener.start()
                threading.Thread(
                    target=lambda: (time.sleep(0.8), self.voice.play_cached_wake_greeting(blocking=True)),
                    daemon=True,
                    name="StartupGreeting",
                ).start()

        app = QApplication.instance()
        exit_code = app.exec() if app else 0
        self.shutdown()
        return exit_code

    def shutdown(self) -> None:
        self.commands.close()
        self.brain.close()
        self.advisor.stop()
        self.listener.stop()
        self.voice.close()
        if self.tray is not None:
            self.tray.hide()


def main() -> int:
    load_dotenv(dotenv_path=Path(__file__).resolve().parent / ".env", override=False)
    _configure_logging()

    parser = argparse.ArgumentParser(description="J.A.R.V.I.S. Holographic Desktop Assistant")
    parser.add_argument(
        "--test-hud",
        action="store_true",
        help="Launch live telemetry HUD and speak a JARVIS voice check without starting continuous mic loop.",
    )
    parser.add_argument(
        "--minimized",
        action="store_true",
        help="Boot silently into the Windows System Tray with minimal RAM/CPU until woken by voice.",
    )
    parser.add_argument(
        "--no-admin",
        action="store_true",
        help="Skip automatic UAC Administrator privilege elevation (for testing).",
    )
    parser.add_argument("--elevated-child", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()

    is_admin = _is_admin()
    if not is_admin and not args.no_admin:
        if not args.elevated_child and _relaunch_as_admin(minimized=args.minimized):
            return 0
        logging.getLogger("jarvis.main").error(
            "Administrator access was not granted. Approve the Windows UAC prompt to start JARVIS, "
            "or explicitly use --no-admin for standard mode."
        )
        return 1

    logging.getLogger("jarvis.main").info("Access mode: %s | PID=%d", "ADMINISTRATOR" if is_admin else "STANDARD", os.getpid())
    _write_runtime_status("starting", is_admin)
    app = QApplication.instance() or QApplication(sys.argv)
    try:
        jarvis = JarvisApp(test_hud=args.test_hud, minimized=args.minimized, is_admin=is_admin)
        _write_runtime_status("ready", is_admin)
        return jarvis.start()
    finally:
        _write_runtime_status("stopped", is_admin)


if __name__ == "__main__":
    sys.exit(main())
