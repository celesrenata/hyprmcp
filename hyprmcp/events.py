"""Event-driven waiting built on Hyprland's .socket2.sock.

Instead of screenshot-polling or sleeping, an agent can block until a real
compositor event happens: a window opens/maps/destroys, focus changes, a
workspace switches. One shared :class:`EventWatcher` feeds a ring buffer of
recent events (inspectable via ``recent_events``) and wakes one-shot waiters
whose predicate matches.

Relevant Hyprland IPC events (see the wiki "IPC" page):
  openwindow, closewindow, movwindow, createworkspace, destroyworkspace,
  activedesktopchanged, focusedmon, workspace, fullscreen, pin, changefocus,
  openlayer, closelayer, ...
"""

from __future__ import annotations

import collections
import fnmatch
import threading
from dataclasses import dataclass
from typing import Callable

from .ipc import EventWatcher, HyprMCPError

_ring: collections.deque = collections.deque(maxlen=200)
_ring_lock = threading.Lock()

_waiters: list = []
_waiters_lock = threading.Lock()

_watcher: EventWatcher | None = None
_watcher_lock = threading.Lock()


class WaitError(HyprMCPError):
    code = "E_WAIT"


@dataclass
class _Waiter:
    predicate: Callable[[str, str], bool]
    event: threading.Event
    matched_data: str = ""


def _on_event(event: str, data: str) -> None:
    with _ring_lock:
        _ring.append({"event": event, "data": data})
    with _waiters_lock:
        snapshot = list(_waiters)
    for w in snapshot:
        try:
            if w.predicate(event, data):
                w.matched_data = data
                w.event.set()
        except Exception:
            pass  # a broken predicate must not stall the watcher


def _ensure_watcher() -> EventWatcher:
    global _watcher
    with _watcher_lock:
        if _watcher is None:
            _watcher = EventWatcher(_on_event)
        _watcher.start()
        return _watcher


def wait_for(
    event: str,
    *,
    matches: str | None = None,
    timeout: float = 10.0,
) -> str:
    """Block until an IPC event fires.

    *event*: event name, optionally a glob (e.g. "workspace*", "openwindow").
    *matches*: optional glob/substring the event data payload must satisfy
      (e.g. a window address, workspace name, monitor name).
    Returns the data payload of the first matching event.
    """
    _ensure_watcher()

    def pred(ev: str, data: str) -> bool:
        if not fnmatch.fnmatch(ev, event):
            return False
        if matches is None:
            return True
        if "*" in matches or "?" in matches or "[" in matches:
            return fnmatch.fnmatch(data, matches)
        return matches in data

    w = _Waiter(predicate=pred, event=threading.Event())
    with _waiters_lock:
        _waiters.append(w)
    try:
        got = w.event.wait(timeout)
    finally:
        with _waiters_lock:
            if w in _waiters:
                _waiters.remove(w)
    if not got:
        raise WaitError(
            f"Timed out after {timeout}s waiting for event {event!r}"
            + (f" matching {matches!r}" if matches else "")
            + ".",
            hint="Check the event name against the Hyprland IPC docs, or widen the matcher. "
            "recent_events() shows what the compositor has emitted lately.",
        )
    return w.matched_data


def recent_events(limit: int = 20) -> list[dict[str, str]]:
    """Recently seen compositor events, oldest first (bounded ring buffer)."""
    with _ring_lock:
        return list(_ring)[-limit:]