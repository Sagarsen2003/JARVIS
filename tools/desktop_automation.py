"""Desktop Automation, Notepad Dictation, Hotkeys & Gemini Screen Vision Tools."""

from __future__ import annotations

import base64
import io
import json
import os
from model_routing import configured_gemini_key
import re
import subprocess
import time
import tempfile
from process_runner import run_process
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from command_runtime import CommandCancelled, CommandTimeout, checkpoint, network_call, remaining_timeout

import mss
import pyautogui
import pyperclip
from PIL import Image, ImageGrab

try:
    from groq import Groq
except Exception:  # pragma: no cover
    Groq = None

try:
    from google import genai
    from google.genai import types
except Exception:  # pragma: no cover
    genai = None
    types = None

pyautogui.FAILSAFE = True
pyautogui.PAUSE = 0.05


def type_in_notepad(text: str, save_path: Optional[str] = None) -> dict[str, Any]:
    """Paste text into Notepad."""
    content = text or ""
    try:
        subprocess.Popen(["notepad.exe"])
        time.sleep(0.9)
        pyperclip.copy(content)
        pyautogui.hotkey("ctrl", "v")
        if save_path:
            target = str(Path(save_path).expanduser().resolve())
            Path(target).parent.mkdir(parents=True, exist_ok=True)
            time.sleep(0.25)
            pyautogui.hotkey("ctrl", "s")
            time.sleep(0.45)
            pyperclip.copy(target)
            pyautogui.hotkey("ctrl", "v")
            pyautogui.press("enter")
            return {"ok": True, "characters": len(content), "saved_to": target}
        return {"ok": True, "characters": len(content)}
    except Exception as exc:
        return {"ok": False, "error": f"Notepad dictation failed: {exc}"}


def press_hotkey(keys: list[str]) -> dict[str, Any]:
    """Send keyboard hotkey."""
    if not keys:
        return {"ok": False, "error": "No keys provided."}
    try:
        clean_keys = [str(k).strip().lower() for k in keys if str(k).strip()]
        pyautogui.hotkey(*clean_keys)
        return {"ok": True, "hotkey": "+".join(clean_keys)}
    except Exception as exc:
        return {"ok": False, "error": f"Hotkey execution failed: {exc}"}


def type_text(text: str) -> dict[str, Any]:
    """Paste text at cursor."""
    if not text:
        return {"ok": False, "error": "No text provided."}
    try:
        pyperclip.copy(text)
        pyautogui.hotkey("ctrl", "v")
        return {"ok": True, "characters": len(text)}
    except Exception as exc:
        return {"ok": False, "error": f"Text entry failed: {exc}"}


def take_screenshot(save_path: Optional[str] = None) -> dict[str, Any]:
    """Capture desktop PNG screenshot."""
    try:
        if save_path:
            out_path = Path(save_path).expanduser().resolve()
        else:
            shots_dir = Path.cwd() / "screenshots"
            shots_dir.mkdir(parents=True, exist_ok=True)
            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
            out_path = shots_dir / f"jarvis_screen_{ts}.png"

        out_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            mss_cls = getattr(mss, "MSS", mss.mss)
            with mss_cls() as sct:
                monitor = sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0]
                raw = sct.grab(monitor)
                img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
                img.save(str(out_path), format="PNG")
                return {
                    "ok": True,
                    "path": str(out_path),
                    "width": raw.width,
                    "height": raw.height,
                }
        except Exception as mss_exc:
            # Fallback to PIL ImageGrab when BitBlt/mss hits desktop handle issues
            img = ImageGrab.grab()
            img.save(str(out_path), format="PNG")
            return {
                "ok": True,
                "path": str(out_path),
                "width": img.width,
                "height": img.height,
                "fallback": f"ImageGrab ({mss_exc})",
            }
    except Exception as exc:
        return {"ok": False, "error": f"Screenshot capture failed: {exc}"}


def _read_visible_text() -> dict[str, Any]:
    """Read one screen capture locally and release it immediately."""
    with tempfile.TemporaryDirectory(prefix="jarvis-screen-") as folder:
        path = Path(folder) / "screen.png"
        shot = take_screenshot(str(path))
        if not shot.get("ok"):
            return shot
        return _read_capture_text(path)


def _read_capture_text(path: Path) -> dict[str, Any]:
    # The Windows OCR engine has a maximum input dimension.
    with Image.open(path) as source:
        if max(source.size) > 4000:
            source.thumbnail((4000, 4000))
            resized = source.copy()
        else:
            resized = None
    if resized is not None:
        resized.save(path)
    host = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    try:
        result = run_process([str(host), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "RemoteSigned",
                              "-File", str(Path(__file__).with_name("windows_ocr.ps1")), str(path)], timeout=7)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "Reading the screen timed out. Try again with the error visible."}
    if result.returncode:
        return {"ok": False, "error": "Windows could not read the screenshot. Check the installed Windows OCR language."}
    text = result.stdout.strip()
    if not text:
        return {"ok": False, "error": "No readable text was visible. Enlarge the code or error and try again."}
    # Keep both the editor heading and terminal traceback when the screen is dense.
    if len(text) > 4800:
        text = text[:2000] + "\n[...]\n" + text[-2700:]
    return {"ok": True, "source": "Windows OCR", "visible_text": text}


