"""Proactive Co-Pilot Advisor monitoring telemetry, active window, Downloads & emails."""

from __future__ import annotations

import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional

from tools.email_comms import read_unread_emails

logger = logging.getLogger("jarvis.advisor")


class ProactiveAdvisor:
    """Background watcher that updates clickable HUD 'Next Best Actions' chips."""

    def __init__(
        self,
        get_telemetry_fn: Callable[[], dict[str, Any]],
        suggestions_cb: Callable[[list[dict[str, Any]]], None],
        state_cb: Optional[Callable[..., None]] = None,
    ) -> None:
        self._get_telemetry = get_telemetry_fn
        self._suggestions_cb = suggestions_cb
        self._state_cb = state_cb

        self.poll_seconds = max(5, int(os.getenv("ADVISOR_POLL_SECONDS", "15") or "15"))
        self.high_cpu = float(os.getenv("ADVISOR_HIGH_CPU_PCT", "85") or "85")
        self.high_ram = float(os.getenv("ADVISOR_HIGH_RAM_PCT", "85") or "85")
        self.low_battery = float(os.getenv("ADVISOR_LOW_BATTERY_PCT", "20") or "20")
        self.clutter_count = int(os.getenv("ADVISOR_CLUTTER_FILES_COUNT", "40") or "40")

        self._running = False
        self._thread: Optional[threading.Thread] = None
        self._last_email_check = 0.0
        self._cached_unread = 0
        self._last_chips_key = ""

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(target=self._loop, daemon=True, name="ProactiveAdvisor")
        self._thread.start()

    def stop(self) -> None:
        self._running = False
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)

    def _count_downloads_clutter(self) -> int:
        dl = Path.home() / "Downloads"
        if not dl.is_dir():
            return 0
        try:
            return sum(1 for item in dl.iterdir() if item.is_file() and not item.name.startswith("."))
        except Exception:
            return 0

    def _check_emails_throttled(self) -> int:
        now = time.monotonic()
        if now - self._last_email_check < 180.0:
            return self._cached_unread
        self._last_email_check = now
        if not os.getenv("EMAIL_ADDRESS", "").strip() or not os.getenv("EMAIL_PASSWORD", "").strip():
            self._cached_unread = 0
            return 0
        res = read_unread_emails(limit=5)
        if res.get("ok"):
            self._cached_unread = int(res.get("unread_count", 0))
        return self._cached_unread

    def evaluate_once(self) -> list[dict[str, Any]]:
        """Evaluate telemetry, workspace context, Downloads, and unread emails into 3 HUD chips."""
        telem = self._get_telemetry() or {}
        chips: list[dict[str, Any]] = []
        alerts: list[str] = []

        cpu_pct = float(telem.get("cpu", {}).get("percent", 0.0))
        ram_pct = float(telem.get("memory", {}).get("percent", 0.0))
        batt = telem.get("battery", {})
        batt_pct = float(batt.get("percent", 100.0))
        plugged = bool(batt.get("plugged", True))
        active_win = str(telem.get("active_window", "DESKTOP"))
        gpu_temp = telem.get("thermals", {}).get("gpu_c")

        if not plugged and batt_pct <= self.low_battery:
            chips.append({
                "label": f"Battery {batt_pct:.0f}%: Enable Saver",
                "prompt": "Battery is low. Lower screen brightness to 35% and check high-power processes.",
                "priority": True,
            })
            alerts.append(f"LOW BATTERY ({batt_pct:.0f}%)")

        if ram_pct >= self.high_ram:
            chips.append({
                "label": f"Optimize High RAM ({ram_pct:.0f}%)",
                "prompt": "Memory usage is high. List the top RAM-consuming processes and recommend what to close.",
                "priority": True,
            })
            alerts.append(f"HIGH RAM ({ram_pct:.0f}%)")

        if cpu_pct >= self.high_cpu:
            chips.append({
                "label": f"Inspect CPU Spike ({cpu_pct:.0f}%)",
                "prompt": "CPU usage is spiking. Check which processes are using the most CPU right now.",
                "priority": True,
            })
            alerts.append(f"CPU SPIKE ({cpu_pct:.0f}%)")

        if gpu_temp is not None and float(gpu_temp) >= 85.0:
            chips.append({
                "label": f"GPU Thermal Check ({gpu_temp:.0f}°C)",
                "prompt": "GPU temperature is elevated. Check active GPU processes.",
                "priority": True,
            })

        unread = self._check_emails_throttled()
        if unread > 0:
            chips.append({
                "label": f"Summarize {unread} Unread Emails",
                "prompt": f"Read and summarize my {min(unread, 5)} most recent unread emails.",
                "priority": True,
            })
            alerts.append(f"{unread} UNREAD EMAILS")

        dl_count = self._count_downloads_clutter()
        if dl_count >= self.clutter_count:
            chips.append({
                "label": f"Tidy {dl_count} Downloads",
                "prompt": "Organize my Downloads folder cleanly by file type.",
                "priority": False,
            })

        # Context-aware chips based on active window
        win_low = active_win.lower()
        if "code" in win_low or "pycharm" in win_low or "terminal" in win_low or "powershell" in win_low:
            chips.append({
                "label": "Analyze Active Code Screen",
                "prompt": "Take a screenshot of my current editor or terminal and suggest improvements or fixes.",
                "priority": False,
            })
        elif "chrome" in win_low or "edge" in win_low or "firefox" in win_low:
            chips.append({
                "label": "Summarize Visible Page",
                "prompt": "Analyze what is currently open in my browser on screen and summarize key points.",
                "priority": False,
            })

        # Fill up to 3 chips cleanly with evergreen high-utility actions
        defaults = [
            {
                "label": "System Health Brief",
                "prompt": "Give me a concise diagnostic briefing of CPU, GPU, RAM, storage, and thermals.",
                "priority": False,
            },
            {
                "label": "Analyze Screen Context",
                "prompt": "Look at my screen and suggest the smartest next step.",
                "priority": False,
            },
            {
                "label": "Organize Downloads",
                "prompt": "Check my Downloads folder and offer to organize it cleanly.",
                "priority": False,
            },
        ]
        seen = {c["label"] for c in chips}
        for d in defaults:
            if len(chips) >= 3:
                break
            if d["label"] not in seen:
                chips.append(d)
                seen.add(d["label"])

        top_three = chips[:3]
        chips_key = "|".join(c["label"] for c in top_three)
        if chips_key != self._last_chips_key:
            self._last_chips_key = chips_key
            self._suggestions_cb(top_three)
            if alerts and self._state_cb:
                self._state_cb(
                    header_status="ADVISING",
                    ticker=f"ADVISOR ALERT // {', '.join(alerts)}",
                )

        return top_three

    def _loop(self) -> None:
        # Let telemetry warm up for 2 seconds first
        time.sleep(2.0)
        while self._running:
            try:
                self.evaluate_once()
            except Exception as exc:
                logger.debug("ProactiveAdvisor cycle error: %s", exc)
            for _ in range(self.poll_seconds * 2):
                if not self._running:
                    break
                time.sleep(0.5)
