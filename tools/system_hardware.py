"""Windows System Hardware & Power Control Tools for J.A.R.V.I.S."""

from __future__ import annotations

import ctypes
import subprocess
from ctypes import POINTER, cast
from typing import Any, Optional

from command_runtime import bounded_network, checkpoint
from process_runner import run_process

try:
    import comtypes
    from comtypes import CLSCTX_ALL
    from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume
except Exception:  # pragma: no cover
    comtypes = None
    CLSCTX_ALL = None
    AudioUtilities = None
    IAudioEndpointVolume = None

try:
    import screen_brightness_control as sbc
except Exception:  # pragma: no cover
    sbc = None

CREATE_NO_WINDOW = 0x08000000


def _with_volume_endpoint(fn: Any) -> dict[str, Any]:
    """Initialize COM cleanly on the calling thread and invoke volume callback."""
    if AudioUtilities is None or comtypes is None:
        return {"ok": False, "error": "pycaw/comtypes unavailable."}
    try:
        comtypes.CoInitialize()
    except Exception:
        pass
    try:
        devices = AudioUtilities.GetSpeakers()
        if hasattr(devices, "EndpointVolume") and devices.EndpointVolume is not None:
            volume = devices.EndpointVolume
        else:
            interface = devices.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
            volume = cast(interface, POINTER(IAudioEndpointVolume))
        return fn(volume)
    except Exception as exc:
        return {"ok": False, "error": f"Audio control failed: {exc}"}
    finally:
        try:
            comtypes.CoUninitialize()
        except Exception:
            pass


def audio_control(action: str, level: Optional[int] = None) -> dict[str, Any]:
    """Control system audio volume."""
    act = (action or "get").strip().lower()

    def _op(volume: Any) -> dict[str, Any]:
        current = int(round(volume.GetMasterVolumeLevelScalar() * 100))
        muted = bool(volume.GetMute())

        if act == "get":
            return {"ok": True, "volume_percent": current, "muted": muted}
        if act == "mute":
            volume.SetMute(1, None)
            return {"ok": True, "volume_percent": current, "muted": True}
        if act == "unmute":
            volume.SetMute(0, None)
            return {"ok": True, "volume_percent": current, "muted": False}
        if act in ("up", "increase"):
            step = level if level is not None else 10
            target = max(0, min(100, current + step))
            volume.SetMute(0, None)
            volume.SetMasterVolumeLevelScalar(target / 100.0, None)
            return {"ok": True, "volume_percent": target, "muted": False}
        if act in ("down", "decrease"):
            step = level if level is not None else 10
            target = max(0, min(100, current - step))
            volume.SetMasterVolumeLevelScalar(target / 100.0, None)
            return {"ok": True, "volume_percent": target, "muted": muted}
        if act == "set":
            if level is None:
                return {"ok": False, "error": "Provide 'level' (0-100) for volume set."}
            target = max(0, min(100, int(level)))
            volume.SetMute(0, None)
            volume.SetMasterVolumeLevelScalar(target / 100.0, None)
            return {"ok": True, "volume_percent": target, "muted": False}
        return {"ok": False, "error": f"Unknown audio action '{action}'."}

    return _with_volume_endpoint(_op)


def brightness_control(action: str, level: Optional[int] = None) -> dict[str, Any]:
    """Control display brightness (0-100)."""
    act = (action or "get").strip().lower()
    if sbc is None:
        return {"ok": False, "error": "screen-brightness-control package unavailable."}
    try:
        current_list = sbc.get_brightness()
        current = int(current_list[0]) if isinstance(current_list, list) and current_list else int(current_list)
        if act == "get":
            return {"ok": True, "brightness_percent": current}
        if act in ("up", "increase"):
            target = max(0, min(100, current + (level if level is not None else 15)))
            sbc.set_brightness(target)
            return {"ok": True, "brightness_percent": target}
        if act in ("down", "decrease"):
            target = max(0, min(100, current - (level if level is not None else 15)))
            sbc.set_brightness(target)
            return {"ok": True, "brightness_percent": target}
        if act == "set":
            if level is None:
                return {"ok": False, "error": "Provide 'level' (0-100) for brightness."}
            target = max(0, min(100, int(level)))
            sbc.set_brightness(target)
            return {"ok": True, "brightness_percent": target}
        return {"ok": False, "error": f"Unknown brightness action '{action}'."}
    except Exception as exc:
        return {"ok": False, "error": f"Brightness control unavailable (external monitor or WMI limit): {exc}"}


