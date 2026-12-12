"""Resolve mail accounts locally. Credential fields never appear in tool results."""
from dataclasses import dataclass, field
import json
import os
from urllib.parse import urlsplit


class AccountError(ValueError):
    pass


@dataclass(frozen=True)
class MailAccount:
    alias: str
    email: str
    username: str
    imap_host: str
    imap_port: int
    smtp_host: str
    smtp_port: int
    smtp_security: str
    auth: str
    password: str = field(repr=False)
    access_token: str = field(repr=False)

    @property
    def configured(self):
        return bool(self.imap_host and (self.access_token if self.auth == "oauth2" else self.password))

    def public(self):
        return {"account": self.alias, "email": self.email, "auth": self.auth,
                "configured": self.configured, "sending_configured": self.configured and bool(self.smtp_host)}


def _server(value, fallback, default_port):
    raw = str(value or "").strip()
    if not raw:
        return fallback, default_port
    parsed = urlsplit(raw if "://" in raw else "//" + raw)
    # Older configurations sometimes contain a Gmail web inbox URL.
    if parsed.scheme in ("http", "https"):
        if fallback and parsed.hostname in ("mail.google.com", "gmail.com", "accounts.google.com"):
            return fallback, default_port
        raise AccountError("Use IMAP/SMTP server names, not webmail URLs.")
    if not parsed.hostname or parsed.username or parsed.password or parsed.path not in ("", "/"):
        raise AccountError("Invalid mail server configuration.")
    return parsed.hostname, parsed.port or default_port


def load_accounts() -> list[MailAccount]:
    raw = os.getenv("EMAIL_ACCOUNTS", "").strip()
    try:
        rows = json.loads(raw) if raw else []
    except (TypeError, ValueError):
        raise AccountError("EMAIL_ACCOUNTS must be a JSON list of account objects.") from None
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise AccountError("EMAIL_ACCOUNTS must be a JSON list of account objects.")
    legacy = os.getenv("EMAIL_ADDRESS", "").strip()
    if legacy and not any(str(row.get("email", "")).casefold() == legacy.casefold() for row in rows):
        rows.insert(0, {"alias": "default", "email": legacy, "password": os.getenv("EMAIL_PASSWORD", ""),
                       "imap_server": os.getenv("EMAIL_IMAP_HOST", ""), "imap_port": os.getenv("EMAIL_IMAP_PORT", "993"),
                       "smtp_server": os.getenv("EMAIL_SMTP_HOST", ""), "smtp_port": os.getenv("EMAIL_SMTP_PORT", "465")})
    if len(rows) > 10:
        raise AccountError("Configure at most 10 mail accounts.")
    result, seen_aliases, seen_emails = [], set(), set()
    for i, row in enumerate(rows):
        address = str(row.get("email", "")).strip()
        alias = str(row.get("alias") or row.get("name") or f"account{i + 1}").strip()
        if "@" not in address or any(c in address for c in "\r\n\x00"):
            raise AccountError(f"Account {i + 1} needs a valid email address.")
        if alias.casefold() in ("all", "all accounts") or alias.casefold() in seen_aliases or address.casefold() in seen_emails:
            raise AccountError("Use unique account aliases and email addresses; 'all' is reserved.")
        seen_aliases.add(alias.casefold())
        seen_emails.add(address.casefold())
        gmail = address.rsplit("@", 1)[-1].lower() in ("gmail.com", "googlemail.com")
        try:
            imap_host, imap_port = _server(row.get("imap_host") or row.get("imap_server"), "imap.gmail.com" if gmail else "", 993)
            smtp_host, smtp_port = _server(row.get("smtp_host") or row.get("smtp_server"), "smtp.gmail.com" if gmail else "", 465)
            imap_port = int(row.get("imap_port") or imap_port)
            smtp_port = int(row.get("smtp_port") or smtp_port)
            if not 1 <= imap_port <= 65535 or not 1 <= smtp_port <= 65535:
                raise ValueError()
        except (TypeError, ValueError):
            raise AccountError(f"Check the IMAP/SMTP servers and ports for account {i + 1}.") from None
        password = os.getenv(str(row["password_env"]), "") if row.get("password_env") else str(row.get("password") or "")
        token = os.getenv(str(row["access_token_env"]), "") if row.get("access_token_env") else str(row.get("access_token") or "")
        auth = str(row.get("auth") or ("oauth2" if token else "password")).lower()
        security = str(row.get("smtp_security") or ("ssl" if smtp_port == 465 else "starttls")).lower()
        if auth not in ("password", "oauth2") or security not in ("ssl", "starttls"):
            raise AccountError("Mail authentication must be password/oauth2; SMTP security must be ssl/starttls.")
        result.append(MailAccount(alias, address, str(row.get("username") or address), imap_host, imap_port,
                                  smtp_host, smtp_port, security, auth, password.strip(), token.strip()))
    return result


def select_accounts(account: str = "all", sending: bool = False) -> list[MailAccount]:
    accounts = load_accounts()
    if not accounts:
        raise AccountError("No mail accounts configured. Add EMAIL_ACCOUNTS or EMAIL_ADDRESS and EMAIL_PASSWORD to .env.")
    selected = str(account or "").strip().casefold()
    if not selected and sending:
        selected = (os.getenv("DEFAULT_EMAIL_ACCOUNT", "") or os.getenv("EMAIL_ADDRESS", "")).strip().casefold()
        if not selected and len(accounts) == 1:
            return accounts
        if not selected:
            raise AccountError("Choose a sending account: " + ", ".join(a.alias for a in accounts))
    if selected in ("", "all", "all accounts"):
        if sending:
            raise AccountError("Choose one sending account; sending from all accounts is not supported.")
        return accounts
    matches = [a for a in accounts if selected in (a.alias.casefold(), a.email.casefold())]
    if len(matches) != 1:
        raise AccountError("Account not found or ambiguous. Available accounts: " + ", ".join(a.alias for a in accounts))
    return matches
