"""Bounded, multi-account IMAP/SMTP operations. Reading never marks mail as seen."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import email
from email import policy
from email.header import decode_header
from email.message import EmailMessage
from email.utils import getaddresses, parsedate_to_datetime
import imaplib
import smtplib
import ssl

from bs4 import BeautifulSoup
from command_runtime import (CommandCancelled, CommandContext, CommandTimeout, bounded_network,
                             checkpoint, current_context, in_context, remaining_timeout)
from tools.email_accounts import AccountError, MailAccount, load_accounts, select_accounts


def _error(exc):
    if isinstance(exc, AccountError):
        return str(exc)
    if isinstance(exc, (imaplib.IMAP4.error, smtplib.SMTPAuthenticationError)):
        return "Mail sign-in or mailbox access failed. Check the app password/OAuth token and account settings."
    if isinstance(exc, (TimeoutError, OSError)):
        return "Mail server connection failed or timed out. Check the server settings and connection."
    return "The mail operation failed. Check the account settings."


def _quote(value: str) -> str:
    if any(c in value for c in "\r\n\x00"):
        raise AccountError("Mail search and folder names cannot contain line breaks.")
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _deadline(connection):
    checkpoint()
    if getattr(connection, "sock", None):
        connection.sock.settimeout(remaining_timeout(5))


def _auth_string(account):
    return f"user={account.username}\x01auth=Bearer {account.access_token}\x01\x01"


@contextmanager
def _imap(account: MailAccount, folder="INBOX"):
    if not account.configured:
        raise AccountError("Account needs an IMAP server and an app password or OAuth token.")
    checkpoint()
    mail = imaplib.IMAP4_SSL(account.imap_host, account.imap_port,
                            ssl_context=ssl.create_default_context(), timeout=remaining_timeout(5))
    try:
        _deadline(mail)
        if account.auth == "oauth2":
            # On an OAuth error challenge, send an empty response to end auth.
            mail.authenticate("XOAUTH2", lambda challenge: b"" if challenge else _auth_string(account).encode())
        else:
            mail.login(account.username, account.password)
        _deadline(mail)
        status, _ = mail.select(_quote(folder), readonly=True)
        if status != "OK":
            raise AccountError("The requested mailbox is unavailable.")
        yield mail
    finally:
        try:
            mail.logout()
        except Exception:
            try:
                mail.shutdown()
            except Exception:
                pass


@contextmanager
def _smtp(account: MailAccount):
    if not account.configured or not account.smtp_host:
        raise AccountError("Account needs an SMTP server and an app password or OAuth token.")
    checkpoint()
    secure = ssl.create_default_context()
    if account.smtp_security == "ssl":
        server = smtplib.SMTP_SSL(account.smtp_host, account.smtp_port, context=secure, timeout=remaining_timeout(5))
    else:
        server = smtplib.SMTP(account.smtp_host, account.smtp_port, timeout=remaining_timeout(5))
    try:
        _deadline(server)
        server.ehlo()
        if account.smtp_security == "starttls":
            server.starttls(context=secure)
            _deadline(server)
            server.ehlo()
        _deadline(server)
        if account.auth == "oauth2":
            server.auth("XOAUTH2", lambda challenge=None: "" if challenge else _auth_string(account))
        else:
            server.login(account.username, account.password)
        yield server
    finally:
        # A QUIT failure must not turn a successfully accepted send into a
        # failed delivery result that could encourage the user to send twice.
        try:
            server.quit()
        except Exception:
            try:
                server.close()
            except Exception:
                pass


def _decode_hdr(raw):
    pieces = []
    for text, encoding in decode_header(raw or ""):
        if isinstance(text, bytes):
            try:
                text = text.decode(encoding or "utf-8", errors="replace")
            except LookupError:
                text = text.decode("utf-8", errors="replace")
        pieces.append(str(text))
    return "".join(pieces).strip()


def _body(message, limit):
    plain, html = [], []
    for part in message.walk():
        if part.is_multipart() or part.get_content_disposition() == "attachment":
            continue
        kind = part.get_content_type()
        if kind not in ("text/plain", "text/html"):
            continue
        payload = part.get_payload(decode=True) or b""
        try:
            text = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
        except LookupError:
            text = payload.decode("utf-8", errors="replace")
        (plain if kind == "text/plain" else html).append(text)
    text = "\n".join(plain) if plain else BeautifulSoup("\n".join(html), "html.parser").get_text(" ", strip=True)
    return text.strip()[:limit]


def _fetch(mail, uid, account, full=False):
    _deadline(mail)
    status, rows = mail.uid("fetch", uid, "(BODY.PEEK[]<0.65536>)")
    raw = b"".join(row[1] for row in (rows or []) if isinstance(row, tuple) and isinstance(row[1], bytes))
    if status != "OK" or not raw:
        raise AccountError("Could not read this message; it may have moved or been deleted.")
    message = email.message_from_bytes(raw, policy=policy.compat32)
    return {"id": uid.decode() if isinstance(uid, bytes) else str(uid), "account": account.alias,
            "account_email": account.email, "from": _decode_hdr(message.get("From")),
            "to": _decode_hdr(message.get("To")), "subject": _decode_hdr(message.get("Subject")) or "(no subject)",
            "date": _decode_hdr(message.get("Date")), "body" if full else "preview": _body(message, 8000 if full else 450),
            "download_limited": len(raw) >= 65536}


def _read_account(account, query, limit, folder):
    try:
        with _imap(account, folder) as mail:
            _deadline(mail)
            if query is None:
                status, data = mail.uid("search", None, "UNSEEN")
            else:
                status, data = mail.uid("search", None if query.isascii() else "UTF-8", "TEXT", _quote(query).encode("utf-8"))
            if status != "OK":
                raise AccountError("The mail server could not complete the search.")
            ids = data[0].split() if data and data[0] else []
            items, failures = [], 0
            for uid in reversed(ids[-limit:]):
                try:
                    items.append(_fetch(mail, uid, account))
                except AccountError:
                    failures += 1
            return {"ok": True, "account": account.alias, "count": len(ids), "emails": items, "messages_unavailable": failures}
    except (CommandCancelled, CommandTimeout):
        raise
    except Exception as exc:
        return {"ok": False, "account": account.alias, "error": _error(exc), "emails": []}


def _fanout(accounts, fn):
    context = CommandContext(7.5, parent=current_context())
    with ThreadPoolExecutor(max_workers=min(4, len(accounts)), thread_name_prefix="JarvisMail") as pool:
        futures = [pool.submit(in_context, context, fn, account) for account in accounts]
        results = []
        for account, future in zip(accounts, futures):
            try:
                results.append(future.result())
            except CommandCancelled:
                raise
            except CommandTimeout:
                checkpoint()  # Parent cancellation/deadline still stops the command.
                results.append({"ok": False, "account": account.alias, "error": "Account connection timed out.", "emails": []})
        return results


def _date_key(item):
    try:
        return parsedate_to_datetime(item["date"]).timestamp()
    except (ValueError, TypeError, OverflowError):
        return 0


def _read(account, query, limit, folder):
    try:
        accounts = select_accounts(account)
        limit = max(1, min(15, int(limit)))
        _quote(folder)
        if query is not None:
            query = query.strip()
            if not query:
                raise AccountError("Provide a search query.")
            _quote(query)
        results = _fanout(accounts, lambda a: _read_account(a, query, limit, folder))
        items = sorted([item for result in results for item in result.get("emails", [])], key=_date_key, reverse=True)[:limit]
        success = sum(bool(result["ok"]) for result in results)
        return {"ok": success > 0, "configured": True, "partial": success < len(accounts) or any(r.get("messages_unavailable") for r in results),
                "accounts": [{k: v for k, v in result.items() if k != "emails"} for result in results],
                "unread_count" if query is None else "match_count": sum(result.get("count", 0) for result in results),
                "emails" if query is None else "matches": items}
    except (CommandCancelled, CommandTimeout):
        raise
    except Exception as exc:
        return {"ok": False, "configured": False, "error": _error(exc)}


def list_email_accounts() -> dict:
    """List mail account aliases."""
    try:
        return {"ok": True, "accounts": [account.public() for account in load_accounts()]}
    except AccountError as exc:
        return {"ok": False, "error": str(exc)}


@bounded_network(8)
def read_unread_emails(limit: int = 5, folder: str = "INBOX", account: str = "all") -> dict:
    """Read unread mail by account or all."""
    return _read(account, None, limit, folder)


@bounded_network(8)
def search_emails(query: str, limit: int = 5, folder: str = "INBOX", account: str = "all") -> dict:
    """Search mail by account or all."""
    return _read(account, query, limit, folder)


@bounded_network(8)
def read_email(message_id: str, account: str, folder: str = "INBOX") -> dict:
    """Read mail using its UID and account."""
    try:
        accounts = select_accounts(account)
        if len(accounts) != 1 or not message_id.isdigit():
            raise AccountError("Choose one account and a message UID from the unread/search results.")
        with _imap(accounts[0], folder) as mail:
            return {"ok": True, "email": _fetch(mail, message_id, accounts[0], full=True)}
    except (CommandCancelled, CommandTimeout):
        raise
    except Exception as exc:
        return {"ok": False, "error": _error(exc)}


def _check_account(account):
    result = {"account": account.alias, "imap": False, "smtp": False}
    for kind, connect in (("imap", _imap), ("smtp", _smtp)):
        try:
            with connect(account):
                result[kind] = True
        except (CommandCancelled, CommandTimeout):
            raise
        except Exception as exc:
            result[f"{kind}_error"] = _error(exc)
    result["ok"] = result["imap"] and result["smtp"]
    return result


@bounded_network(8)
def check_email_connections(account: str = "all") -> dict:
    """Test mail sign-in; sends no message."""
    try:
        results = _fanout(select_accounts(account), _check_account)
        return {"ok": all(result["ok"] for result in results), "accounts": results}
    except (CommandCancelled, CommandTimeout):
        raise
    except Exception as exc:
        return {"ok": False, "error": _error(exc)}


def _prepare_email(to, subject, body, account):
    sender = select_accounts(account, sending=True)[0]
    if not sender.configured or not sender.smtp_host:
        raise AccountError("The sending account needs SMTP credentials.")
    if any(c in to + subject for c in "\r\n\x00"):
        raise AccountError("Recipient and subject must not contain line breaks.")
    recipients = [address for _, address in getaddresses([to])]
    if not recipients or any("@" not in address or any(c.isspace() for c in address) for address in recipients):
        raise AccountError("Provide a valid recipient email address.")
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = sender.email, to.strip(), subject.strip()
    msg.set_content(body or "")
    return sender, msg, recipients


def validate_email_send(to: str, subject: str, body: str, account: str = "") -> dict:
    """Resolve the sender before asking for confirmation; performs no network I/O."""
    try:
        sender, _, _ = _prepare_email(to, subject, body, account)
        return {"ok": True, "account": sender.alias}
    except Exception as exc:
        return {"ok": False, "error": _error(exc)}


def send_email(to: str, subject: str, body: str, account: str = "") -> dict:
    """Send mail from one account (confirm)."""
    attempted = False
    try:
        sender, msg, recipients = _prepare_email(to, subject, body, account)
        with _smtp(sender) as server:
            _deadline(server)  # Last cancellation check before the external action.
            attempted = True
            refused = server.send_message(msg, from_addr=sender.email, to_addrs=recipients)
            if refused:
                return {"ok": False, "account": sender.alias, "delivery_status": "partial",
                        "accepted": [address for address in recipients if address not in refused],
                        "rejected": list(refused), "error": "Some recipients were rejected. Do not resend to accepted recipients."}
        return {"ok": True, "account": sender.alias, "from": sender.email, "to": to,
                "subject": subject, "delivery_status": "accepted_by_server"}
    except (CommandCancelled, CommandTimeout):
        raise
    except Exception as exc:
        return {"ok": False, "delivery_uncertain": attempted,
                "error": "Delivery could not be confirmed. Check Sent mail before retrying." if attempted else _error(exc)}