def connectivity_control(target: str, action: str = "status") -> dict[str, Any]:
    """Check or toggle Wi-Fi/Bluetooth."""
    tgt = (target or "").strip().lower()
    act = (action or "status").strip().lower()

    if tgt in ("wifi", "wi-fi"):
        if act == "status":
            proc = run_process(
                ["netsh", "wlan", "show", "interfaces"],
                timeout=4,
            )
            return {"ok": proc.returncode == 0, "target": "wifi", "details": proc.stdout.strip()[:1200]}

        enable_cmd = (
            "Get-NetAdapter | Where-Object { $_.Name -match 'Wi-Fi|Wireless|WLAN' } | "
            + ("Enable-NetAdapter -Confirm:$false" if act in ("on", "enable") else "Disable-NetAdapter -Confirm:$false")
        )
        proc = run_process(
            ["powershell.exe", "-NoProfile", "-Command", enable_cmd],
            timeout=6,
        )
        if proc.returncode != 0:
            return {
                "ok": False,
                "target": "wifi",
                "error": (proc.stderr or proc.stdout or "May require Administrator privilege.").strip(),
            }
        return {"ok": True, "target": "wifi", "action": act}

    if tgt == "bluetooth":
        if act == "status":
            ps = (
                "Add-Type -AssemblyName System.Runtime.WindowsRuntime;"
                "Get-PnpDevice -Class Bluetooth | Select-Object Status, FriendlyName | ConvertTo-Json -Compress"
            )
            proc = run_process(
                ["powershell.exe", "-NoProfile", "-Command", ps],
                timeout=6,
            )
            return {"ok": proc.returncode == 0, "target": "bluetooth", "details": proc.stdout.strip()[:1200]}

        # Toggle via WinRT Radio API in PowerShell
        desired = "On" if act in ("on", "enable") else "Off"
        ps = (
            "$ErrorActionPreference='Stop';"
            "Add-Type -AssemblyName System.Runtime.WindowsRuntime;"
            "$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | "
            "Where-Object { $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and "
            "$_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0];"
            "Function Await($WinRtTask, $ResultType) {"
            "$asTask = $asTaskGeneric.MakeGenericMethod($ResultType);"
            "$netTask = $asTask.Invoke($null, @($WinRtTask));"
            "$netTask.Wait(-1) | Out-Null; $netTask.Result };"
            "[Windows.Devices.Radios.Radio,Windows.System.Devices,ContentType=WindowsRuntime] | Out-Null;"
            "$radios = Await ([Windows.Devices.Radios.Radio]::GetRadiosAsync()) "
            "([System.Collections.Generic.IReadOnlyList[Windows.Devices.Radios.Radio]]);"
            "$bt = $radios | Where-Object { $_.Kind -eq 'Bluetooth' };"
            f"if ($bt) {{ Await ($bt.SetStateAsync('{desired}')) ([Windows.Devices.Radios.RadioAccessStatus]) }}"
        )
        proc = run_process(
            ["powershell.exe", "-NoProfile", "-Command", ps],
            timeout=8,
        )
        if proc.returncode != 0:
            return {"ok": False, "target": "bluetooth", "error": (proc.stderr or "Bluetooth toggle failed").strip()}
        return {"ok": True, "target": "bluetooth", "state": desired}

    return {"ok": False, "error": "Target must be 'wifi' or 'bluetooth'."}


def empty_recycle_bin() -> dict[str, Any]:
    """Empty Recycle Bin (Tier-2)."""
    try:
        # SHERB_NOCONFIRMATION (1) | SHERB_NOPROGRESSUI (2) | SHERB_NOSOUND (4) = 7
        res = ctypes.windll.shell32.SHEmptyRecycleBinW(None, None, 0x0007)
        if res in (0, -2147418113):  # S_OK or already empty
            return {"ok": True, "message": "Recycle Bin emptied."}
        return {"ok": False, "error": f"SHEmptyRecycleBinW returned code {res}"}
    except Exception as exc:
        return {"ok": False, "error": f"Failed to empty Recycle Bin: {exc}"}


