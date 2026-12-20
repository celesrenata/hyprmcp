"""Hyprland dispatch translation layer.

Hyprland 0.55+ (Lua config) changed ``hyprctl dispatch`` to expect a Lua
expression instead of the legacy ``dispatcher args`` string form. This module
translates a small, typed set of agent-friendly operations into the correct
``hl.dsp.*`` Lua call, and passes through raw Lua for power users.

Two modes, auto-detected from the compositor version:

- **lua** (0.55+): ``hyprctl dispatch 'hl.dsp.focus({ workspace = "2" })'``
- **legacy** (<0.55): ``hyprctl dispatch workspace 2`` (space-separated argv)

The typed operations below are the recommended surface; ``hypr_dispatch``
exposes the raw escape hatch for anything not covered.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

from .ipc import HyprMCPError, dispatch, hyprctl, hyprctl_json


class DispatchTranslationError(HyprMCPError):
    code = "E_DISPATCH"


# ---------------------------------------------------------------------------
# Version / mode detection
# ---------------------------------------------------------------------------


def _parse_version(v: str) -> tuple[int, int, int]:
    m = re.match(r"(\d+)\.(\d+)(?:\.(\d+))?", v or "0")
    if not m:
        return (0, 0, 0)
    return (int(m.group(1)), int(m.group(2)), int(m.group(3) or 0))


@dataclass
class CompositorInfo:
    version: str
    uses_lua_dispatch: bool  # True for 0.55+


_cached_info: CompositorInfo | None = None


def compositor_info(force: bool = False) -> CompositorInfo:
    global _cached_info
    if _cached_info is not None and not force:
        return _cached_info
    try:
        ver = hyprctl_json("version") or {}
        version = str(ver.get("version", "0"))
    except HyprMCPError:
        version = "0"
    uses_lua = _parse_version(version) >= (0, 55, 0)
    _cached_info = CompositorInfo(version=version, uses_lua_dispatch=uses_lua)
    return _cached_info


# ---------------------------------------------------------------------------
# Lua literal encoding
# ---------------------------------------------------------------------------


def lua_str(s: str) -> str:
    """Encode a Python string as a Lua single-quoted string literal."""
    # Use JSON-ish escaping that Lua understands: \", \\, \n, \r, \t
    out = json.dumps(s, ensure_ascii=False)
    # JSON uses double quotes; convert to single-quoted Lua string.
    # json.dumps already escapes backslashes and quotes properly.
    inner = out[1:-1]
    return "'" + inner.replace("\\'", "\\'") + "'"


def lua_num(n: int | float) -> str:
    if isinstance(n, bool):
        return "true" if n else "false"
    if isinstance(n, int):
        return str(n)
    return repr(n)


def lua_table(pairs: list[tuple[str, str]]) -> str:
    """Encode a list of (key, lua_literal_value) as a Lua table literal."""
    if not pairs:
        return "{}"
    parts = [f"{k} = {v}" for k, v in pairs]
    return "{ " + ", ".join(parts) + " }"


# ---------------------------------------------------------------------------
# Typed dispatch operations
# ---------------------------------------------------------------------------


def _run_lua(expr: str, legacy_argv: list[str]) -> str:
    """Run a dispatch in whichever mode the compositor uses."""
    info = compositor_info()
    if info.uses_lua_dispatch:
        return dispatch(expr)
    return dispatch(*legacy_argv)


def focus_workspace(workspace: str | int) -> str:
    # In Lua mode, workspace can be a number or a string selector.
    ws_lua = str(workspace) if isinstance(workspace, int) else lua_str(str(workspace))
    return _run_lua(
        f"hl.dsp.focus({{ workspace = {ws_lua} }})",
        ["workspace", str(workspace)],
    )


def focus_window(selector: str) -> str:
    return _run_lua(
        f"hl.dsp.focus({{ window = {lua_str(selector)} }})",
        ["focuswindow", selector],
    )


def focus_direction(direction: str) -> str:
    return _run_lua(
        f"hl.dsp.focus({{ direction = {lua_str(direction)} }})",
        ["movefocus", direction],
    )


def close_window(selector: str | None = None, *, force: bool = False) -> str:
    """Graceful close (force=False) or SIGKILL (force=True)."""
    if force:
        if selector:
            return _run_lua(
                f"hl.dsp.window.kill({{ window = {lua_str(selector)} }})",
                ["killactive", selector],
            )
        return _run_lua("hl.dsp.window.kill()", ["killactive"])
    if selector:
        return _run_lua(
            f"hl.dsp.window.close({{ window = {lua_str(selector)} }})",
            ["killactive", selector],
        )
    return _run_lua("hl.dsp.window.close()", ["killactive"])


def move_window_to_workspace(selector: str, workspace: str | int) -> str:
    ws_lua = str(workspace) if isinstance(workspace, int) else lua_str(str(workspace))
    return _run_lua(
        f"hl.dsp.window.move({{ workspace = {ws_lua}, window = {lua_str(selector)} }})",
        ["movetoworkspace", str(workspace), selector],
    )


def move_window(selector: str, *, x: int | None = None, y: int | None = None,
                relative: bool = False, direction: str | None = None,
                monitor: str | None = None) -> str:
    pairs: list[tuple[str, str]] = [("window", lua_str(selector))]
    if x is not None:
        pairs.append(("x", lua_num(x)))
    if y is not None:
        pairs.append(("y", lua_num(y)))
    if relative:
        pairs.append(("relative", "true"))
    if direction:
        pairs.append(("direction", lua_str(direction)))
    if monitor:
        pairs.append(("monitor", lua_str(monitor)))
    tbl = lua_table(pairs)
    # legacy fallback: best-effort movewindowpixel / movetoworkspace
    legacy = ["movewindowpixel", f"{x or 0} {y or 0}", selector]
    return _run_lua(f"hl.dsp.window.move({tbl})", legacy)


def toggle_window_property(selector: str, prop: str) -> str:
    """Toggle floating / fullscreen / pin / pseudo on a window."""
    prop = prop.lower()
    sel = lua_str(selector)
    dispatchers = {
        "floating": ("hl.dsp.window.float", "togglefloating"),
        "fullscreen": ("hl.dsp.window.fullscreen", "fullscreen"),
        "pin": ("hl.dsp.window.pin", "pin"),
        "pseudotile": ("hl.dsp.window.pseudo", "pseudo"),
    }
    if prop not in dispatchers:
        raise DispatchTranslationError(
            f"Unknown window property {prop!r}.",
            hint="Use one of: floating, fullscreen, pin, pseudotile.",
        )
    lua_fn, legacy = dispatchers[prop]
    return _run_lua(
        f"{lua_fn}({{ action = 'toggle', window = {sel} }})",
        [legacy, selector],
    )


def move_cursor(x: int, y: int) -> str:
    return _run_lua(
        f"hl.dsp.cursor.move({{ x = {lua_num(x)}, y = {lua_num(y)} }})",
        ["movecursor", str(x), str(y)],
    )


def resize_window(selector: str, x: int, y: int, *, relative: bool = False) -> str:
    pairs = [
        ("window", lua_str(selector)),
        ("x", lua_num(x)),
        ("y", lua_num(y)),
    ]
    if relative:
        pairs.append(("relative", "true"))
    return _run_lua(
        f"hl.dsp.window.resize({lua_table(pairs)})",
        ["resizewindowpixel", f"{x}px {y}px", selector],
    )


def toggle_special_workspace(name: str = "") -> str:
    name_lua = lua_str(name) if name else '""'
    return _run_lua(
        f"hl.dsp.workspace.toggle_special({name_lua})",
        ["togglespecialworkspace", name],
    )


def send_shortcut(mods: list[str], key: str, window: str | None = None) -> str:
    """Send a key/shortcut via Hyprland (bypasses user keybinds)."""
    mod_str = lua_str(" ".join(mods)) if mods else '""'
    pairs: list[tuple[str, str]] = [("mods", mod_str), ("key", lua_str(key))]
    if window:
        pairs.append(("window", lua_str(window)))
    tbl = lua_table(pairs)
    return _run_lua(
        f"hl.dsp.send_shortcut({tbl})",
        ["sendshortcut", ",".join(mods + [key])] + ([window] if window else []),
    )


# ---------------------------------------------------------------------------
# Raw dispatch escape hatch
# ---------------------------------------------------------------------------


def raw_lua(expr: str) -> str:
    """Execute a raw Lua dispatch expression (0.55+ only)."""
    info = compositor_info()
    if not info.uses_lua_dispatch:
        raise DispatchTranslationError(
            "Raw Lua dispatch requires Hyprland 0.55+ (Lua config).",
            hint=f"Detected version {info.version}. Use legacy argv dispatch instead.",
        )
    return dispatch(expr)


def eval_lua(expr: str) -> str:
    """Execute a raw Lua expression via ``hyprctl eval`` (0.55+ only).

    Unlike :func:`raw_lua` this is not restricted to dispatchers — it can run
    arbitrary Lua such as ``hl.config({...})`` for runtime config changes.
    """
    info = compositor_info()
    if not info.uses_lua_dispatch:
        raise DispatchTranslationError(
            "Lua eval requires Hyprland 0.55+ (Lua config).",
            hint=f"Detected version {info.version}. Use the legacy keyword form instead.",
        )
    return hyprctl("eval", expr)


def legacy_argv(argv: list[str]) -> str:
    """Execute a legacy-style dispatch (pre-0.55 syntax)."""
    info = compositor_info()
    if info.uses_lua_dispatch:
        # Try to be helpful: if it looks like a known old dispatcher, translate.
        raise DispatchTranslationError(
            "This compositor uses Lua dispatch (0.55+); legacy argv form is not accepted.",
            hint="Use the typed tools (hypr_focus_window, etc.) or hypr_dispatch with a Lua expression.",
        )
    return dispatch(*argv)