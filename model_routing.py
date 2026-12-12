"""Quota-aware model availability. No network calls, credentials, or tool dispatch."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import json
import math
import os
import re
import time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def configured_gemini_key() -> str:
    if os.getenv("BRAIN_PROVIDER", "auto").strip().lower() == "groq_only":
        return ""
    return os.getenv("GEMINI_API_KEY", "").strip()


def model_list(name: str, defaults: list[str]) -> list[str]:
    """An explicit CSV overrides defaults; an empty value keeps them."""
    raw = os.getenv(name, "").strip()
    values = raw.split(",") if raw else defaults
    return list(dict.fromkeys(value.strip() for value in values if value.strip()))[:12]


def duration_seconds(raw) -> float | None:
    if not isinstance(raw, (str, int, float)):
        return None
    value = str(raw).strip()
    try:
        number = float(value)
        return max(0, number) if math.isfinite(number) else None
    except ValueError:
        pass
    if not re.fullmatch(r"(?:\d+(?:\.\d+)?\s*(?:ms|s|m|h|d)\s*)+", value.lower()):
        return None
    parts = re.findall(r"(\d+(?:\.\d+)?)\s*(ms|s|m|h|d)", value.lower())
    if parts:
        return sum(float(n) * {"ms": .001, "s": 1, "m": 60, "h": 3600, "d": 86400}[unit] for n, unit in parts)
    return None


def _google_daily_reset(now: float) -> float:
    try:
        local = datetime.fromtimestamp(now, ZoneInfo("America/Los_Angeles"))
        midnight = (local + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        return midnight.timestamp() - now + 2
    except ZoneInfoNotFoundError:
        return 86400  # Conservative fallback if the OS has no timezone data.


@dataclass(frozen=True)
class Failure:
    reason: str
    cooldown: float
    provider_wide: bool = False


def classify_failure(provider: str, exc: Exception, now: float | None = None) -> Failure | None:
    now = time.time() if now is None else now
    body = getattr(exc, "response_json", None) or getattr(exc, "body", None)
    text = str(exc) + (" " + json.dumps(body, default=str) if isinstance(body, (dict, list)) else "")
    low = text.lower()
    response = getattr(exc, "response", None)
    code = getattr(exc, "status_code", None) or getattr(exc, "code", None) or getattr(response, "status_code", None)
    headers = getattr(response, "headers", {}) or {}
    try:
        headers = {str(k).lower(): str(v) for k, v in headers.items()}
    except (AttributeError, TypeError):
        headers = {}

    if code == 401 or any(s in low for s in ("401", "api_key_invalid", "invalid api key", "authenticationerror")):
        return Failure("authentication or access denied", 300, provider_wide=True)
    if code == 403 or "403" in low:
        return Failure("model access denied", 300)
    if code == 404 or "404" in low or "not_found" in low:
        return Failure("model unavailable", 3600)

    if code == 429 or any(s in low for s in ("429", "resource_exhausted", "rate limit", "quota", "rate_limit")):
        retry = duration_seconds(headers.get("retry-after"))
        if retry is None and headers.get("retry-after"):
            try:
                stamp = parsedate_to_datetime(headers["retry-after"])
                retry = max(0, stamp.replace(tzinfo=stamp.tzinfo or timezone.utc).timestamp() - now)
            except (ValueError, TypeError, OverflowError):
                pass
        # Google's structured RetryInfo is also present in the SDK error JSON.
        delays = re.findall(r'"retryDelay"\s*:\s*"([^"]+)"', text)
        for raw in delays:
            delay = duration_seconds(raw)
            if delay is not None:
                retry = max(retry or 0, delay)
        match = re.search(r"(?:retry|try again)\s+(?:in|after)\s+((?:\d+(?:\.\d+)?\s*(?:ms|s|m|h|d)\s*)+)", low)
        if match:
            retry = max(retry or 0, duration_seconds(match.group(1)) or 0)

        daily = bool(re.search(r"per[ _-]?day|requests/day|tokens/day|daily|\brpd\b|\btpd\b", low))
        for dimension in ("requests", "tokens"):
            if headers.get(f"x-ratelimit-remaining-{dimension}") == "0":
                delay = duration_seconds(headers.get(f"x-ratelimit-reset-{dimension}"))
                if delay is not None:
                    retry = max(retry or 0, delay)
                daily = daily or dimension == "requests"
        # Some Google daily-quota errors also contain a short generic RetryInfo.
        # It must not cause the exhausted model to be retried every minute.
        if daily and provider == "gemini":
            retry = max(retry or 0, _google_daily_reset(now))
        elif daily and retry is None:
            retry = 86400
        return Failure("daily quota" if daily else "rate limit", max(1, retry if retry is not None else 60))

    if isinstance(exc, (TimeoutError, ConnectionError)) or code in (408, 500, 502, 503, 504) or any(
        s in low for s in ("503", "504", "502", "unavailable", "overloaded", "timed out", "connection error", "connection reset")
    ):
        return Failure("temporary service failure", 30)
    if any(s in low for s in ("tool_use_failed", "tool call validation", "function calling is not supported", "tools are not supported")):
        return Failure("tool response incompatible", 300)
    return None


class ModelHealth:
    """Provider-scoped cooldowns last across commands and expire automatically."""
    def __init__(self):
        self.blocked: dict[tuple[str, str], tuple[float, str]] = {}

    def available(self, provider: str, model: str) -> bool:
        now = time.time()
        return all(self.blocked.get((provider, target), (0, ""))[0] <= now for target in (model, "*"))

    def fail(self, provider: str, model: str, exc: Exception) -> Failure | None:
        failure = classify_failure(provider, exc)
        if failure:
            target = "*" if failure.provider_wide else model
            self.blocked[(provider, target)] = (time.time() + failure.cooldown, failure.reason)
        return failure

    def clear(self):
        self.blocked.clear()
