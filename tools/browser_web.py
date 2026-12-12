"""Browser, Search, Web Scraping & YouTube Automation Tools for J.A.R.V.I.S."""

from __future__ import annotations

import urllib.parse
import webbrowser
from typing import Any

import httpx
from bs4 import BeautifulSoup

from command_runtime import bounded_network, checkpoint, network_call, remaining_timeout


def open_url(url: str) -> dict[str, Any]:
    """Open URL in browser."""
    target = (url or "").strip()
    if not target:
        return {"ok": False, "error": "No URL provided."}
    if not target.startswith(("http://", "https://")):
        target = f"https://{target}"
    opened = webbrowser.open(target)
    return {"ok": bool(opened), "url": target}


def search_google(query: str) -> dict[str, Any]:
    """Search Google in browser."""
    q = (query or "").strip()
    if not q:
        return {"ok": False, "error": "Empty search query."}
    url = f"https://www.google.com/search?q={urllib.parse.quote_plus(q)}"
    opened = webbrowser.open(url)
    return {"ok": bool(opened), "query": q, "url": url}


@bounded_network(8)
def fetch_and_summarize_webpage(url: str, max_chars: int = 6000) -> dict[str, Any]:
    """Fetch clean webpage text."""
    target = (url or "").strip()
    if not target:
        return {"ok": False, "error": "No URL provided."}
    if not target.startswith(("http://", "https://")):
        target = f"https://{target}"

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        )
    }
    try:
        resp = httpx.get(target, headers=headers, follow_redirects=True, timeout=remaining_timeout(5))
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")
        for tag in soup(["script", "style", "noscript", "svg", "nav", "footer"]):
            tag.decompose()
        title = soup.title.string.strip() if soup.title and soup.title.string else target
        lines = [line.strip() for line in soup.get_text(separator="\n").splitlines() if line.strip()]
        clean_text = "\n".join(lines)[:max_chars]
        return {
            "ok": True,
            "url": str(resp.url),
            "title": title,
            "content": clean_text,
        }
    except Exception as exc:
        return {"ok": False, "error": f"Failed to scrape '{target}': {exc}"}


def play_youtube_video(topic: str) -> dict[str, Any]:
    """Play topic on YouTube."""
    q = (topic or "").strip()
    if not q:
        return {"ok": False, "error": "No YouTube search topic specified."}

    try:
        # Avoid pywhatkit's import-time connection probe and unbounded requests.
        import re
        response = network_call(lambda: httpx.get(
            f"https://www.youtube.com/results?search_query={urllib.parse.quote_plus(q)}",
            timeout=remaining_timeout(4), headers={"User-Agent": "Mozilla/5.0"},
            follow_redirects=True), timeout=4)
        response.raise_for_status()
        match = re.search(r'"videoId":"([A-Za-z0-9_-]{11})"', response.text)
        if match:
            checkpoint()
            url = f"https://www.youtube.com/watch?v={match.group(1)}"
            opened = webbrowser.open(url)
            return {"ok": bool(opened), "topic": q, "url": url}
    except Exception:
        pass

    fallback_url = f"https://www.youtube.com/results?search_query={urllib.parse.quote_plus(q)}"
    checkpoint()
    webbrowser.open(fallback_url)
    return {"ok": True, "topic": q, "url": fallback_url, "note": "Opened YouTube search fallback"}