def power_control(action: str) -> dict[str, Any]:
    """Lock, sleep, restart, shutdown PC."""
    act = (action or "").strip().lower()
    try:
        if act == "lock":
            ctypes.windll.user32.LockWorkStation()
            return {"ok": True, "action": "lock"}
        if act == "sleep":
            subprocess.Popen(
                ["rundll32.exe", "powrprof.dll,SetSuspendState", "0,1,0"],
                creationflags=CREATE_NO_WINDOW,
            )
            return {"ok": True, "action": "sleep"}
        if act in ("restart", "reboot"):
            run_process(["shutdown", "/r", "/t", "3"], check=True)
            return {"ok": True, "action": "restart"}
        if act == "shutdown":
            run_process(["shutdown", "/s", "/t", "3"], check=True)
            return {"ok": True, "action": "shutdown"}
        return {"ok": False, "error": f"Unsupported power action '{action}'."}
    except Exception as exc:
        return {"ok": False, "error": f"Power action '{action}' failed: {exc}"}


@bounded_network(5)
def get_admin_and_hardware_status() -> dict[str, Any]:
    """Get Admin status and thermals."""
    try:
        is_admin = bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        is_admin = False

    cpu_temp_c: Optional[float] = None
    fan_rpm: Optional[int] = None
    try:
        import pythoncom
        import wmi

        pythoncom.CoInitialize()
        try:
            acpi = wmi.WMI(namespace="root\\wmi")
            zones = acpi.MSAcpi_ThermalZoneTemperature()
            if zones:
                c = (float(zones[0].CurrentTemperature) / 10.0) - 273.15
                if 5.0 <= c <= 125.0:
                    cpu_temp_c = round(c, 1)
        except Exception:
            pass
        try:
            cim = wmi.WMI(namespace="root\\cimv2")
            for fan in cim.Win32_Fan():
                spd = getattr(fan, "DesiredSpeed", None)
                if spd is not None and int(spd) > 0:
                    fan_rpm = int(spd)
                    break
        except Exception:
            pass
        finally:
            pythoncom.CoUninitialize()
    except Exception:
        pass

    return {
        "ok": True,
        "is_admin": is_admin,
        "cpu_temp_c": cpu_temp_c,
        "fan_rpm": fan_rpm,
    }


def manage_windows_service(action: str, service_name: str) -> dict[str, Any]:
    """Manage Windows service (Admin)."""
    act = (action or "status").strip().lower()
    svc = (service_name or "").strip()
    if not svc:
        return {"ok": False, "error": "Provide a Windows service name."}
    safe_svc = svc.replace("'", "''")
    if act == "status":
        cmd = f"Get-Service -Name '{safe_svc}' | Select-Object Name, DisplayName, Status, StartType | ConvertTo-Json -Compress"
    elif act == "start":
        cmd = f"Start-Service -Name '{safe_svc}'; (Get-Service -Name '{safe_svc}').Status.ToString()"
    elif act == "stop":
        cmd = f"Stop-Service -Name '{safe_svc}' -Force; (Get-Service -Name '{safe_svc}').Status.ToString()"
    elif act == "restart":
        cmd = f"Restart-Service -Name '{safe_svc}' -Force; (Get-Service -Name '{safe_svc}').Status.ToString()"
    else:
        return {"ok": False, "error": f"Unsupported service action '{action}'."}

    try:
        proc = run_process(
            ["powershell.exe", "-NoProfile", "-Command", cmd],
            timeout=15,
        )
        return {
            "ok": proc.returncode == 0,
            "service": svc,
            "action": act,
            "output": (proc.stdout or "").strip()[:1500],
            "error": (proc.stderr or "").strip()[:600],
        }
    except Exception as exc:
        return {"ok": False, "error": f"Service control failed: {exc}"}
