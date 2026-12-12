"""Holographic HUD Dashboard for J.A.R.V.I.S. (PyQt6 + QWebEngineView + QWebChannel)."""

from __future__ import annotations

import asyncio
import ctypes
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional

import psutil
from PyQt6.QtCore import QFile, QIODevice, QObject, Qt, QThread, QUrl, pyqtSignal, pyqtSlot
from PyQt6.QtGui import QColor, QCursor
from PyQt6.QtWebChannel import QWebChannel
from PyQt6.QtWebEngineCore import QWebEnginePage, QWebEngineScript, QWebEngineSettings
from PyQt6.QtWebEngineWidgets import QWebEngineView
from PyQt6.QtWidgets import QApplication, QMainWindow

logger = logging.getLogger("jarvis.hud")

CREATE_NO_WINDOW = 0x08000000


def _hidden_subprocess_kwargs() -> dict[str, Any]:
    """Return Windows subprocess flags that guarantee zero flashing console windows."""
    if os.name != "nt":
        return {}
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = 0  # SW_HIDE
    return {
        "creationflags": CREATE_NO_WINDOW,
        "startupinfo": si,
    }


try:
    import pythoncom  # type: ignore
    import wmi  # type: ignore
except Exception:  # pragma: no cover
    pythoncom = None
    wmi = None

try:
    import websockets  # type: ignore
except Exception:  # pragma: no cover
    websockets = None


def _get_active_window_title() -> str:
    """Return the active foreground window title on Windows without raising."""
    try:
        user32 = ctypes.windll.user32
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return "DESKTOP"
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return "DESKTOP"
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        title = buf.value.strip()
        return title[:48] if title else "DESKTOP"
    except Exception:
        return "DESKTOP"


