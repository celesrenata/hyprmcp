"""Hyprland IPC plumbing: instance discovery, hyprctl invocation, event socket.

All functions here are synchronous and side-effect free except where noted.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# --------------------------------------------------------------------------
# Errors
# --------------------------------------------------------------------------


class HyprMCPError(Exception):
    """Base error carrying a machine-readable code and a human hint."""

    code = "E_GENERIC"

    def __init__(self, message: str, hint: str = "", code: str | None = None):
        super().__init__(message)
        self.message = message
        self.hint = hint
        if code:
            self.code = code

    def to_dict(self) -> dict[str, str]:
        return {"code": self.code, "message": self.message, "hint": self.hint}


class NoInstanceError(HyprMCPError):
    code = "E_NO_INSTANCE"


class HyprctlError(HyprMCPError):
    code = "E_HYPRCTL"

    def __init__(self, message: str, hint: str = "", stderr: str = "", code: str | None = None):
        super().__init__(message, hint, code)
        self.stderr = stderr


class ReadOnlyError(HyprMCPError):
    code = "E_READ_ONLY"


class DispatchDeniedError(HyprMCPError):
    code = "E_DISPATCH_DENIED"


# --------------------------------------------------------------------------
# Instance discovery
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Instance:
    signature: str
    source: str  # "env" | "runtime-dir" | "hyprctl-instances"
    runtime_dir: Path | None = None

    @property
    def socket(self) -> Path | None:
        if self.runtime_dir is None:
            return None
        return self.runtime_dir / ".socket.sock"

    @property
    def event_socket(self) -> Path | None:
        if self.runtime_dir is None:
            return None
        return self.runtime_dir / ".socket2.sock"


class InstanceRegistry:
    """Finds the live Hyprland instance.

    Order of preference:
      1. ``HYPRLAND_INSTANCE_SIGNATURE`` env var -- but only if its runtime dir
         actually holds a live socket. A stale signature (common after the MCP
         server outlives a compositor restart, or when the MCP client was
         launched from a login shell of an older session) is rejected.
      2. Scanning ``$XDG_RUNTIME_DIR/hypr/*`` for the newest directory holding
         both a ``hyprland.lock`` and a connectable ``.socket.sock``.
      3. ``hyprctl instances`` parsing.
    """

    def __init__(self) -> None:
        self._cached: Instance | None = None
        self._cached_at: float = 0.0
        self._lock = threading.Lock()

    def get(self, force: bool = False) -> Instance:
        with self._lock:
            if not force and self._cached and time.monotonic() - self._cached_at < 5.0:
                return self._cached
            inst = self._discover()
            if inst is None:
                raise NoInstanceError(
                    "No live Hyprland instance found.",
                    hint=(
                        "HYPRLAND_INSTANCE_SIGNATURE is unset or stale and no "
                        "runtime dir under $XDG_RUNTIME_DIR/hypr has a live socket. "
                        "Run the MCP client from inside a Hyprland session, or set "
                        "HYPRLAND_INSTANCE_SIGNATURE explicitly."
                    ),
                )
            self._cached = inst
            self._cached_at = time.monotonic()
            return inst

    def _discover(self) -> Instance | None:
        env_sig = os.environ.get("HYPRLAND_INSTANCE_SIGNATURE")
        if env_sig:
            inst = self._instance_for(env_sig, source="env")
            if inst is not None:
                return inst
        for inst in self._scan_runtime_dirs():
            return inst
        inst = self._via_hyprctl_instances()
        if inst is not None:
            return inst
        # Env var pointed somewhere dead but a hyprctl instances entry matched:
        # nothing more we can do; caller gets NoInstanceError.
        return None

    def _instance_for(self, signature: str, source: str) -> Instance | None:
        runtime_dir = self._runtime_dir_for(signature)
        if runtime_dir is None or not self._socket_alive(runtime_dir / ".socket.sock"):
            return None
        return Instance(signature, source, runtime_dir)

    def _runtime_dir_for(self, signature: str) -> Path | None:
        xdg = os.environ.get("XDG_RUNTIME_DIR")
        if xdg:
            candidate = Path(xdg) / "hypr" / signature
            if candidate.is_dir():
                return candidate
        # Fall back to scanning; signature dirs may live elsewhere.
        base = Path("/run/user")
        if base.is_dir():
            for uid_dir in base.iterdir():
                candidate = uid_dir / "hypr" / signature
                if candidate.is_dir():
                    return candidate
        return None

    def _scan_runtime_dirs(self):
        xdg = os.environ.get("XDG_RUNTIME_DIR")
        if not xdg:
            return
        hypr_root = Path(xdg) / "hypr"
        if not hypr_root.is_dir():
            return
        best: tuple[float, Instance] | None = None
        for entry in hypr_root.iterdir():
            if not entry.is_dir():
                continue
            sig = entry.name
            lock = entry / "hyprland.lock"
            sock = entry / ".socket.sock"
            if not sock.exists():
                continue
            try:
                mtime = lock.stat().st_mtime if lock.exists() else entry.stat().st_mtime
            except OSError:
                continue
            if not self._socket_alive(sock):
                continue
            cand = (mtime, Instance(sig, "runtime-dir", entry))
            if best is None or cand[0] > best[0]:
                best = cand
        if best:
            yield best[1]

    def _via_hyprctl_instances(self) -> Instance | None:
        try:
            result = subprocess.run(
                ["hyprctl", "instances", "-j"],
                capture_output=True,
                text=True,
                timeout=3,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if result.returncode != 0:
            return None
        try:
            data = json.loads(result.stdout)
        except json.JSONDecodeError:
            return None
        # `hyprctl instances -j` returns a list of {instance, time, pid, ...}.
        entries = data if isinstance(data, list) else []
        best: tuple[float, Instance] | None = None
        for info in entries:
            if not isinstance(info, dict):
                continue
            sig = info.get("instance")
            if not sig:
                continue
            runtime_dir = self._runtime_dir_for(sig)
            if runtime_dir is None:
                continue
            if not self._socket_alive(runtime_dir / ".socket.sock"):
                continue
            mtime = float(info.get("time", 0))
            cand = (mtime, Instance(sig, "hyprctl-instances", runtime_dir))
            if best is None or cand[0] > best[0]:
                best = cand
        return best[1] if best else None

    @staticmethod
    def _socket_alive(sock: Path) -> bool:
        try:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(0.5)
            s.connect(str(sock))
            s.close()
            return True
        except OSError:
            return False


registry = InstanceRegistry()

# --------------------------------------------------------------------------
# hyprctl invocation
# --------------------------------------------------------------------------


def hyprctl(
    *args: str,
    json_output: bool = False,
    timeout: float = 10.0,
    use_instance: bool = True,
) -> str:
    """Run hyprctl and return stdout. Raises HyprctlError on failure.

    When *use_instance* is set and the discovered instance differs from the
    ambient ``HYPRLAND_INSTANCE_SIGNATURE``, ``-i <sig>`` is prepended so the
    command always targets the live compositor even with a stale env var.
    """
    inst = registry.get() if use_instance else None
    cmd = ["hyprctl"]
    if inst is not None and inst.signature != os.environ.get("HYPRLAND_INSTANCE_SIGNATURE"):
        cmd += ["-i", inst.signature]
    if json_output:
        cmd.append("-j")
    # Never double-pass -j: callers sometimes include it in args.
    args = [a for a in args if a != "-j"]
    cmd += list(args)

    env = os.environ.copy()
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
        )
    except FileNotFoundError:
        raise HyprctlError(
            "hyprctl binary not found.",
            hint="Install hyprland or ensure hyprctl is on PATH.",
            code="E_NO_HYPRCTL",
        )
    except subprocess.TimeoutExpired:
        raise HyprctlError(
            f"hyprctl timed out after {timeout}s: {' '.join(cmd)}",
            hint="The compositor may be hung.",
            code="E_TIMEOUT",
        )
    if result.returncode != 0:
        # Compositor errors often land on stdout, not stderr.
        detail = (result.stderr or result.stdout).strip()
        raise HyprctlError(
            f"hyprctl failed ({' '.join(cmd)}): {detail or 'exit ' + str(result.returncode)}",
            hint=detail,
            stderr=detail,
        )
    return result.stdout


def hyprctl_json(*args: str, timeout: float = 10.0) -> Any:
    """Run ``hyprctl -j ...`` and parse the JSON output."""
    out = hyprctl(*args, json_output=True, timeout=timeout)
    if not out.strip():
        return None
    try:
        return json.loads(out)
    except json.JSONDecodeError as e:
        raise HyprctlError(
            f"hyprctl returned unparseable JSON for: {' '.join(args)}",
            hint=str(e),
            code="E_BAD_JSON",
        )


def dispatch(*argv: str, timeout: float = 10.0) -> str:
    """Dispatch a raw command line to Hyprland, e.g. dispatch('workspace', '2').

    Each element of *argv* becomes one hyprctl argv entry, so multi-word
    dispatchers like ``move toworkspace 3`` or ``exec [class], cmd`` work
    correctly (the old server passed them as a single string and broke).
    """
    return hyprctl("dispatch", *argv, timeout=timeout)


# --------------------------------------------------------------------------
# Event socket subscription (background thread)
# --------------------------------------------------------------------------

EventHandler = "Callable[[str, str], None]"  # (event, data)


class EventWatcher:
    """Keeps a connection to Hyprland's .socket2.sock and invokes callbacks.

    Reconnects automatically. Only started on demand (first wait_for call) so
    idle servers pay nothing.
    """

    def __init__(self, on_event):
        self._on_event = on_event
        self._sock: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._lock = threading.Lock()

    def start(self) -> None:
        with self._lock:
            if self._thread and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(target=self._run, daemon=True, name="hypr-events")
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        sock = self._sock
        if sock:
            try:
                sock.close()
            except OSError:
                pass

    def _run(self) -> None:
        backoff = 1.0
        while not self._stop.is_set():
            inst = None
            try:
                inst = registry.get()
            except HyprMCPError:
                pass
            if inst is None or inst.event_socket is None or not inst.event_socket.exists():
                if self._sleep_backoff(backoff):
                    return
                backoff = min(backoff * 2, 10.0)
                continue
            try:
                sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                sock.settimeout(1.0)
                sock.connect(str(inst.event_socket))
                self._sock = sock
                backoff = 1.0
                buf = b""
                while not self._stop.is_set():
                    try:
                        chunk = sock.recv(65536)
                    except socket.timeout:
                        continue
                    except OSError:
                        break
                    if not chunk:
                        break
                    buf += chunk
                    while b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        line = line.decode("utf-8", "replace").strip()
                        if not line or ">>" not in line:
                            continue
                        event, _, data = line.partition(">>")
                        try:
                            self._on_event(event, data)
                        except Exception:
                            pass  # a bad callback must not kill the watcher
            except OSError:
                pass
            finally:
                if self._sock:
                    try:
                        self._sock.close()
                    except OSError:
                        pass
                    self._sock = None
            if self._sleep_backoff(backoff):
                return
            backoff = min(backoff * 2, 10.0)

    def _sleep_backoff(self, seconds: float) -> bool:
        """Sleep in small increments; True if we should stop."""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if self._stop.is_set():
                return True
            time.sleep(0.1)
        return self._stop.is_set()