"""Two-Tier Safety Gate for J.A.R.V.I.S.

Tier 1 actions (read, search, query, launch apps, inspect screen) run immediately.
Tier 2 actions (delete files, empty recycle bin, send emails/WhatsApp, shutdown/restart,
or destructive terminal commands) require explicit spoken "Yes"/"Confirm" or HUD approval,
turning the HUD amber/red until resolved.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from typing import Any, Callable, Optional

from command_runtime import CommandCancelled, CommandTimeout, checkpoint

logger = logging.getLogger("jarvis.safety")

TIER2_TOOLS = {
    "delete_file_or_folder",
    "empty_recycle_bin",
    "send_email",
    "send_whatsapp_message",
    "power_control",
    "manage_windows_service",
}

DANGEROUS_SHELL_PATTERNS = [
    r"\bremove-item\b",
    r"\bdel\b\s+/[sqf]",
    r"\brmdir\b",
    r"\brd\b\s+/s",
    r"\brm\s+-r",
    r"\bformat(\.com|\.exe)?\b",
    r"\bshutdown\b",
    r"\brestart-computer\b",
    r"\bstop-computer\b",
    r"\bclear-recyclebin\b",
    r"\bcipher\s+/w",
    r"\bdiskpart\b",
    r"\breg\s+delete\b",
]


def is_tier2_action(tool_name: str, args: dict[str, Any]) -> tuple[bool, str]:
    """Determine whether a tool call requires Tier-2 human confirmation."""
    if tool_name == "delete_file_or_folder":
        target = args.get("path", "target path")
        return True, f"permanently delete '{target}'"

    if tool_name == "empty_recycle_bin":
        return True, "empty the Windows Recycle Bin"

    if tool_name == "send_email":
        to_addr = args.get("to", "recipient")
        subj = args.get("subject", "(no subject)")
        return True, f"send an email to {to_addr} with subject '{subj}'"

    if tool_name == "send_whatsapp_message":
        target = args.get("phone_or_contact", "contact")
        return True, f"send a WhatsApp message to {target}"

    if tool_name == "power_control":
        action = str(args.get("action", "")).lower()
        if action in ("shutdown", "restart", "reboot", "sleep", "hibernate"):
            return True, f"{action} this Windows PC"
        return False, ""

    if tool_name == "manage_windows_service":
        action = str(args.get("action", "")).lower()
        svc = str(args.get("service_name", "service"))
        if action in ("stop", "restart"):
            return True, f"{action} Windows service '{svc}'"
        return False, ""

    if tool_name == "run_terminal_command":
        cmd = str(args.get("command", ""))
        low = cmd.lower()
        for pat in DANGEROUS_SHELL_PATTERNS:
            if re.search(pat, low):
                return True, f"execute destructive terminal command: {cmd[:72]}"

    return False, ""


class SafetyGate:
    """Coordinates spoken & HUD confirmation for Tier-2 actions."""

    def __init__(
        self,
        speak_fn: Optional[Callable[[str], None]] = None,
        listen_confirm_fn: Optional[Callable[[float], Optional[bool]]] = None,
        hud_prompt_fn: Optional[Callable[[bool, str], None]] = None,
    ) -> None:
        self._speak_fn = speak_fn
        self._listen_confirm_fn = listen_confirm_fn
        self._hud_prompt_fn = hud_prompt_fn
        self._lock = threading.Lock()
        self._pending_event: Optional[threading.Event] = None
        self._pending_result: Optional[bool] = None
        self._auto_approve_for_tests = False
        self._cancel_confirm_fn: Optional[Callable[[], None]] = None

    def set_callbacks(
        self,
        speak_fn: Optional[Callable[[str], None]] = None,
        listen_confirm_fn: Optional[Callable[[float], Optional[bool]]] = None,
        hud_prompt_fn: Optional[Callable[[bool, str], None]] = None,
        cancel_confirm_fn: Optional[Callable[[], None]] = None,
    ) -> None:
        if speak_fn is not None:
            self._speak_fn = speak_fn
        if listen_confirm_fn is not None:
            self._listen_confirm_fn = listen_confirm_fn
        if hud_prompt_fn is not None:
            self._hud_prompt_fn = hud_prompt_fn
        if cancel_confirm_fn is not None:
            self._cancel_confirm_fn = cancel_confirm_fn

    def resolve_from_ui(self, approved: bool) -> None:
        """Called when the user clicks CONFIRM or ABORT on the HUD."""
        with self._lock:
            if self._pending_event is not None and not self._pending_event.is_set():
                self._pending_result = bool(approved)
                self._pending_event.set()

    def resolve_text(self, text: str) -> bool:
        """Consume a typed yes/no only while a confirmation is pending."""
        answer = text.casefold().strip(" .!?")
        if answer not in ("yes", "y", "confirm", "no", "n", "cancel", "abort"):
            return False
        with self._lock:
            if self._pending_event is None or self._pending_event.is_set():
                return False
            self._pending_result = answer in ("yes", "y", "confirm")
            self._pending_event.set()
            return True

    def request_confirmation(self, tool_name: str, args: dict[str, Any], timeout_s: float = 15.0) -> tuple[bool, str]:
        """Gate a tool call if Tier-2; returns (approved, reason)."""
        requires, description = is_tier2_action(tool_name, args)
        if not requires:
            return True, "Tier-1 safe operation"

        if self._auto_approve_for_tests:
            return True, "Test auto-approved"

        logger.warning("Tier-2 safety gate triggered for %s: %s", tool_name, description)
        event = threading.Event()
        with self._lock:
            self._pending_event = event
            self._pending_result = None

        if self._hud_prompt_fn:
            self._hud_prompt_fn(True, "Yes or no?")

        if self._speak_fn:
            try:
                self._speak_fn("Yes or no?")
            except Exception as exc:
                logger.debug("Safety prompt speech failed: %s", exc)

        def _voice_waiter() -> None:
            if not self._listen_confirm_fn or event.is_set():
                return
            try:
                decision = (
                    self._listen_confirm_fn(timeout_s, event)
                    if self._cancel_confirm_fn else self._listen_confirm_fn(timeout_s)
                )
                if decision is not None and not event.is_set():
                    with self._lock:
                        if not event.is_set():
                            self._pending_result = bool(decision)
                            event.set()
            except Exception as exc:
                logger.debug("Voice confirmation listener error: %s", exc)

        if self._listen_confirm_fn:
            threading.Thread(target=_voice_waiter, daemon=True, name="SafetyVoiceWaiter").start()

        deadline = time.monotonic() + timeout_s
        signaled = False
        try:
            while time.monotonic() < deadline:
                checkpoint()
                if event.wait(timeout=min(0.05, max(0, deadline - time.monotonic()))):
                    signaled = True
                    break
        except (CommandCancelled, CommandTimeout):
            pass
        with self._lock:
            approved = bool(self._pending_result) if signaled else False
            self._pending_event = None
            self._pending_result = None

        event.set()
        if self._cancel_confirm_fn:
            self._cancel_confirm_fn()

        if self._hud_prompt_fn:
            self._hud_prompt_fn(False, "")

        if approved:
            return True, "Confirmed by user"
        return False, "Action aborted or confirmation timed out"
