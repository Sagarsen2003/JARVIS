"""Shared command deadlines, cancellation, and a bounded serial execution queue."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import wraps
import logging
import os
import queue
import threading
import time
from typing import Any, Callable
from task_profiles import TaskProfile, select_task_profile, setting


class CommandCancelled(Exception):
    pass


class CommandTimeout(TimeoutError):
    pass


def setting_seconds(name: str, default: float) -> float:
    try:
        return max(0.1, float(os.getenv(name, str(default))))
    except ValueError:
        return default


@dataclass
class CommandContext:
    timeout: float = 20.0
    submitted_at: float = field(default_factory=time.perf_counter)
    cancelled: threading.Event = field(default_factory=threading.Event)
    parent: CommandContext | None = None
    started_at: float | None = None
    profile: TaskProfile | None = None

    def remaining(self, maximum: float | None = None) -> float:
        if self.cancelled.is_set():
            raise CommandCancelled("Command cancelled")
        origin = self.started_at if self.started_at is not None else self.submitted_at
        left = self.timeout - (time.perf_counter() - origin)
        if self.parent is not None:
            left = min(left, self.parent.remaining())
        if left <= 0:
            raise CommandTimeout("Command deadline exceeded")
        return min(left, maximum) if maximum is not None else left


_CURRENT: ContextVar[CommandContext | None] = ContextVar("jarvis_command", default=None)


def current_context() -> CommandContext | None:
    return _CURRENT.get()


@contextmanager
def command_scope(context: CommandContext | None):
    token = _CURRENT.set(context)
    try:
        yield
    finally:
        _CURRENT.reset(token)


def checkpoint() -> None:
    context = current_context()
    if context:
        context.remaining()


def remaining_timeout(maximum: float) -> float:
    context = current_context()
    return context.remaining(maximum) if context else maximum


def in_context(context: CommandContext | None, fn: Callable, *args, **kwargs):
    with command_scope(context):
        checkpoint()
        return fn(*args, **kwargs)


def network_call(fn: Callable, *args, timeout: float = 8.0, **kwargs):
    """Bound a network wait. Workers may only perform I/O, never dispatch tools.

    SDK socket timeouts must also be set, to clean up a cancelled request's
    background connection. A late response is discarded and cannot run tools.
    """
    context = current_context()
    deadline = time.perf_counter() + remaining_timeout(timeout)
    result: queue.Queue = queue.Queue(maxsize=1)

    def request():
        try:
            value = in_context(context, fn, *args, **kwargs)
            if time.perf_counter() >= deadline or (context and context.cancelled.is_set()):
                # A streamed HTTP response may arrive after its caller cancelled.
                close = getattr(value, "close", None)
                if callable(close):
                    close()
                return
            result.put((True, value))
        except Exception as exc:
            result.put((False, exc))

    threading.Thread(target=request, daemon=True, name="JarvisNetwork").start()
    while True:
        checkpoint()
        left = deadline - time.perf_counter()
        if left <= 0:
            raise TimeoutError("Network request timed out")
        try:
            ok, value = result.get(timeout=min(0.05, left))
        except queue.Empty:
            continue
        checkpoint()
        if ok:
            return value
        raise value


def bounded_network(timeout: float = 8.0):
    """For read-only network tools; preserves signatures for tool schemas."""
    def decorate(fn):
        @wraps(fn)
        def wrapped(*args, **kwargs):
            return network_call(fn, *args, timeout=timeout, **kwargs)
        return wrapped
    return decorate


class CommandQueue:
    """Serialize desktop actions; submission and speech playback never hold it."""

    def __init__(self, execute: Callable, capacity: int = 3):
        self.execute = execute
        self.pending: queue.Queue = queue.Queue(maxsize=capacity)
        self.active: CommandContext | None = None
        self._lock = threading.Lock()
        self._closed = threading.Event()
        self._worker = threading.Thread(target=self._run, daemon=True, name="JarvisCommands")
        self._worker.start()

    def submit(self, text: str, metrics: dict | None = None) -> bool:
        with self._lock:
            if self._closed.is_set():
                return False
            profile = select_task_profile(text)
            context = CommandContext(profile.timeout, profile=profile)
            try:
                self.pending.put_nowait((text, metrics or {}, context))
                return True
            except queue.Full:
                return False

    def cancel(self) -> None:
        with self._lock:
            if self.active:
                self.active.cancelled.set()
            while True:
                try:
                    _, _, context = self.pending.get_nowait()
                    context.cancelled.set()
                    self.pending.task_done()
                except queue.Empty:
                    break

    def _run(self) -> None:
        while not self._closed.is_set():
            # Dequeue and register atomically with respect to cancel().
            with self._lock:
                try:
                    text, metrics, context = self.pending.get_nowait()
                except queue.Empty:
                    context = None
                if context:
                    self.active = context
                    wait = time.perf_counter() - context.submitted_at
                    if wait > setting("JARVIS_QUEUE_MAX_WAIT_SECONDS", 300, 1, 1800):
                        context.cancelled.set()
                    context.started_at = time.perf_counter()
            if context is None:
                self._closed.wait(0.02)
                continue
            try:
                with command_scope(context):
                    self.execute(text, metrics, context)
            except Exception:
                logging.getLogger("jarvis.commands").exception("Command worker failed")
            finally:
                with self._lock:
                    self.active = None
                self.pending.task_done()

    def close(self) -> None:
        self._closed.set()
        self.cancel()
        self._worker.join(timeout=1.0)