def _query_nvidia_smi() -> Optional[dict[str, Any]]:
    """Query NVIDIA GPU telemetry silently via nvidia-smi without flashing a console window."""
    try:
        exe = shutil.which("nvidia-smi")
        if not exe:
            fallback = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "NVIDIA Corporation" / "NVSMI" / "nvidia-smi.exe"
            if fallback.exists():
                exe = str(fallback)
        if not exe:
            return None
        proc = subprocess.run(
            [
                exe,
                "--query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu,fan.speed",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=2.0,
            **_hidden_subprocess_kwargs(),
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return None
        line = proc.stdout.strip().splitlines()[0]
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 5:
            return None
        name = parts[0]
        load = float(parts[1]) if parts[1] not in ("", "[N/A]", "N/A") else 0.0
        mem_used_mb = float(parts[2]) if parts[2] not in ("", "[N/A]", "N/A") else 0.0
        mem_total_mb = float(parts[3]) if parts[3] not in ("", "[N/A]", "N/A") else 0.0
        temp_c = float(parts[4]) if parts[4] not in ("", "[N/A]", "N/A") else None
        fan_pct = None
        if len(parts) > 5 and parts[5] not in ("", "[N/A]", "N/A"):
            try:
                fan_pct = float(parts[5])
            except ValueError:
                fan_pct = None
        return {
            "available": True,
            "name": name.replace("NVIDIA GeForce ", "").strip()[:20],
            "load_pct": load,
            "vram_used_gb": mem_used_mb / 1024.0,
            "vram_total_gb": mem_total_mb / 1024.0,
            "temp_c": temp_c,
            "fan_pct": fan_pct,
            "driver": "CUDA // ACTIVE",
        }
    except Exception:
        return None


def _query_wifi_signal_bars() -> Optional[int]:
    """Query Wi-Fi signal strength on Windows (returns 0..8 bars or None)."""
    try:
        proc = subprocess.run(
            ["netsh", "wlan", "show", "interfaces"],
            capture_output=True,
            text=True,
            timeout=1.5,
            **_hidden_subprocess_kwargs(),
        )
        if proc.returncode != 0:
            return None
        match = re.search(r"Signal\s*:\s*(\d+)%", proc.stdout)
        if match:
            pct = int(match.group(1))
            return max(1, min(8, round((pct / 100.0) * 8)))
    except Exception:
        pass
    return None


class TelemetryCollector(QThread):
    """Background hardware telemetry sampler using psutil, hidden nvidia-smi, and WMI."""

    telemetry_ready = pyqtSignal(dict)

    def __init__(self, parent: Optional[QObject] = None, paused: bool = False) -> None:
        super().__init__(parent)
        self._running = True
        self._paused = paused
        self._prev_disk = psutil.disk_io_counters()
        self._prev_net = psutil.net_io_counters()
        self._prev_time = time.monotonic()
        self._wifi_bars_cache: Optional[int] = None
        self._wifi_check_counter = 0
        self._gpu_cache: Optional[dict[str, Any]] = None
        self._gpu_check_counter = 0
        self._thermals_cache = (None, None)
        self._thermals_checked_at = 0.0

    def set_paused(self, paused: bool) -> None:
        self._paused = bool(paused)

    def stop(self) -> None:
        self._running = False
        self.wait(1500)

    def _init_wmi(self) -> tuple[Any, Any]:
        """Initialize WMI clients safely inside this worker thread."""
        wmi_cim = None
        wmi_acpi = None
        if wmi is None or pythoncom is None:
            return None, None
        try:
            pythoncom.CoInitialize()
        except Exception:
            pass
        try:
            wmi_cim = wmi.WMI(namespace="root\\cimv2")
        except Exception:
            wmi_cim = None
        try:
            wmi_acpi = wmi.WMI(namespace="root\\wmi")
        except Exception:
            wmi_acpi = None
        return wmi_cim, wmi_acpi

    def _sample_wmi_thermals(self, wmi_cim: Any, wmi_acpi: Any) -> tuple[Optional[float], Optional[int]]:
        """Read CPU temperature and fan RPM via WMI with graceful fallback if restricted."""
        cpu_temp_c: Optional[float] = None
        fan_rpm: Optional[int] = None

        # 1. Try LibreHardwareMonitor / OpenHardwareMonitor if user runs it
        if wmi is not None:
            for ns in ("root\\LibreHardwareMonitor", "root\\OpenHardwareMonitor"):
                try:
                    hw = wmi.WMI(namespace=ns)
                    for sensor in hw.Sensor():
                        s_type = getattr(sensor, "SensorType", "")
                        s_name = (getattr(sensor, "Name", "") or "").lower()
                        val = getattr(sensor, "Value", None)
                        if val is None:
                            continue
                        if s_type == "Temperature" and "cpu" in s_name and cpu_temp_c is None:
                            cpu_temp_c = float(val)
                        elif s_type == "Fan" and fan_rpm is None:
                            fan_rpm = int(float(val))
                    if cpu_temp_c is not None:
                        break
                except Exception:
                    continue

        # 2. Try standard Windows ACPI thermal zone (may require Admin or OEM support)
        if cpu_temp_c is None and wmi_acpi is not None:
            try:
                zones = wmi_acpi.MSAcpi_ThermalZoneTemperature()
                if zones:
                    kelvin_tenths = float(zones[0].CurrentTemperature)
                    celsius = (kelvin_tenths / 10.0) - 273.15
                    if 5.0 <= celsius <= 125.0:
                        cpu_temp_c = celsius
            except Exception:
                pass

        # 3. Try Win32_Fan for RPM
        if fan_rpm is None and wmi_cim is not None:
            try:
                fans = wmi_cim.Win32_Fan()
                for fan in fans:
                    speed = getattr(fan, "DesiredSpeed", None)
                    if speed is not None and int(speed) > 0:
                        fan_rpm = int(speed)
                        break
            except Exception:
                pass

        return cpu_temp_c, fan_rpm

    def _sample_gpu(self) -> dict[str, Any]:
        """Collect GPU load, VRAM, and temperature via hidden nvidia-smi with iGPU fallback."""
        smi = _query_nvidia_smi()
        if smi:
            return smi

        return {
            "available": False,
            "name": "INTEGRATED GPU",
            "load_pct": 0.0,
            "vram_used_gb": 0.0,
            "vram_total_gb": 0.0,
            "vram_text": "SHARED SYSTEM RAM",
            "temp_c": None,
            "fan_pct": None,
            "driver": "INTEGRATED",
        }

    def _sample_storage(self, dt: float) -> dict[str, Any]:
        """Aggregate fixed drive capacity and per-second Read/Write MB/s."""
        total_b = 0
        used_b = 0
        labels = []
        for part in psutil.disk_partitions(all=False):
            if "cdrom" in part.opts.lower() or not part.fstype:
                continue
            try:
                usage = psutil.disk_usage(part.mountpoint)
                total_b += usage.total
                used_b += usage.used
                drive = part.mountpoint.rstrip("\\")
                if drive:
                    labels.append(drive)
            except Exception:
                continue

        pct = (used_b / total_b * 100.0) if total_b > 0 else 0.0
        curr_disk = psutil.disk_io_counters()
        read_mbs = 0.0
        write_mbs = 0.0
        if curr_disk and self._prev_disk and dt > 0:
            read_mbs = max(0.0, (curr_disk.read_bytes - self._prev_disk.read_bytes) / dt / (1024 * 1024))
            write_mbs = max(0.0, (curr_disk.write_bytes - self._prev_disk.write_bytes) / dt / (1024 * 1024))
        self._prev_disk = curr_disk

        return {
            "label": " + ".join(labels[:3]) if labels else "LOCAL DISK",
            "percent": pct,
            "used_gb": used_b / (1024**3),
            "total_gb": total_b / (1024**3),
            "read_mbs": read_mbs,
            "write_mbs": write_mbs,
        }

    def _sample_network(self, dt: float) -> dict[str, Any]:
        """Compute live download/upload MB/s and interface connectivity status."""
        curr_net = psutil.net_io_counters()
        down_mbs = 0.0
        up_mbs = 0.0
        if curr_net and self._prev_net and dt > 0:
            down_mbs = max(0.0, (curr_net.bytes_recv - self._prev_net.bytes_recv) / dt / (1024 * 1024))
            up_mbs = max(0.0, (curr_net.bytes_sent - self._prev_net.bytes_sent) / dt / (1024 * 1024))
        self._prev_net = curr_net

        active_iface = "OFFLINE"
        active_ip = "NO CARRIER"
        connected = False
        stats = psutil.net_if_stats()
        addrs = psutil.net_if_addrs()
        for iface, st in stats.items():
            low = iface.lower()
            if not st.isup or "loopback" in low or "vethernet" in low:
                continue
            for addr in addrs.get(iface, []):
                if addr.family == socket.AF_INET and not addr.address.startswith("169.254."):
                    connected = True
                    active_iface = iface[:18]
                    active_ip = addr.address
                    break
            if connected:
                break

        self._wifi_check_counter += 1
        if self._wifi_check_counter % 5 == 1:
            self._wifi_bars_cache = _query_wifi_signal_bars()

        if not connected:
            bars = 0
        elif self._wifi_bars_cache is not None:
            bars = self._wifi_bars_cache
        else:
            bars = 7 if (down_mbs + up_mbs) > 0.05 else 6

        return {
            "connected": connected,
            "down_mbs": down_mbs,
            "up_mbs": up_mbs,
            "interface": active_iface,
            "ip": active_ip,
            "signal_bars": bars,
        }

    def run(self) -> None:
        wmi_cim, wmi_acpi = self._init_wmi()
        # Prime cpu_percent once
        psutil.cpu_percent(interval=None)
        boot_ts = psutil.boot_time()

        try:
            while self._running:
                if self._paused:
                    self.msleep(500)
                    continue
                t_start = time.monotonic()
                dt = max(0.2, t_start - self._prev_time)
                self._prev_time = t_start

                cpu_pct = float(psutil.cpu_percent(interval=None))
                freq = psutil.cpu_freq()
                cpu_ghz = (freq.current / 1000.0) if freq and freq.current else 0.0
                cores = psutil.cpu_count(logical=True) or 0

                mem = psutil.virtual_memory()
                self._gpu_check_counter += 1
                if self._gpu_cache is None or self._gpu_check_counter % 2 == 1:
                    self._gpu_cache = self._sample_gpu()
                gpu_data = self._gpu_cache
                storage_data = self._sample_storage(dt)
                net_data = self._sample_network(dt)
                if t_start - self._thermals_checked_at >= 10:
                    self._thermals_cache = self._sample_wmi_thermals(wmi_cim, wmi_acpi)
                    self._thermals_checked_at = t_start
                cpu_temp_c, fan_rpm = self._thermals_cache

                # Battery
                batt = psutil.sensors_battery()
                if batt is not None:
                    status = "CHARGING" if batt.power_plugged else "BATTERY"
                    batt_label = f"{int(round(batt.percent))}% // {status}"
                    batt_pct = float(batt.percent)
                    plugged = bool(batt.power_plugged)
                else:
                    batt_label = "AC POWER // DESKTOP"
                    batt_pct = 100.0
                    plugged = True

                # Uptime HH:MM:SS
                up_sec = max(0, int(time.time() - boot_ts))
                hrs, rem = divmod(up_sec, 3600)
                mins, secs = divmod(rem, 60)
                uptime_str = f"{hrs:02d}:{mins:02d}:{secs:02d}"

                payload = {
                    "timestamp": time.time(),
                    "cpu": {
                        "percent": cpu_pct,
                        "ghz": cpu_ghz,
                        "cores": cores,
                    },
                    "gpu": gpu_data,
                    "memory": {
                        "percent": float(mem.percent),
                        "used_gb": mem.used / (1024**3),
                        "total_gb": mem.total / (1024**3),
                        "avail_gb": mem.available / (1024**3),
                    },
                    "storage": storage_data,
                    "network": net_data,
                    "thermals": {
                        "cpu_c": cpu_temp_c,
                        "gpu_c": gpu_data.get("temp_c"),
                        "fan_rpm": fan_rpm,
                    },
                    "battery": {
                        "percent": batt_pct,
                        "plugged": plugged,
                        "label": batt_label,
                    },
                    "uptime": uptime_str,
                    "processes": len(psutil.pids()),
                    "active_window": _get_active_window_title(),
                }
                self.telemetry_ready.emit(payload)

                elapsed = time.monotonic() - t_start
                sleep_ms = max(100, int((1.0 - elapsed) * 1000))
                self.msleep(sleep_ms)
        finally:
            if pythoncom is not None:
                try:
                    pythoncom.CoUninitialize()
                except Exception:
                    pass


class WebSocketTelemetryServer:
    """Optional lightweight WebSocket broadcaster mirroring live telemetry on localhost."""

    def __init__(self, port: int = 8765) -> None:
        self.port = port
        self._clients: set[Any] = set()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._stop_future: Optional[asyncio.Future[Any]] = None
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if websockets is None:
            return
        self._thread = threading.Thread(target=self._run_loop, daemon=True, name="HudWebSocket")
        self._thread.start()

    def _run_loop(self) -> None:
        try:
            self._loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self._loop)

            async def _handler(ws: Any) -> None:
                self._clients.add(ws)
                try:
                    await ws.wait_closed()
                finally:
                    self._clients.discard(ws)

            async def _serve() -> None:
                self._stop_future = self._loop.create_future()
                async with websockets.serve(_handler, "127.0.0.1", self.port):
                    await self._stop_future

            self._loop.run_until_complete(_serve())
        except Exception as exc:
            logger.debug("HUD WebSocket server skipped (%s)", exc)
        finally:
            if self._loop and not self._loop.is_closed():
                self._loop.close()

    def broadcast(self, event_type: str, data: Any) -> None:
        if not self._loop or not self._clients or self._loop.is_closed():
            return
        msg = json.dumps({"type": event_type, "data": data})

        async def _send_all() -> None:
            dead = []
            for ws in list(self._clients):
                try:
                    await ws.send(msg)
                except Exception:
                    dead.append(ws)
            for ws in dead:
                self._clients.discard(ws)

        try:
            asyncio.run_coroutine_threadsafe(_send_all(), self._loop)
        except Exception:
            pass

    def stop(self) -> None:
        if self._loop and not self._loop.is_closed() and self._stop_future and not self._stop_future.done():
            try:
                self._loop.call_soon_threadsafe(self._stop_future.set_result, None)
            except Exception:
                pass
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1.5)


