"""Public email and WhatsApp tools for J.A.R.V.I.S."""

from typing import Any
from tools.mail_service import (
    check_email_connections, list_email_accounts, read_email,
    read_unread_emails, search_emails, send_email,
)


def send_whatsapp_message(phone_or_contact: str, message: str) -> dict[str, Any]:
    """Send WhatsApp Web message (Tier-2)."""
    target = (phone_or_contact or "").strip()
    if not target or not message:
        return {"ok": False, "error": "Provide recipient phone number (with country code e.g. +1...) and message."}

    try:
        import pywhatkit

        if target.startswith("+"):
            pywhatkit.sendwhatmsg_instantly(phone_no=target, message=message, wait_time=12, tab_close=True, close_time=3)
            return {"ok": True, "recipient": target, "message": message}
        return {
            "ok": False,
            "error": "Provide full international phone number starting with '+' (e.g. +919876543210) for WhatsApp Web.",
        }
    except Exception as exc:
        return {"ok": False, "error": f"WhatsApp Web delivery failed: {exc}"}
