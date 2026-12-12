"""0ms Local Fast-Path Router for Common Direct Desktop Commands."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import re
import time
from typing import Any, Optional

import psutil

from tools.app_control import kill_process, launch_app, manage_window
from tools.browser_web import open_url, play_youtube_video, search_google
from tools.desktop_automation import take_screenshot
from tools.image_caption import describe_image, describe_screen
from tools.system_hardware import audio_control, brightness_control

_POLITE_PREFIX_RE = re.compile(
    r"^(?:(?:hey|ok(?:ay)?|hi|hello|jarvis|please)[\s,.:!?-]+|(?:can|could|would)\s+you\s+)",
    flags=re.IGNORECASE,
)

_SLEEP_RE = re.compile(
    r"^(?:go\s+to\s+sleep|sleep\s+jarvis|sleep\s+mode|hide\s+to\s+tray|minimize\s+to\s+tray)[.!?]*$",
    flags=re.IGNORECASE,
)
_WAKE_RE = re.compile(
    r"^(?:wake\s+up(?:\s+jarvis)?|jarvis\s+wake\s+up)[.!?]*$",
    flags=re.IGNORECASE,
)

_YOUTUBE_RE = re.compile(
    r"^(?:play|watch|stream|search(?:\s+for)?)\s+(?P<query>.+?)\s+(?:on|in)\s+youtube$"
    r"|^youtube\s+(?P<query2>.+)$",
    flags=re.IGNORECASE,
)
_GOOGLE_RE = re.compile(
    r"^(?:search\s+(?:google\s+for|for)|google)\s+(?P<query>.+)$",
    flags=re.IGNORECASE,
)

_VOL_MUTE_RE = re.compile(
    r"^(?:mute(?:\s+(?:the\s+)?(?:audio|sound|volume|speakers?))?|silence(?:\s+audio)?)$",
    flags=re.IGNORECASE,
)
_VOL_UNMUTE_RE = re.compile(
    r"^(?:unmute(?:\s+(?:the\s+)?(?:audio|sound|volume|speakers?))?)$",
    flags=re.IGNORECASE,
)
_VOL_SET_RE = re.compile(
    r"^(?:set|change|put|adjust)?\s*(?:the\s+)?volume\s*(?:to|at|=)?\s*(?P<level>\d{1,3})\s*(?:%|percent)?$",
    flags=re.IGNORECASE,
)
_VOL_STEP_RE = re.compile(
    r"^(?:(?P<dir>increase|raise|turn\s+up|volume\s+up|louder|decrease|lower|turn\s+down|volume\s+down|quieter))"
    r"(?:\s+(?:the\s+)?volume)?(?:\s+by\s+(?P<step>\d{1,3})\s*%?)?$",
    flags=re.IGNORECASE,
)

_BRI_SET_RE = re.compile(
    r"^(?:set|change|put|adjust)?\s*(?:the\s+)?(?:screen\s+)?brightness\s*(?:to|at|=)?\s*(?P<level>\d{1,3})\s*(?:%|percent)?$",
    flags=re.IGNORECASE,
)
_BRI_STEP_RE = re.compile(
    r"^(?:(?P<dir>increase|raise|turn\s+up|brightness\s+up|brighter|decrease|lower|dim|turn\s+down|brightness\s+down))"
    r"(?:\s+(?:the\s+)?(?:screen|display)?\s*brightness)?(?:\s+by\s+(?P<step>\d{1,3})\s*%?)?$",
    flags=re.IGNORECASE,
)

_SCREENSHOT_RE = re.compile(
    r"^(?:take\s+(?:a\s+)?screenshot|screenshot(?:\s+now)?|capture\s+(?:the\s+)?screen)$",
    flags=re.IGNORECASE,
)
_TIME_RE = re.compile(
    r"^(?:what\s+time\s+is\s+it|what(?:'s|\s+is)\s+(?:the\s+)?(?:current\s+)?time(?:\s+now)?|current\s+time|tell\s+me\s+(?:the\s+)?time|time\s+now)$",
    flags=re.IGNORECASE,
)
_DATE_RE = re.compile(
    r"^(?:what\s+(?:day|date)\s+is\s+(?:it|today)|what(?:'s|\s+is)\s+(?:the\s+)?(?:current\s+)?date(?:\s+today)?|today'?s?\s+date)$",
    flags=re.IGNORECASE,
)
_BATTERY_RE = re.compile(
    r"^(?:check\s+(?:the\s+)?battery|battery(?:\s+(?:level|status|percent(?:age)?))?|what(?:'s|\s+is)\s+(?:my\s+|the\s+)?battery(?:\s+level)?|power\s+status)$",
    flags=re.IGNORECASE,
)

_OPEN_APP_RE = re.compile(r"^(?:open|launch|start|run)\s+(?P<target>.+)$", flags=re.IGNORECASE)
_CLOSE_APP_RE = re.compile(
    r"^(?P<verb>close|quit|exit|kill|terminate|stop)\s+(?P<target>.+)$",
    flags=re.IGNORECASE,
)

_CLAUSE_SKIP_RE = re.compile(r"\b(?:and\s+then|after\s+that|because|while|explain|summarize|write|email|whatsapp|blender|3d|\.blend)\b", flags=re.IGNORECASE)
_APP_MULTI_WORD_NOUN_SKIP_RE = re.compile(r"^(?:my|a|an|the|this|that|some|any)\s+", flags=re.IGNORECASE)
_URL_LIKE_RE = re.compile(r"^(?:https?://|[a-z0-9.-]+\.(?:com|org|net|io|dev|ai|edu|gov|in)(?:/.*)?)$", flags=re.IGNORECASE)
_PROTECTED_TARGET_RE = re.compile(r"\b(?:service|computer|pc|windows|system|explorer|jarvis)\b", flags=re.IGNORECASE)


@dataclass
class FastMatch:
    """Result from the 0ms local fast-path router."""

    matched: bool
    handler_name: str = ""
    reply: str = ""
    ack_phrase: str = ""
    special_action: str = ""  # "", "sleep", "wake"
    tool_result: dict[str, Any] = field(default_factory=dict)
    fallback_to_llm: bool = False
    router_ms: float = 0.0
    tool_ms: float = 0.0


def _strip_polite_prefix(text: str) -> str:
    cleaned = (text or "").strip().rstrip(".!?").strip()
    while True:
        stripped = _POLITE_PREFIX_RE.sub("", cleaned).strip()
        if stripped == cleaned:
            break
        cleaned = stripped
    return cleaned


from task_profiles import select_task_profile


class FastRouter:
    """Deterministic sub-5ms command matcher that bypasses LLM inference for direct desktop actions."""

    def try_dispatch(
        self,
        user_text: str,
        telemetry: Optional[dict[str, Any]] = None,
    ) -> FastMatch:
        t_router0 = time.perf_counter()
        raw = (user_text or "").strip()
        if not raw:
            return FastMatch(matched=False)

        cmd = _strip_polite_prefix(raw)
        if not cmd:
            return FastMatch(matched=False)

        # 1. Sleep / Wake controls
        if _SLEEP_RE.fullmatch(cmd):
            return FastMatch(
                matched=True,
                handler_name="sleep_to_tray",
                reply="Standing by in the system tray, Sir.",
                ack_phrase="Standing by in the system tray, Sir.",
                special_action="sleep",
                router_ms=round((time.perf_counter() - t_router0) * 1000.0, 2),
            )
        if _WAKE_RE.fullmatch(cmd):
            return FastMatch(
                matched=True,
                handler_name="wake_hud",
                reply="Systems online, Sir.",
                ack_phrase="Systems online, Sir.",
                special_action="wake",
                router_ms=round((time.perf_counter() - t_router0) * 1000.0, 2),
            )

        # Avoid hijacking multi-step prompts meant for LLM planning
        if _CLAUSE_SKIP_RE.search(cmd) or select_task_profile(cmd).major:
            return FastMatch(matched=False, router_ms=round((time.perf_counter() - t_router0) * 1000.0, 2))

        # Exact, read-only telemetry requests use the already sampled HUD data.
        stat = re.fullmatch(
            r"(?:(?:check|show|tell me|what(?:'s| is))\s+)?(?:my\s+|the\s+)?"
            r"(?P<kind>cpu|ram|memory|gpu|system)(?:\s+(?:usage|status|health|load))?",
            cmd, flags=re.IGNORECASE,
        )
        if stat:
            kind = stat.group("kind").lower()
            data = telemetry or {}
            cpu = data.get("cpu") or {"percent": psutil.cpu_percent(interval=None)}
            memory = data.get("memory") or {"percent": psutil.virtual_memory().percent}
            gpu = data.get("gpu", {})
            parts = []
            if kind in ("cpu", "system"):
                parts.append(f"CPU usage is {cpu.get('percent', 0):.0f} percent")
            if kind in ("ram", "memory", "system"):
                parts.append(f"memory usage is {memory.get('percent', 0):.0f} percent")
            if kind == "gpu":
                parts.append(f"GPU usage is {gpu['load_pct']:.0f} percent" if gpu.get("available") else "GPU telemetry is unavailable")
            return FastMatch(matched=True, handler_name="local_telemetry", reply=", ".join(parts) + ", Sir.",
                             router_ms=round((time.perf_counter() - t_router0) * 1000, 2))

        # 2. Local clock / date / battery checks (<1ms)
        if _TIME_RE.fullmatch(cmd):
            now_str = datetime.now().strftime("%I:%M %p").lstrip("0")
            return FastMatch(
                matched=True,
                handler_name="local_time",
                reply=f"It is {now_str}, Sir.",
                router_ms=round((time.perf_counter() - t_router0) * 1000.0, 2),
            )

        if _DATE_RE.fullmatch(cmd):
            day_str = datetime.now().strftime("%A, %B %d, %Y")
            return FastMatch(
                matched=True,
                handler_name="local_date",
                reply=f"Today is {day_str}, Sir.",
                router_ms=round((time.perf_counter() - t_router0) * 1000.0, 2),
            )

        if _BATTERY_RE.fullmatch(cmd):
            t_tool0 = time.perf_counter()
            batt = psutil.sensors_battery()
            tool_ms = round((time.perf_counter() - t_tool0) * 1000.0, 2)
            if batt is not None:
                pct = int(round(batt.percent))
                state = "charging" if batt.power_plugged else "on battery"
                reply = f"Battery is at {pct} percent and {state}, Sir."
            elif telemetry and telemetry.get("battery"):
                reply = f"Power status reports {telemetry['battery'].get('label', 'nominal')}, Sir."
            else:
                reply = "Running on AC desktop power, Sir."
            return FastMatch(
                matched=True,
                handler_name="battery_status",
                reply=reply,
                tool_result={"ok": True, "reply": reply},
                router_ms=round((t_tool0 - t_router0) * 1000.0, 2),
                tool_ms=tool_ms,
            )

        if re.fullmatch(r"(?:tell me )?(?:what(?:'s| is|s) (?:currently )?(?:visible )?on|describe|summarize) "
                        r"(?:my|the|this) (?:screen|desktop)(?: right now)?", cmd, re.I):
            started = time.perf_counter()
            result = describe_screen()
            return FastMatch(matched=True, handler_name="describe_screen", tool_result=result,
                             reply=result.get("description") or result.get("error", "Screen capture failed."),
                             router_ms=(started - t_router0) * 1000,
                             tool_ms=(time.perf_counter() - started) * 1000)

        picture = re.fullmatch(
            r"(?:describe|identify|what(?:'s| is)(?: in)?)\s+(?:(?:this|that|the|an?)\s+)?"
            r"(?:picture|photo|image)(?:\s+(?:on (?:my|the) screen|at (?P<path>.+)))?", cmd, re.I)
        if picture:
            started = time.perf_counter()
            path = (picture.group("path") or "").strip().strip('"')
            result = describe_image(path)
            return FastMatch(matched=True, handler_name="describe_image", tool_result=result,
                             reply=("It looks like " + result["caption"].rstrip(".") + "."
                                    if result.get("ok") else result["error"]),
                             router_ms=(started - t_router0) * 1000,
                             tool_ms=(time.perf_counter() - started) * 1000)

        # 3. Screenshot
        if _SCREENSHOT_RE.fullmatch(cmd):
            router_ms = round((time.perf_counter() - t_router0) * 1000.0, 2)
            t_tool0 = time.perf_counter()
            res = take_screenshot()
            tool_ms = round((time.perf_counter() - t_tool0) * 1000.0, 2)
            if res.get("ok"):
                return FastMatch(
                    matched=True,
                    handler_name="take_screenshot",
                    reply="Screenshot captured, Sir.",
                    ack_phrase="Screenshot captured.",
                    tool_result=res,
                    router_ms=router_ms,
                    tool_ms=tool_ms,
                )
            return FastMatch(
                matched=True,
                handler_name="take_screenshot",
                reply="Screenshot capture failed, Sir.",
                tool_result=res,
                router_ms=router_ms,
                tool_ms=tool_ms,
            )

        # 4. Volume & Mute
        if _VOL_MUTE_RE.fullmatch(cmd):
            router_ms = round((time.perf_counter() - t_router0) * 1000.0, 2)
            t_tool0 = time.perf_counter()
            res = audio_control("mute")
            tool_ms = round((time.perf_counter() - t_tool0) * 1000.0, 2)
            return FastMatch(
                matched=True,
                handler_name="audio_mute",
                reply="Audio muted.",
                ack_phrase="Audio muted.",
                tool_result=res,
                router_ms=router_ms,
                tool_ms=tool_ms,
            )

        if _VOL_UNMUTE_RE.fullmatch(cmd):
            router_ms = round((time.perf_counter() - t_router0) * 1000.0, 2)
            t_tool0 = time.perf_counter()
            res = audio_control("unmute")
            tool_ms = round((time.perf_counter() - t_tool0) * 1000.0, 2)
            return FastMatch(
                matched=True,
                handler_name="audio_unmute",
                reply="Audio unmuted.",
                ack_phrase="Audio unmuted.",
                tool_result=res,
                router_ms=router_ms,
                tool_ms=tool_ms,
            )

        m = _VOL_SET_RE.fullmatch(cmd)
        if m:
            lvl = max(0, min(100, int(m.group("level"))))
            router_ms = round((time.perf_counter() - t_router0) * 1000.0, 2)
            t_tool0 = time.perf_counter()
            res = audio_control("set", lvl)
            tool_ms = round((time.perf_counter() - t_tool0) * 1000.0, 2)
            return FastMatch(
                matched=True,
                handler_name="audio_set",
                reply=f"Volume set to {lvl} percent.",
                ack_phrase="Volume updated.",
                tool_result=res,
                router_ms=router_ms,
                tool_ms=tool_ms,
            )

        m = _VOL_STEP_RE.fullmatch(cmd)
        if m:
            d = (m.group("dir") or "").lower()
            step = int(m.group("step")) if m.group("step") else 15
            action = "up" if any(w in d for w in ("increase", "raise", "up", "louder")) else "down"
            router_ms = round((time.perf_counter() - t_router0) * 1000.0, 2)
            t_tool0 = time.perf_counter()
            res = audio_control(action, step)
            tool_ms = round((time.perf_counter() - t_tool0) * 1000.0, 2)
            return FastMatch(
                matched=True,
                handler_name=f"audio_{action}",
                reply="Volume updated.",
                ack_phrase="Volume updated.",
                tool_result=res,
                router_ms=router_ms,
                tool_ms=tool_ms,
            )

        # 5. Brightness
        m = _BRI_SET_RE.fullmatch(cmd)
        if m:
            lvl = max(0, min(100, int(m.group("level"))))
            router_ms = round((time.perf_counter() - t_router0) * 1000.0, 2)
            t_tool0 = time.perf_counter()
            res = brightness_control("set", lvl)
            tool_ms = round((time.perf_counter() - t_tool0) * 1000.0, 2)
            return FastMatch(
                matched=True,
                handler_name="brightness_set",
                reply=f"Brightness set to {lvl} percent.",
                ack_phrase="Brightness updated.",
                tool_result=res,
                router_ms=router_ms,
                tool_ms=tool_ms,
            )

        m = _BRI_STEP_RE.fullmatch(cmd)
        if m:
            d = (m.group("dir") or "").lower()
            step = int(m.group("step")) if m.group("step") else 15
            action = "up" if any(w in d for w in ("increase", "raise", "up", "brighter")) else "down"
            router_ms = round((time.perf_counter() - t_router0) * 1000.0, 2)
            t_tool0 = time.perf_counter()
            res = brightness_control(action, step)
            tool_ms = round((time.perf_counter() - t_tool0) * 1000.0, 2)
            return FastMatch(
                matched=True,
                handler_name=f"brightness_{action}",
                reply="Brightness updated.",
                ack_phrase="Brightness updated.",
                tool_result=res,
                router_ms=router_ms,
                tool_ms=tool_ms,
            )

        # 6. YouTube playback
        m = _YOUTUBE_RE.fullmatch(cmd)
        if m:
            query = (m.group("query") or m.group("query2") or "").strip()
            if query:
                router_ms = round((time.perf_counter() - t_router0) * 1000.0, 2)
                t_tool0 = time.perf_counter()
                res = play_youtube_video(query)
                tool_ms = round((time.perf_counter() - t_tool0) * 1000.0, 2)
                return FastMatch(
                    matched=True,
                    handler_name="play_youtube_video",
                    reply=f"Playing {query} on YouTube.",
                    ack_phrase="Playing now.",
                    tool_result=res,
                    router_ms=router_ms,
                    tool_ms=tool_ms,
                )

        # 7. Explicit Google Search
        m = _GOOGLE_RE.fullmatch(cmd)
        if m:
            query = (m.group("query") or "").strip()
            if query:
                router_ms = round((time.perf_counter() - t_router0) * 1000.0, 2)
                t_tool0 = time.perf_counter()
                res = search_google(query)
                tool_ms = round((time.perf_counter() - t_tool0) * 1000.0, 2)
                return FastMatch(
                    matched=True,
                    handler_name="search_google",
                    reply="Opening now.",
                    ack_phrase="Opening now.",
                    tool_result=res,
                    router_ms=router_ms,
                    tool_ms=tool_ms,
                )

        # 8. Open / Launch App or direct URL
        m = _OPEN_APP_RE.fullmatch(cmd)
        if m:
            target = (m.group("target") or "").strip().strip('"').strip("'")
            if target and not _APP_MULTI_WORD_NOUN_SKIP_RE.match(target) and len(target.split()) <= 4:
                router_ms = round((time.perf_counter() - t_router0) * 1000.0, 2)
                t_tool0 = time.perf_counter()
                if _URL_LIKE_RE.fullmatch(target):
                    res = open_url(target)
                    handler = "open_url"
                else:
                    res = launch_app(target)
                    handler = "launch_app"
                tool_ms = round((time.perf_counter() - t_tool0) * 1000.0, 2)
                if res.get("ok"):
                    return FastMatch(
                        matched=True,
                        handler_name=handler,
                        reply=f"Opening {target}.",
                        ack_phrase="Opening now.",
                        tool_result=res,
                        router_ms=router_ms,
                        tool_ms=tool_ms,
                    )
                # Unknown phrase or ambiguous noun (e.g. "open project summary") -> fall back to LLM cleanly
                return FastMatch(
                    matched=False,
                    handler_name=handler,
                    fallback_to_llm=True,
                    router_ms=router_ms,
                    tool_ms=tool_ms,
                )

        # 9. Close / Kill App
        m = _CLOSE_APP_RE.fullmatch(cmd)
        if m:
            verb = (m.group("verb") or "").lower()
            target = (m.group("target") or "").strip().strip('"').strip("'")
            if (
                target
                and not _APP_MULTI_WORD_NOUN_SKIP_RE.match(target)
                and not _PROTECTED_TARGET_RE.search(target)
                and len(target.split()) <= 3
            ):
                router_ms = round((time.perf_counter() - t_router0) * 1000.0, 2)
                t_tool0 = time.perf_counter()
                if verb in ("kill", "terminate"):
                    res = kill_process(target)
                    handler = "kill_process"
                else:
                    res = manage_window("close", target)
                    handler = "manage_window"
                    if not res.get("ok"):
                        res = kill_process(target)
                        handler = "kill_process"
                tool_ms = round((time.perf_counter() - t_tool0) * 1000.0, 2)
                if res.get("ok"):
                    return FastMatch(
                        matched=True,
                        handler_name=handler,
                        reply=f"Closing {target}.",
                        ack_phrase="Closing now.",
                        tool_result=res,
                        router_ms=router_ms,
                        tool_ms=tool_ms,
                    )
                return FastMatch(
                    matched=False,
                    handler_name=handler,
                    fallback_to_llm=True,
                    router_ms=router_ms,
                    tool_ms=tool_ms,
                )

        return FastMatch(matched=False, router_ms=round((time.perf_counter() - t_router0) * 1000.0, 2))