class HudBridge(QObject):
    """QWebChannel bridge between Python backend and the holographic Web UI."""

    telemetryUpdated = pyqtSignal(str)
    stateUpdated = pyqtSignal(str)
    spectrumUpdated = pyqtSignal(str)
    suggestionsUpdated = pyqtSignal(str)
    safetyPromptUpdated = pyqtSignal(str)
    modeChanged = pyqtSignal(str)

    # Signals emitted to the main window / orchestrator
    dragRequested = pyqtSignal()
    modeToggleRequested = pyqtSignal(str)
    minimizeRequested = pyqtSignal()
    closeRequested = pyqtSignal()
    micToggleRequested = pyqtSignal()
    wakeModeToggleRequested = pyqtSignal()
    listenRequested = pyqtSignal()
    stopAudioRequested = pyqtSignal()
    commandSubmitted = pyqtSignal(str)
    safetyResolved = pyqtSignal(bool)
    uiReadySignal = pyqtSignal()

    @pyqtSlot()
    def uiReady(self) -> None:
        self.uiReadySignal.emit()

    @pyqtSlot()
    def startDrag(self) -> None:
        self.dragRequested.emit()

    @pyqtSlot(str)
    def toggleMode(self, target_mode: str) -> None:
        self.modeToggleRequested.emit(target_mode)

    @pyqtSlot()
    def minimizeWindow(self) -> None:
        self.minimizeRequested.emit()

    @pyqtSlot()
    def closeWindow(self) -> None:
        self.closeRequested.emit()

    @pyqtSlot()
    def toggleMic(self) -> None:
        self.micToggleRequested.emit()

    @pyqtSlot()
    def toggleWakeMode(self) -> None:
        self.wakeModeToggleRequested.emit()

    @pyqtSlot()
    def triggerListen(self) -> None:
        self.listenRequested.emit()

    @pyqtSlot()
    def stopSpeaking(self) -> None:
        self.stopAudioRequested.emit()

    @pyqtSlot(str)
    def submitCommand(self, text: str) -> None:
        clean = (text or "").strip()
        if clean:
            self.commandSubmitted.emit(clean)

    @pyqtSlot(str)
    def triggerSuggestion(self, prompt: str) -> None:
        clean = (prompt or "").strip()
        if clean:
            self.commandSubmitted.emit(clean)

    @pyqtSlot(bool)
    def resolveSafety(self, approved: bool) -> None:
        self.safetyResolved.emit(bool(approved))


