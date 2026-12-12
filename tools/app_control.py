"""Windows Application & Window Management Tools for J.A.R.V.I.S."""

from __future__ import annotations

import difflib
import json
import os
import shutil
import subprocess
import threading
import time
import winreg
from pathlib import Path
from typing import Any, Optional

import psutil

from command_runtime import checkpoint
from process_runner import run_process

try:
    import win32con
    import win32gui
    import win32process
except Exception:  # pragma: no cover
    win32con = None
    win32gui = None
    win32process = None

CREATE_NO_WINDOW = 0x08000000
_CATALOG_LOCK = threading.Lock()
_CATALOG_CACHE: dict[str, tuple[float, dict[str, str]]] = {}
_CATALOG_SOURCE_LOCKS = {name: threading.Lock() for name in ("menu", "registry", "uwp")}


def clear_app_catalog_cache() -> None:
    with _CATALOG_LOCK:
        _CATALOG_CACHE.clear()


def _cached_catalog(name: str, collect) -> dict[str, str]:
    # A slow UWP refresh must not block reads of the menu/registry caches.
    lock = _CATALOG_SOURCE_LOCKS[name]
    while not lock.acquire(timeout=0.05):
        checkpoint()
    try:
        cached = _CATALOG_CACHE.get(name)
        if cached and time.monotonic() - cached[0] < 300:
            return dict(cached[1])
        checkpoint()
        entries = collect()
        checkpoint()
        _CATALOG_CACHE[name] = (time.monotonic(), entries)
        return dict(entries)
    finally:
        lock.release()


def warm_app_catalog() -> None:
    """Warm up in a background thread; retain results for five minutes."""
    for name, collect in (("menu", _collect_start_menu_apps), ("registry", _collect_registry_app_paths), ("uwp", _collect_uwp_apps)):
        _cached_catalog(name, collect)


def _collect_start_menu_apps() -> dict[str, str]:
    """Collect Start Menu shortcut names -> full .lnk paths."""
    apps: dict[str, str] = {}
    roots = [
        Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "Microsoft" / "Windows" / "Start Menu" / "Programs",
        Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs",
    ]
    for root in roots:
        if not root.exists():
            continue
        for lnk in root.rglob("*.lnk"):
            stem = lnk.stem.lower().strip()
            if stem and "uninstall" not in stem:
                apps.setdefault(stem, str(lnk))
    return apps


def _collect_registry_app_paths() -> dict[str, str]:
    """Collect registered executables from Windows App Paths registry keys."""
    apps: dict[str, str] = {}
    subkey = r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths"
    for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        try:
            with winreg.OpenKey(hive, subkey) as key:
                count = winreg.QueryInfoKey(key)[0]
                for i in range(count):
                    exe_name = winreg.EnumKey(key, i)
                    try:
                        with winreg.OpenKey(key, exe_name) as app_key:
                            val, _ = winreg.QueryValueEx(app_key, "")
                            if val:
                                clean_key = exe_name.lower().removesuffix(".exe")
                                apps.setdefault(clean_key, str(val).strip('"'))
                    except OSError:
                        continue
        except OSError:
            continue
    return apps


