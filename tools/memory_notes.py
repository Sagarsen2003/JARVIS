"""Clipboard & Persistent SQLite Long-Term Memory Database for J.A.R.V.I.S."""

from __future__ import annotations

from contextlib import contextmanager
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Iterator, Optional

import pyperclip

_DB_LOCK = threading.Lock()


def _db_path() -> Path:
    raw = os.getenv("JARVIS_DB_PATH", "jarvis_memory.db").strip() or "jarvis_memory.db"
    return Path(raw).expanduser().resolve()


@contextmanager
def _connect() -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(str(_db_path()), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        with conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS facts (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    category TEXT NOT NULL DEFAULT 'general',
                    updated_at REAL NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS notes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL,
                    content TEXT NOT NULL,
                    created_at REAL NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS conversation_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    created_at REAL NOT NULL
                )
                """
            )
        yield conn
        conn.commit()
    finally:
        conn.close()


def clipboard_control(action: str, text: Optional[str] = None) -> dict[str, Any]:
    """Read or write clipboard."""
    act = (action or "read").strip().lower()
    try:
        if act == "read":
            val = pyperclip.paste()
            return {"ok": True, "text": val[:6000]}
        if act == "write":
            pyperclip.copy(text or "")
            return {"ok": True, "characters": len(text or "")}
        return {"ok": False, "error": "Clipboard action must be 'read' or 'write'."}
    except Exception as exc:
        return {"ok": False, "error": f"Clipboard operation failed: {exc}"}


def remember_fact(key: str, value: str, category: str = "general") -> dict[str, Any]:
    """Save persistent fact."""
    k = (key or "").strip().lower()
    v = (value or "").strip()
    if not k or not v:
        return {"ok": False, "error": "Both key and value are required."}
    with _DB_LOCK:
        with _connect() as conn:
            conn.execute(
                """
                INSERT INTO facts (key, value, category, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    category = excluded.category,
                    updated_at = excluded.updated_at
                """,
                (k, v, category.strip() or "general", time.time()),
            )
    return {"ok": True, "key": k, "value": v, "category": category}


def recall_facts(query: Optional[str] = None, limit: int = 15) -> dict[str, Any]:
    """Query saved facts."""
    with _DB_LOCK:
        with _connect() as conn:
            if query and query.strip():
                like = f"%{query.strip()}%"
                rows = conn.execute(
                    "SELECT key, value, category, updated_at FROM facts "
                    "WHERE key LIKE ? OR value LIKE ? OR category LIKE ? "
                    "ORDER BY updated_at DESC LIMIT ?",
                    (like, like, like, int(limit)),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT key, value, category, updated_at FROM facts ORDER BY updated_at DESC LIMIT ?",
                    (int(limit),),
                ).fetchall()
    return {"ok": True, "facts": [dict(r) for r in rows]}


def forget_fact(key: str) -> dict[str, Any]:
    """Delete saved fact."""
    k = (key or "").strip().lower()
    with _DB_LOCK:
        with _connect() as conn:
            cur = conn.execute("DELETE FROM facts WHERE key = ?", (k,))
    return {"ok": cur.rowcount > 0, "key": k}


def save_note(title: str, content: str) -> dict[str, Any]:
    """Save note in SQLite."""
    t = (title or "Quick Note").strip()
    c = (content or "").strip()
    if not c:
        return {"ok": False, "error": "Note content cannot be empty."}
    with _DB_LOCK:
        with _connect() as conn:
            cur = conn.execute(
                "INSERT INTO notes (title, content, created_at) VALUES (?, ?, ?)",
                (t, c, time.time()),
            )
            note_id = cur.lastrowid
    return {"ok": True, "id": note_id, "title": t}


def list_notes(limit: int = 10) -> dict[str, Any]:
    """List recent saved notes."""
    with _DB_LOCK:
        with _connect() as conn:
            rows = conn.execute(
                "SELECT id, title, content, created_at FROM notes ORDER BY created_at DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
    return {"ok": True, "notes": [dict(r) for r in rows]}


def log_conversation_turn(role: str, content: str) -> None:
    """Persist conversation messages across restarts."""
    if not content:
        return
    with _DB_LOCK:
        with _connect() as conn:
            conn.execute(
                "INSERT INTO conversation_log (role, content, created_at) VALUES (?, ?, ?)",
                (role, content[:4000], time.time()),
            )


def get_recent_conversation(limit: int = 10) -> list[dict[str, str]]:
    """Fetch the most recent persisted turns in chronological order."""
    with _DB_LOCK:
        with _connect() as conn:
            rows = conn.execute(
                "SELECT role, content FROM conversation_log ORDER BY id DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
    return [{"role": r["role"], "content": r["content"]} for r in reversed(rows)]