class JarvisHudWindow(QMainWindow):
    """Borderless, draggable PyQt6 holographic HUD dashboard with Deck & Floating Orb modes."""

    # Thread-safe internal dispatch signals so external threads never touch Qt UI directly
    _sig_state = pyqtSignal(dict)
    _sig_spectrum = pyqtSignal(list, float)
    _sig_suggestions = pyqtSignal(list)
    _sig_safety = pyqtSignal(bool, str)
    _sig_wake = pyqtSignal()
    _sig_sleep = pyqtSignal()

    def __init__(
        self,
        on_command: Optional[Callable[[str], None]] = None,
        on_stop_audio: Optional[Callable[[], None]] = None,
        on_toggle_mic: Optional[Callable[[], None]] = None,
        on_toggle_wake_mode: Optional[Callable[[], None]] = None,
        on_listen_now: Optional[Callable[[], None]] = None,
        on_safety_decision: Optional[Callable[[bool], None]] = None,
        on_close_to_tray: Optional[Callable[[], None]] = None,
        start_minimized: bool = False,
        ws_port: int = 8765,
    ) -> None:
        super().__init__()
        self._on_command = on_command
        self._on_stop_audio = on_stop_audio
        self._on_toggle_mic = on_toggle_mic
        self._on_toggle_wake_mode = on_toggle_wake_mode
        self._on_listen_now = on_listen_now
        self._on_safety_decision = on_safety_decision
        self._on_close_to_tray = on_close_to_tray
        self._force_quit = False
        self._start_minimized = start_minimized
        self._ui_loaded = False
        self._mode = "deck"
        self._closed = False
        self._latest_telemetry: dict[str, Any] = {}
        self._pending_state: dict[str, Any] = {
            "state": "STANDBY",
            "header_status": "VOICE ONLY",
            "transcript": "Standby voice active — speak any command directly.",
            "ticker": "CLOUD VOICE LINK CHECKING // TELEMETRY ACTIVE",
            "mic_active": True,
            "voice_ready": True,
            "voice_label": "VOICE READY",
            "wake_required": False,
        }
        self._pending_suggestions: list[dict[str, Any]] = [
            {"label": "System Diagnostic Brief", "prompt": "Give me a quick system telemetry and health diagnostic"},
            {"label": "Analyze Screen Context", "prompt": "Take a screenshot and tell me what is on my screen"},
            {"label": "Check Unread Emails", "prompt": "Check my unread emails and summarize priority messages"},
        ]

        self.setWindowTitle("J.A.R.V.I.S. // Holographic HUD")
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.Window
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)

        self.web_view = QWebEngineView(self)
        self.web_view.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.web_view.page().setBackgroundColor(QColor(0, 0, 0, 0))
        settings = self.web_view.settings()
        settings.setAttribute(QWebEngineSettings.WebAttribute.JavascriptEnabled, True)
        self.setCentralWidget(self.web_view)

        self.bridge = HudBridge(self)
        self.channel = QWebChannel(self.web_view.page())
        self.channel.registerObject("hudBridge", self.bridge)
        self.web_view.page().setWebChannel(self.channel)
        self._inject_qwebchannel_script()

        self._connect_signals()

        self._ui_path = Path(__file__).resolve().parent / "ui" / "index.html"
        if not self._start_minimized:
            self._ensure_ui_loaded()

        self._apply_deck_geometry()

        self.telemetry = TelemetryCollector(self, paused=self._start_minimized)
        self.telemetry.telemetry_ready.connect(self._handle_telemetry)
        self.telemetry.start()

        self.ws_server = WebSocketTelemetryServer(port=ws_port)
        self.ws_server.start()
        app = QApplication.instance()
        if app is not None:
            app.aboutToQuit.connect(self._cleanup)

    def _cleanup(self) -> None:
        self._closed = True
        self.telemetry.stop()
        self.ws_server.stop()

    def _inject_qwebchannel_script(self) -> None:
        """Inject Qt's built-in qwebchannel.js directly so file:// pages never hit qrc:// blocks."""
        qfile = QFile(":/qtwebchannel/qwebchannel.js")
        if not qfile.open(QIODevice.OpenModeFlag.ReadOnly):
            return
        try:
            source = bytes(qfile.readAll()).decode("utf-8")
            script = QWebEngineScript()
            script.setName("qtwebchannel")
            script.setSourceCode(source)
            script.setInjectionPoint(QWebEngineScript.InjectionPoint.DocumentCreation)
            script.setWorldId(QWebEngineScript.ScriptWorldId.MainWorld)
            script.setRunsOnSubFrames(False)
            self.web_view.page().scripts().insert(script)
        finally:
            qfile.close()

    def _connect_signals(self) -> None:
        self.bridge.uiReadySignal.connect(self._on_ui_ready)
        self.bridge.dragRequested.connect(self._start_system_drag)
        self.bridge.modeToggleRequested.connect(self.set_mode)
        self.bridge.minimizeRequested.connect(self.showMinimized)
        self.bridge.closeRequested.connect(self.close)
        self.bridge.commandSubmitted.connect(self._handle_command)
        self.bridge.stopAudioRequested.connect(self._handle_stop_audio)
        self.bridge.micToggleRequested.connect(self._handle_toggle_mic)
        self.bridge.wakeModeToggleRequested.connect(self._handle_toggle_wake_mode)
        self.bridge.listenRequested.connect(self._handle_listen_now)
        self.bridge.safetyResolved.connect(self._handle_safety_resolved)

        self._sig_state.connect(self._apply_state_ui)
        self._sig_spectrum.connect(self._apply_spectrum_ui)
        self._sig_suggestions.connect(self._apply_suggestions_ui)
        self._sig_safety.connect(self._apply_safety_ui)
        self._sig_wake.connect(self._do_wake_and_focus)
        self._sig_sleep.connect(self._do_sleep_to_tray)

    def _ensure_ui_loaded(self) -> None:
        if not self._ui_loaded:
            self._ui_loaded = True
            self.web_view.setUrl(QUrl.fromLocalFile(str(self._ui_path)))

    def wake_and_focus(self) -> None:
        """Thread-safe wake, unhide, and focus HUD window from System Tray."""
        if not self._closed:
            try:
                self._sig_wake.emit()
            except RuntimeError:
                pass

    def sleep_to_tray(self) -> None:
        """Thread-safe hide HUD to System Tray and pause WebEngine/telemetry for minimal RAM."""
        if not self._closed:
            try:
                self._sig_sleep.emit()
            except RuntimeError:
                pass

    def _do_wake_and_focus(self) -> None:
        self._ensure_ui_loaded()
        self.telemetry.set_paused(False)
        page = self.web_view.page()
        if hasattr(QWebEnginePage, "LifecycleState") and hasattr(page, "setLifecycleState"):
            try:
                page.setLifecycleState(QWebEnginePage.LifecycleState.Active)
            except Exception:
                pass
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def _do_sleep_to_tray(self) -> None:
        self.telemetry.set_paused(True)
        self.hide()
        page = self.web_view.page()
        if hasattr(QWebEnginePage, "LifecycleState") and hasattr(page, "setLifecycleState"):
            try:
                page.setLifecycleState(QWebEnginePage.LifecycleState.Frozen)
            except Exception:
                pass

    def _apply_deck_geometry(self) -> None:
        screen = QApplication.primaryScreen()
        avail = screen.availableGeometry() if screen else None
        if avail:
            w = min(1260, max(960, avail.width() - 60))
            h = min(750, max(620, avail.height() - 60))
            x = avail.x() + (avail.width() - w) // 2
            y = avail.y() + (avail.height() - h) // 2
            self.setGeometry(x, y, w, h)
        else:
            self.resize(1240, 740)

    def _on_ui_ready(self) -> None:
        self.bridge.modeChanged.emit(self._mode)
        self.bridge.stateUpdated.emit(json.dumps(self._pending_state))
        self.bridge.suggestionsUpdated.emit(json.dumps(self._pending_suggestions))
        if self._latest_telemetry:
            self.bridge.telemetryUpdated.emit(json.dumps(self._latest_telemetry))

    def _start_system_drag(self) -> None:
        handle = self.windowHandle()
        if handle is not None and handle.startSystemMove():
            return
        # Fallback drag position anchor
        pos = QCursor.pos()
        self.move(pos.x() - self.width() // 2, pos.y() - 24)

    @pyqtSlot(str)
    def set_mode(self, mode: str) -> None:
        target = "orb" if mode == "orb" else "deck"
        if target == self._mode:
            return
        self._mode = target
        screen = QApplication.primaryScreen()
        avail = screen.availableGeometry() if screen else None

        if target == "orb":
            self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
            orb_w, orb_h = 230, 265
            if avail:
                x = avail.x() + avail.width() - orb_w - 28
                y = avail.y() + avail.height() - orb_h - 28
                self.setGeometry(x, y, orb_w, orb_h)
            else:
                self.resize(orb_w, orb_h)
            self.show()
        else:
            self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, False)
            self._apply_deck_geometry()
            self.show()

        self.bridge.modeChanged.emit(target)

    def _handle_telemetry(self, payload: dict[str, Any]) -> None:
        self._latest_telemetry = payload
        self.bridge.telemetryUpdated.emit(json.dumps(payload))
        self.ws_server.broadcast("telemetry", payload)

    def get_latest_telemetry(self) -> dict[str, Any]:
        return dict(self._latest_telemetry)

    # --- Thread-safe external update methods ---
    def update_state(
        self,
        state: Optional[str] = None,
        header_status: Optional[str] = None,
        transcript: Optional[str] = None,
        ticker: Optional[str] = None,
        mic_active: Optional[bool] = None,
        voice_ready: Optional[bool] = None,
        voice_label: Optional[str] = None,
        wake_required: Optional[bool] = None,
        task_progress: Optional[dict] = None,
    ) -> None:
        if self._closed:
            return
        patch: dict[str, Any] = {}
        if state is not None:
            patch["state"] = state
        if header_status is not None:
            patch["header_status"] = header_status
        if transcript is not None:
            patch["transcript"] = transcript
        if ticker is not None:
            patch["ticker"] = ticker
        if mic_active is not None:
            patch["mic_active"] = mic_active
        if voice_ready is not None:
            patch["voice_ready"] = voice_ready
        if voice_label is not None:
            patch["voice_label"] = voice_label
        if wake_required is not None:
            patch["wake_required"] = wake_required
        if task_progress is not None:
            patch["task_progress"] = task_progress
        try:
            self._sig_state.emit(patch)
        except RuntimeError:
            pass

    def update_audio_spectrum(self, bands: list[float], rms: float) -> None:
        if self._closed:
            return
        try:
            self._sig_spectrum.emit(bands, float(rms))
        except RuntimeError:
            pass

    def update_suggestions(self, chips: list[dict[str, Any]]) -> None:
        if self._closed:
            return
        try:
            self._sig_suggestions.emit(chips)
        except RuntimeError:
            pass

    def show_safety_prompt(self, active: bool, message: str = "") -> None:
        if self._closed:
            return
        try:
            self._sig_safety.emit(active, message)
        except RuntimeError:
            pass

    def _apply_state_ui(self, patch: dict[str, Any]) -> None:
        self._pending_state.update(patch)
        self.bridge.stateUpdated.emit(json.dumps(patch))
        self.ws_server.broadcast("state", patch)

    def _apply_spectrum_ui(self, bands: list[float], rms: float) -> None:
        self.bridge.spectrumUpdated.emit(json.dumps({"bands": bands, "rms": rms}))

    def _apply_suggestions_ui(self, chips: list[dict[str, Any]]) -> None:
        self._pending_suggestions = chips
        self.bridge.suggestionsUpdated.emit(json.dumps(chips))
        self.ws_server.broadcast("suggestions", chips)

    def _apply_safety_ui(self, active: bool, message: str) -> None:
        if active:
            self._apply_state_ui({
                "state": "CONFIRM",
                "header_status": "YES / NO",
                "transcript": message,
            })
        else:
            self._apply_state_ui({
                "state": "STANDBY",
                "header_status": "VOICE ONLY",
            })
        self.bridge.safetyPromptUpdated.emit(json.dumps({"active": active, "message": message}))

    def _handle_command(self, text: str) -> None:
        if self._on_command:
            threading.Thread(target=self._on_command, args=(text,), daemon=True).start()

    def _handle_stop_audio(self) -> None:
        if self._on_stop_audio:
            self._on_stop_audio()

    def _handle_toggle_mic(self) -> None:
        if self._on_toggle_mic:
            self._on_toggle_mic()

    def _handle_toggle_wake_mode(self) -> None:
        if self._on_toggle_wake_mode:
            self._on_toggle_wake_mode()

    def _handle_listen_now(self) -> None:
        if self._on_listen_now:
            threading.Thread(target=self._on_listen_now, daemon=True).start()

    def _handle_safety_resolved(self, approved: bool) -> None:
        if self._on_safety_decision:
            self._on_safety_decision(approved)

    def closeEvent(self, event: Any) -> None:
        if not self._force_quit and self._on_close_to_tray is not None:
            event.ignore()
            self._on_close_to_tray()
            return
        self._cleanup()
        super().closeEvent(event)


def run_standalone_hud_test(on_ready: Optional[Callable[[JarvisHudWindow], None]] = None) -> int:
    """Launch the HUD dashboard directly for interactive visual & telemetry inspection."""
    app = QApplication.instance() or QApplication(sys.argv)
    win = JarvisHudWindow()
    win.show()
    if on_ready:
        threading.Thread(target=on_ready, args=(win,), daemon=True).start()
    return app.exec()


if __name__ == "__main__":
    sys.exit(run_standalone_hud_test())