def _collect_uwp_apps() -> dict[str, str]:
    """Query UWP / Store apps via PowerShell Get-StartApps."""
    apps: dict[str, str] = {}
    try:
        proc = run_process(
            ["powershell.exe", "-NoProfile", "-Command", "Get-StartApps | ConvertTo-Json -Compress"],
            timeout=5.0,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            data = json.loads(proc.stdout)
            if isinstance(data, dict):
                data = [data]
            for item in data:
                name = str(item.get("Name", "")).lower().strip()
                app_id = str(item.get("AppID", "")).strip()
                if name and app_id:
                    apps.setdefault(name, f"shell:AppsFolder\\{app_id}")
    except Exception:
        pass
    return apps


def launch_app(app_name: str) -> dict[str, Any]:
    """Launch a Windows app."""
    checkpoint()
    query = (app_name or "").strip().lower()
    if not query:
        return {"ok": False, "error": "No application name specified."}

    # Direct aliases for common requests
    aliases = {
        "vscode": "visual studio code",
        "vs code": "visual studio code",
        "edge": "microsoft edge",
        "chrome": "google chrome",
        "terminal": "windows terminal",
        "cmd": "cmd.exe",
        "powershell": "powershell.exe",
        "explorer": "explorer.exe",
        "file explorer": "explorer.exe",
        "calculator": "calc.exe",
        "settings": "ms-settings:",
    }
    normalized = aliases.get(query, query)

    # 1. URI / direct PATH check
    if normalized.endswith(":"):
        os.startfile(normalized)  # type: ignore[attr-defined]
        return {"ok": True, "launched": normalized, "method": "uri"}

    direct_path = shutil.which(normalized) or shutil.which(f"{normalized}.exe")
    if direct_path:
        subprocess.Popen([direct_path], creationflags=subprocess.DETACHED_PROCESS | CREATE_NO_WINDOW)
        return {"ok": True, "launched": direct_path, "method": "PATH"}

    # 2. Gather Start Menu + Registry + UWP catalog
    catalog: dict[str, tuple[str, str]] = {}
    for k, v in _cached_catalog("menu", _collect_start_menu_apps).items():
        catalog[k] = (v, "start_menu")
    for k, v in _cached_catalog("registry", _collect_registry_app_paths).items():
        catalog.setdefault(k, (v, "registry"))

    # Exact or substring match before UWP lookup
    for name, (target, src) in catalog.items():
        if normalized == name or normalized in name:
            checkpoint()
            os.startfile(target)  # type: ignore[attr-defined]
            return {"ok": True, "launched": target, "matched_name": name, "method": src}

    # Include UWP apps
    for k, v in _cached_catalog("uwp", _collect_uwp_apps).items():
        catalog.setdefault(k, (v, "uwp"))

    for name, (target, src) in catalog.items():
        if normalized == name or normalized in name:
            checkpoint()
            if target.startswith("shell:"):
                subprocess.Popen(["explorer.exe", target])
            else:
                os.startfile(target)  # type: ignore[attr-defined]
            return {"ok": True, "launched": target, "matched_name": name, "method": src}

    # 3. Fuzzy match across entire catalog
    matches = difflib.get_close_matches(normalized, list(catalog.keys()), n=1, cutoff=0.55)
    if matches:
        checkpoint()
        best = matches[0]
        target, src = catalog[best]
        if target.startswith("shell:"):
            subprocess.Popen(["explorer.exe", target])
        else:
            os.startfile(target)  # type: ignore[attr-defined]
        return {"ok": True, "launched": target, "matched_name": best, "method": f"fuzzy_{src}"}

    return {"ok": False, "error": f"Could not locate an application matching '{app_name}'."}


def kill_process(target: str) -> dict[str, Any]:
    """Kill process by name or PID."""
    raw = (target or "").strip()
    if not raw:
        return {"ok": False, "error": "Provide a process name or PID."}

    killed: list[dict[str, Any]] = []
    if raw.isdigit():
        pid = int(raw)
        try:
            proc = psutil.Process(pid)
            name = proc.name()
            proc.terminate()
            proc.wait(timeout=3)
            killed.append({"pid": pid, "name": name})
        except psutil.TimeoutExpired:
            psutil.Process(pid).kill()
            killed.append({"pid": pid, "name": raw})
        except Exception as exc:
            return {"ok": False, "error": f"Failed to terminate PID {pid}: {exc}"}
        return {"ok": True, "killed": killed}

    needle = raw.lower().removesuffix(".exe")
    for proc in psutil.process_iter(["pid", "name"]):
        try:
            pname = (proc.info.get("name") or "").lower()
            if needle in pname:
                proc.terminate()
                killed.append({"pid": proc.info["pid"], "name": proc.info["name"]})
        except Exception:
            continue

    if not killed:
        return {"ok": False, "error": f"No active process found matching '{target}'."}
    return {"ok": True, "killed": killed}


def _enumerate_windows() -> list[dict[str, Any]]:
    """Return visible top-level windows with titles and process names."""
    if win32gui is None:
        return []
    results: list[dict[str, Any]] = []

    def _cb(hwnd: int, _: Any) -> bool:
        if not win32gui.IsWindowVisible(hwnd):
            return True
        title = (win32gui.GetWindowText(hwnd) or "").strip()
        if not title:
            return True
        proc_name = ""
        try:
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            proc_name = psutil.Process(pid).name()
        except Exception:
            pass
        results.append({"hwnd": hwnd, "title": title, "process": proc_name})
        return True

    win32gui.EnumWindows(_cb, None)
    return results


def manage_window(action: str, window_title: str = "") -> dict[str, Any]:
    """Control or list windows."""
    act = (action or "list").strip().lower()
    windows = _enumerate_windows()

    if act == "list":
        return {"ok": True, "windows": windows[:25]}

    if not window_title:
        return {"ok": False, "error": "Provide window_title to target a window."}

    needle = window_title.lower().strip()
    matches = [w for w in windows if needle in w["title"].lower() or needle in w["process"].lower()]
    if not matches:
        titles = [w["title"] for w in windows]
        close = difflib.get_close_matches(window_title, titles, n=1, cutoff=0.45)
        if close:
            matches = [w for w in windows if w["title"] == close[0]]

    if not matches:
        return {"ok": False, "error": f"No open window found matching '{window_title}'."}

    target = matches[0]
    hwnd = target["hwnd"]
    if win32gui is None or win32con is None:
        return {"ok": False, "error": "pywin32 window controls unavailable."}

    try:
        if act in ("switch", "focus", "activate"):
            if win32gui.IsIconic(hwnd):
                win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
            win32gui.SetForegroundWindow(hwnd)
        elif act == "minimize":
            win32gui.ShowWindow(hwnd, win32con.SW_MINIMIZE)
        elif act == "maximize":
            win32gui.ShowWindow(hwnd, win32con.SW_MAXIMIZE)
        elif act == "restore":
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
        elif act == "close":
            win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)
        else:
            return {"ok": False, "error": f"Unknown window action '{action}'."}
        return {"ok": True, "action": act, "window": target["title"]}
    except Exception as exc:
        return {"ok": False, "error": f"Window action '{act}' failed on '{target['title']}': {exc}"}