def analyze_screen(question: str = "Analyze what is on my screen and offer concise next steps.") -> dict[str, Any]:
    """Read visible screen text or code errors."""
    if os.getenv("BRAIN_PROVIDER", "auto").strip().lower() == "groq_only":
        return _read_visible_text()
    shot = take_screenshot()
    if not shot.get("ok"):
        return shot

    with open(shot["path"], "rb") as fh:
        img_bytes = fh.read()

    # 1. Try Groq multimodal vision (meta-llama/llama-4-scout-17b-16e-instruct) if configured
    groq_key = os.getenv("GROQ_API_KEY", "").strip()
    if groq_key and groq_key != "your_groq_api_key_here" and Groq is not None:
        try:
            b64 = base64.b64encode(img_bytes).decode("ascii")
            g_client = Groq(api_key=groq_key, timeout=8.0, max_retries=0)
            v_model = os.getenv("GROQ_VISION_MODEL", "meta-llama/llama-4-scout-17b-16e-instruct").strip()
            resp = network_call(g_client.chat.completions.create, timeout=8,
                model=v_model,
                messages=[
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": question},
                            {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
                        ],
                    }
                ],
                temperature=0.3,
                max_tokens=384,
            )
            return {
                "ok": True,
                "provider": f"groq:{v_model}",
                "screenshot": shot["path"],
                "analysis": (resp.choices[0].message.content or "").strip(),
            }
        except Exception as exc:
            # Fall through cleanly to Gemini Vision if available
            groq_err = str(exc)
    else:
        groq_err = None

    # 2. Fallback / route to Gemini Vision if GEMINI_API_KEY is present
    api_key = configured_gemini_key()
    if not api_key or api_key == "your_gemini_api_key_here":
        return {
            "ok": False,
            "screenshot": shot["path"],
            "error": groq_err or "Neither GROQ_API_KEY nor GEMINI_API_KEY is configured for screen vision.",
        }
    if genai is None or types is None:
        return {"ok": False, "screenshot": shot["path"], "error": "google-genai SDK is unavailable."}

    return {
        "ok": False,
        "screenshot": shot["path"],
        "error": f"Screen vision analysis failed: {groq_err or 'No vision API succeeded.'}",
    }


def detect_ui_coordinates(target_description: str, click: bool = False) -> dict[str, Any]:
    """Find UI element [x, y]."""
    shot = take_screenshot()
    if not shot.get("ok"):
        return shot

    width = int(shot.get("width", 1920))
    height = int(shot.get("height", 1080))
    api_key = configured_gemini_key()
    if not api_key or api_key == "your_gemini_api_key_here" or genai is None or types is None:
        return {"ok": False, "screenshot": shot["path"], "error": "GEMINI_API_KEY required for UI coordinate detection."}

    with open(shot["path"], "rb") as fh:
        img_bytes = fh.read()

    client = genai.Client(api_key=api_key, http_options=types.HttpOptions(timeout=8000, retry_options=types.HttpRetryOptions(attempts=1)))
    prompt = (
        f"Screen resolution is {width}x{height} pixels (origin top-left 0,0). "
        f"Locate the UI element: '{target_description}'. "
        'Reply ONLY with strict JSON: {"found": true, "x": <int pixel>, "y": <int pixel>, "label": "<element>"} '
        'or {"found": false, "reason": "..."}.'
    )
    models = [
        os.getenv("GEMINI_SPATIAL_MODEL", "gemini-robotics-er-2-preview").strip() or "gemini-robotics-er-2-preview",
        os.getenv("GEMINI_FALLBACK_MODEL", "gemini-3.6-flash").strip() or "gemini-3.6-flash",
        os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite",
    ]
    last_err = ""
    for model in models:
        checkpoint()
        try:
            resp = network_call(client.models.generate_content, timeout=8,
                model=model,
                contents=[types.Part.from_bytes(data=img_bytes, mime_type="image/png"), prompt],
            )
            raw = (resp.text or "").strip()
            m = re.search(r"\{.*\}", raw, flags=re.DOTALL)
            if not m:
                continue
            parsed = json.loads(m.group(0))
            if not parsed.get("found"):
                return {"ok": False, "model": model, "screenshot": shot["path"], "error": parsed.get("reason", "Not found")}
            x = max(0, min(width - 1, int(parsed["x"])))
            y = max(0, min(height - 1, int(parsed["y"])))
            checkpoint()
            if click:
                pyautogui.click(x, y)
            return {
                "ok": True,
                "model": model,
                "x": x,
                "y": y,
                "clicked": click,
                "label": parsed.get("label", target_description),
                "screenshot": shot["path"],
            }
        except (CommandCancelled, CommandTimeout):
            raise
        except Exception as exc:
            last_err = str(exc)
            continue

    return {"ok": False, "screenshot": shot["path"], "error": f"UI coordinate detection failed: {last_err}"}
