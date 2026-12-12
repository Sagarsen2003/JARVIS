"""Dynamic PowerShell / CMD Terminal Executor for J.A.R.V.I.S."""

from __future__ import annotations

import subprocess
from typing import Any

from command_runtime import CommandCancelled, CommandTimeout, current_context
from process_runner import run_process

CREATE_NO_WINDOW = 0x08000000


def run_terminal_command(command: str, shell: str = "powershell", timeout: int = 30) -> dict[str, Any]:
    """Run PowerShell or CMD command."""
    cmd = (command or "").strip()
    if not cmd:
        return {"ok": False, "error": "Command cannot be empty."}

    sh = (shell or "powershell").strip().lower()
    argv = (
        ["cmd.exe", "/c", cmd]
        if sh == "cmd"
        else ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", cmd]
    )

    try:
        context = current_context()
        maximum = 300 if context and context.profile and context.profile.major else 120
        proc = run_process(argv, timeout=max(1, min(maximum, int(timeout))))
        return {
            "ok": proc.returncode == 0,
            "returncode": proc.returncode,
            "stdout": (proc.stdout or "").strip()[:6000],
            "stderr": (proc.stderr or "").strip()[:2000],
        }
    except (CommandCancelled, CommandTimeout):
        raise
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"Command timed out after {timeout}s."}
    except Exception as exc:
        return {"ok": False, "error": f"Execution failed: {exc}"}
