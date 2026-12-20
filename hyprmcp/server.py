"""hyprmcp — a Hyprland MCP server built as the *compositor brain*.

Division of labour with ``computer-use-linux`` / desktop-control tooling:

- This server owns everything Hyprland's IPC exposes natively: window tree,
  workspaces, monitors, geometry, dispatch, native selectors, event waiting,
  cursor positioning (``movecursor``), and window/monitor screenshots via
  grim with coordinate-mapping metadata.
- Pixel-level interaction (clicks, scrolls, OCR, accessibility trees,
  keyboard injection) is left to dedicated computer-use tooling. This server
  deliberately does NOT reimplement it.

Design principles:

1.  **Token-lean.** Every query tool returns projected, compact JSON — never
    raw ``hyprctl -j`` blobs.
2.  **Structured errors.** Failures raise ``ToolError`` (is_error=True) with a
    machine-readable code and an actionable hint, instead of returning error
    strings the model has to parse.
3.  **One-call state.** ``hypr_describe`` merges monitors+workspaces+windows
    into a single snapshot; agents never need 4 roundtrips to know where they
    are.
4.  **Native semantics.** Window targeting uses Hyprland's own selector syntax
    (``address:``, ``class:``, ``title:``, ``pid:``, regexes, or a bare
    substring), so one mental model covers focus/move/close/screenshot.
5.  **Version-correct dispatch.** Hyprland 0.55+ (Lua config) rejects the
    legacy ``hyprctl dispatch workspace 2`` form; all mutations go through a
    translation layer that emits ``hl.dsp.*`` Lua on 0.55+ and legacy argv
    below, auto-detected from the compositor version.
6.  **Safe by default.** Dispatch goes through an allowlist policy; read-only
    mode is one env var away.
"""

from __future__ import annotations

import base64
import json
import os
from typing import Annotated, Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from . import dispatch_lua as dsp
from . import events, screenshots, selectors, state
from .dispatch import get_policy
from .ipc import (
    HyprMCPError,
    HyprctlError,
    NoInstanceError,
    ReadOnlyError,
    hyprctl,
    hyprctl_json,
    registry,
)
from .ledger import ChangeEntry, ledger

# ---------------------------------------------------------------------------
# Configuration from environment
# ---------------------------------------------------------------------------

READ_ONLY = os.environ.get("HYPRMCP_READONLY", "").lower() in ("1", "true", "yes")
SCREENSHOT_MODE = os.environ.get("HYPRMCP_SCREENSHOT", "file").lower()  # file | inline


def _guard_write() -> None:
    if READ_ONLY:
        raise ReadOnlyError(
            "This action is blocked: the server is running in read-only mode.",
            hint="Unset HYPRMCP_READONLY (or set it to 0) to enable mutating tools.",
        )


def _fail(exc: HyprMCPError) -> ToolError:
    """Convert a typed HyprMCPError into an MCP ToolError with code+hint."""
    return ToolError(
        f"[{exc.code}] {exc.message}" + (f"\nHint: {exc.hint}" if exc.hint else "")
    )


def _wrap(fn, *args, **kwargs):
    """Run a tool body, translating typed errors into ToolError."""
    try:
        return fn(*args, **kwargs)
    except HyprMCPError as e:
        raise _fail(e) from e


# ---------------------------------------------------------------------------
# Change ledger helpers (rollback support)
# ---------------------------------------------------------------------------


def _record(
    tool_name: str,
    params: dict[str, Any],
    previous_state: dict[str, Any],
    description: str,
    reversible: bool = True,
) -> str:
    """Record a mutation in the change ledger. Best-effort: never fails the tool."""
    try:
        return ledger.record(tool_name, params, previous_state, description, reversible)
    except Exception:  # pragma: no cover — ledger must never break a tool
        return ""


def _get_option_value(option: str) -> Any:
    """Read the current value of a config option, or None."""
    try:
        data = hyprctl_json("getoption", option)
        if not isinstance(data, dict) or not data.get("set", False):
            return None
        for key in ("int", "str", "css", "data", "float"):
            if key in data:
                return data[key]
        return None
    except HyprMCPError:
        return None


# ---------------------------------------------------------------------------
# Server
# ---------------------------------------------------------------------------

mcp = MCPServer(
    "hyprmcp",
    instructions=(
        "Hyprland Wayland compositor control. Use hypr_describe for a single "
        "semantic snapshot of monitors, workspaces and windows. Target windows "
        "with Hyprland selectors (address:0x..., class:^(firefox)$, pid:1234, "
        "or a bare substring). For pixels, clicks and keyboard input use a "
        "companion computer-use tool; this server provides geometry, state, "
        "dispatch, screenshots and cursor positioning."
    ),
)

RO = ToolAnnotations(read_only_hint=True)
RW = ToolAnnotations(read_only_hint=False, destructive_hint=False)
DESTRUCTIVE = ToolAnnotations(read_only_hint=False, destructive_hint=True)


# ---------------------------------------------------------------------------
# Diagnostics
# ---------------------------------------------------------------------------


@mcp.tool(
    name="hypr_doctor",
    description=(
        "Check the health of the Hyprland connection: instance discovery, "
        "socket reachability, Hyprland version, dispatch mode (Lua vs legacy), "
        "and availability of optional binaries (grim, wl-copy). Call this "
        "first if any other tool errors."
    ),
    annotations=RO,
)
def hypr_doctor() -> dict[str, Any]:
    def _wrapped():
        report: dict[str, Any] = {"ok": True, "checks": {}}
        checks = report["checks"]

        # Instance
        try:
            inst = registry.get(force=True)
            checks["instance"] = {
                "signature": inst.signature,
                "source": inst.source,
                "socket": str(inst.socket) if inst.socket else None,
                "event_socket": str(inst.event_socket) if inst.event_socket else None,
            }
        except NoInstanceError as e:
            report["ok"] = False
            checks["instance"] = {"error": e.message, "hint": e.hint}
            return report

        # Env mismatch warning
        env_sig = os.environ.get("HYPRLAND_INSTANCE_SIGNATURE")
        if env_sig and env_sig != inst.signature:
            checks["env_signature_stale"] = {
                "env": env_sig,
                "live": inst.signature,
                "note": "Server auto-targets the live instance; consider fixing the env var.",
            }

        # Version + dispatch mode
        try:
            info = dsp.compositor_info(force=True)
            checks["version"] = {
                "version": info.version,
                "dispatch_mode": "lua (hl.dsp.*)" if info.uses_lua_dispatch else "legacy argv",
            }
        except HyprctlError as e:
            report["ok"] = False
            checks["version"] = {"error": e.message}

        # Optional binaries
        import shutil

        for tool in ("grim", "wl-copy"):
            checks[f"binary:{tool}"] = {"found": shutil.which(tool) is not None}

        # Event socket reachable
        checks["event_socket"] = {
            "exists": bool(inst.event_socket and inst.event_socket.exists())
        }

        return report

    return _wrap(_wrapped)


# ---------------------------------------------------------------------------
# State: the one-call snapshot + lean queries
# ---------------------------------------------------------------------------


@mcp.tool(
    name="hypr_describe",
    description=(
        "Single semantic snapshot of the desktop: monitors, workspaces, all "
        "windows (address, class, title, geometry, workspace, state), the "
        "active window, and cursor position. Use this instead of separate "
        "list calls. Window addresses from this snapshot are valid selectors "
        "for the other tools."
    ),
    annotations=RO,
)
def hypr_describe() -> dict[str, Any]:
    def _wrapped():
        monitors = hyprctl_json("monitors", "-j") or []
        workspaces = hyprctl_json("workspaces", "-j") or []
        clients = hyprctl_json("clients", "-j") or []
        active = hyprctl_json("activewindow", "-j")
        cursor = hyprctl_json("cursorpos")

        active_ws = None
        for m in monitors:
            if m.get("focused") and not m.get("disabled"):
                active_ws = m.get("activeWorkspace")
                break

        return {
            "monitors": state.slim_monitors(monitors),
            "workspaces": state.slim_workspaces(workspaces),
            "active_workspace": active_ws,
            "active_window": state.slim_active(active if isinstance(active, dict) else None),
            "cursor": {"x": cursor.get("x"), "y": cursor.get("y")}
            if isinstance(cursor, dict)
            else None,
            "windows": state.slim_clients(clients),
        }

    return _wrap(_wrapped)


@mcp.tool(
    name="hypr_list_windows",
    description=(
        "List windows, optionally filtered by workspace name or monitor name. "
        "Returns compact window records (address, class, title, workspace, "
        "geometry, state)."
    ),
    annotations=RO,
)
def hypr_list_windows(
    workspace: Annotated[str | None, "Filter by workspace name (e.g. '2', 'web')."] = None,
    monitor: Annotated[str | None, "Filter by monitor name (e.g. 'DP-2')."] = None,
) -> dict[str, Any]:
    def _wrapped():
        clients = hyprctl_json("clients", "-j") or []
        if workspace is not None:
            clients = [
                c
                for c in clients
                if (c.get("workspace") or {}).get("name") == workspace
                or str((c.get("workspace") or {}).get("address", "")) == workspace
            ]
        if monitor is not None:
            clients = [c for c in clients if c.get("monitor") == monitor]
        return {"count": len(clients), "windows": state.slim_clients(clients)}

    return _wrap(_wrapped)


@mcp.tool(
    name="hypr_get_window",
    description=(
        "Get one window by Hyprland selector (address:0x..., class:^regex$, "
        "title:^regex$, pid:123, or a bare substring matched against class "
        "then title). Errors if zero or multiple windows match."
    ),
    annotations=RO,
)
def hypr_get_window(selector: Annotated[str, "Hyprland window selector."]) -> dict[str, Any]:
    def _wrapped():
        clients = hyprctl_json("clients", "-j") or []
        try:
            win = selectors.match_one(clients, selector)
        except selectors.SelectorError as e:
            raise ToolError(f"[{selectors.SelectorError.code}] {e}") from e
        return state._window_slim(win)

    return _wrap(_wrapped)


@mcp.tool(
    name="hypr_list_workspaces",
    description="List workspaces with window counts and monitor assignment.",
    annotations=RO,
)
def hypr_list_workspaces() -> dict[str, Any]:
    def _wrapped():
        return {"workspaces": state.slim_workspaces(hyprctl_json("workspaces", "-j") or [])}

    return _wrap(_wrapped)


@mcp.tool(
    name="hypr_list_monitors",
    description="List enabled monitors with geometry, scale, refresh and active workspace.",
    annotations=RO,
)
def hypr_list_monitors() -> dict[str, Any]:
    def _wrapped():
        return {"monitors": state.slim_monitors(hyprctl_json("monitors", "-j") or [])}

    return _wrap(_wrapped)


@mcp.tool(
    name="hypr_cursor",
    description="Get the current cursor position in global logical coordinates.",
    annotations=RO,
)
def hypr_cursor() -> dict[str, int]:
    def _wrapped():
        c = hyprctl_json("cursorpos")
        return {"x": c["x"], "y": c["y"]}

    return _wrap(_wrapped)


@mcp.tool(
    name="hypr_get_option",
    description="Read a Hyprland config option value (e.g. 'general:border_size', 'input:kb_layout').",
    annotations=RO,
)
def hypr_get_option(option: Annotated[str, "Option name, e.g. 'general:gaps_in'."]) -> dict[str, Any]:
    def _wrapped():
        data = hyprctl_json("getoption", option)
        if not isinstance(data, dict) or not data.get("set", False):
            raise ToolError(f"[E_NO_OPTION] Option {option!r} is not set or does not exist.")
        for key in ("int", "str", "css", "data"):
            if key in data:
                return {"option": option, "value": data[key]}
        return {"option": option, "value": None}

    return _wrap(_wrapped)


@mcp.tool(
    name="hypr_version",
    description="Get Hyprland version, build info and dispatch mode.",
    annotations=RO,
)
def hypr_version() -> dict[str, Any]:
    def _wrapped():
        ver = hyprctl_json("version") or {}
        info = dsp.compositor_info()
        return {
            "version": ver.get("version"),
            "tag": ver.get("tag"),
            "commit": ver.get("commit"),
            "dispatch_mode": "lua" if info.uses_lua_dispatch else "legacy",
        }

    return _wrap(_wrapped)


# ---------------------------------------------------------------------------
# Window actions
# ---------------------------------------------------------------------------


def _resolve_address(selector: str) -> str:
    """Resolve a selector to a window address (for dispatch selectors)."""
    clients = hyprctl_json("clients", "-j") or []
    try:
        win = selectors.match_one(clients, selector)
    except selectors.SelectorError as e:
        raise ToolError(f"[{selectors.SelectorError.code}] {e}") from e
    return str(win["address"])


@mcp.tool(
    name="hypr_focus_window",
    description=(
        "Focus a window by selector (address:, class:, title:, pid:, or bare "
        "substring). The window's workspace is switched to automatically."
    ),
    annotations=RW,
)
def hypr_focus_window(selector: Annotated[str, "Hyprland window selector."]) -> dict[str, Any]:
    _guard_write()

    def _wrapped():
        addr = _resolve_address(selector)
        dsp.focus_window(f"address:{addr}")
        return {"focused": addr}

    return _wrap(_wrapped)


@mcp.tool(
    name="hypr_focus_direction",
    description="Move focus in a direction: 'l', 'r', 'u', 'd' (left/right/up/down).",
    annotations=RW,
)
def hypr_focus_direction(
    direction: Annotated[str, "One of: l, r, u, d (or left/right/up/down)."],
) -> dict[str, Any]:
    _guard_write()

    def _wrapped():
        d = {"left": "l", "right": "r", "up": "u", "down": "d"}.get(direction.lower(), direction.lower())
        if d not in ("l", "r", "u", "d"):
            raise ToolError(f"[E_BAD_DIRECTION] Unknown direction {direction!r}. Use l/r/u/d.")
        dsp.focus_direction(d)
        return {"direction": d}

    return _wrap(_wrapped)


@mcp.tool(
    name="hypr_close_window",
    description=(
        "Close a window gracefully by selector: the app receives a close "
        "request and may show save dialogs. For an unconditional force-kill "
        "use hypr_kill_window."
    ),
    annotations=DESTRUCTIVE,
)
def hypr_close_window(selector: Annotated[str, "Hyprland window selector."]) -> dict[str, Any]:
    _guard_write()

    def _wrapped():
        addr = _resolve_address(selector)
        dsp.close_window(f"address:{addr}", force=False)
        return {"closed": addr}

    return _wrap(_wrapped)


@mcp.tool(
    name="hypr_kill_window",
    description="Force-kill a window by selector (the owning process gets SIGKILL). Destructive.",
    annotations=DESTRUCTIVE,
)
def hypr_kill_window(selector: Annotated[str, "Hyprland window selector."]) -> dict[str, Any]:
    _guard_write()

    def _wrapped():
        addr = _resolve_address(selector)
        dsp.close_window(f"address:{addr}", force=True)
        return {"killed": addr}

    return _wrap(_wrapped)


@mcp.tool(
    name="hypr_move_window",
    description=(
        "Move a window to a workspace (by name/number) by selector. "
        "Example: move window 'firefox' to workspace '2'."
    ),
    annotations=RW,
)
def hypr_move_window(
    selector: Annotated[str, "Hyprland window selector."],
    workspace: Annotated[str, "Destination workspace name or number."],
) -> dict[str, Any]:
    _guard_write()

    def _wrapped():
        addr = _resolve_address(selector)
        dsp.move_window_to_workspace(f"address:{addr}", workspace)
        return {"moved": addr, "to_workspace": workspace}

    return _wrap(_wrapped)


@mcp.tool(
    name="hypr_set_workspace",
    description="Switch the active workspace on the focused monitor by name or number.",
    annotations=RW,
)
def hypr_set_workspace(
    workspace: Annotated[str, "Workspace name or number, e.g. '2' or 'web'."],
) -> dict[str, Any]:
    _guard_write()

    def _wrapped():
        dsp.focus_workspace(workspace)
        return {"workspace": workspace}

    return _wrap(_wrapped)


@mcp.tool(
    name="hypr_toggle",
    description="Toggle a window property by selector: 'floating', 'fullscreen', 'pin', 'pseudotile'.",
    annotations=RW,
)
def hypr_toggle(
    selector: Annotated[str, "Hyprland window selector."],
    property: Annotated[str, "One of: floating, fullscreen, pin, pseudotile."],
) -> dict[str, Any]:
    _guard_write()

    def _wrapped():
        addr = _resolve_address(selector)
        dsp.toggle_window_property(f"address:{addr}", property)
        return {"toggled": property, "window": addr}

    return _wrap(_wrapped)


@mcp.tool(
    name="hypr_resize_window",
    description="Resize a window by selector to exact pixel dimensions.",
    annotations=RW,
)
def hypr_resize_window(
    selector: Annotated[str, "Hyprland window selector."],
    width: Annotated[int, "Target width in pixels."],
    height: Annotated[int, "Target height in pixels."],
) -> dict[str, Any]:
    _guard_write()

    def _wrapped():
        addr = _resolve_address(selector)
        dsp.resize_window(f"address:{addr}", width, height)
        return {"resized": addr, "to": [width, height]}

    return _wrap(_wrapped)


# ---------------------------------------------------------------------------
# Dispatch & config
# ---------------------------------------------------------------------------


@mcp.tool(
    name="hypr_dispatch",
    description=(
        "Dispatch a raw Hyprland command. On Hyprland 0.55+ (Lua config) pass "
        "a Lua expression, e.g. 'hl.dsp.window.cycle_next()' or "
        "'hl.dsp.layout(\"togglesplit\")'. On older versions pass legacy argv "
        "tokens, e.g. ['workspace', '2']. Subject to the dispatch allowlist "
        "policy (HYPRMCP_DISPATCH / HYPRMCP_DISPATCH_ALLOW). Prefer the "
        "higher-level tools when they fit."
    ),
    annotations=RW,
)
def hypr_dispatch(
    command: Annotated[
        str | list[str],
        "Lua expression string (0.55+) or legacy argv list (older).",
    ],
) -> dict[str, Any]:
    _guard_write()

    def _wrapped():
        policy = get_policy()
        info = dsp.compositor_info()

        if isinstance(command, str):
            # Lua expression mode.
            expr = command.strip()
            if not expr:
                raise ToolError("[E_EMPTY] Empty dispatch command.")
            try:
                policy.check_lua(expr)
            except HyprMCPError as e:
                raise _fail(e) from e
            out = dsp.raw_lua(expr)
            return {"dispatched": expr, "output": (out or "").strip()}
        else:
            # Legacy argv mode.
            argv = [str(a) for a in command]
            if not argv:
                raise ToolError("[E_EMPTY] Empty dispatch command.")
            try:
                policy.check(tuple(argv))
            except HyprMCPError as e:
                raise _fail(e) from e
            out = dsp.legacy_argv(argv)
            return {"dispatched": argv, "output": (out or "").strip()}

    return _wrap(_wrapped)


@mcp.tool(
    name="hypr_batch",
    description=(
        "Run several dispatch commands in one call, in order. Each step is a "
        "Lua expression string (0.55+) or argv list (older). Stops at the "
        "first failure and reports which step failed. Subject to the same "
        "allowlist policy as hypr_dispatch."
    ),
    annotations=RW,
)
def hypr_batch(
    steps: Annotated[list[str | list[str]], "Ordered list of dispatch commands."],
) -> dict[str, Any]:
    _guard_write()

    def _wrapped():
        if not steps:
            raise ToolError("[E_EMPTY] No steps provided.")
        policy = get_policy()
        results = []
        for i, step in enumerate(steps):
            try:
                if isinstance(step, str):
                    expr = step.strip()
                    policy.check_lua(expr)
                    out = dsp.raw_lua(expr)
                    results.append({"step": i, "command": expr, "ok": True, "output": (out or "").strip()})
                else:
                    argv = [str(a) for a in step]
                    policy.check(tuple(argv))
                    out = dsp.legacy_argv(argv)
                    results.append({"step": i, "command": argv, "ok": True, "output": (out or "").strip()})
            except HyprMCPError as e:
                results.append({"step": i, "command": step, "ok": False, "error": e.message})
                return {"results": results, "stopped_at": i}
        return {"results": results, "stopped_at": None}

    return _wrap(_wrapped)


@mcp.tool(
    name="hypr_send_shortcut",
    description=(
        "Send a key/shortcut through Hyprland (bypasses user keybinds). "
        "Example: mods=['ctrl','shift'], key='t'. Optionally target a window."
    ),
    annotations=RW,
)
def hypr_send_shortcut(
    mods: Annotated[list[str], "Modifier keys, e.g. ['ctrl','shift','super']."],
    key: Annotated[str, "Key name, e.g. 't', 'return', 'f1'."],
    window: Annotated[str | None, "Optional window selector to target."] = None,
) -> dict[str, Any]:
    _guard_write()

    def _wrapped():
        win_sel = None
        if window:
            win_sel = f"address:{_resolve_address(window)}"
        dsp.send_shortcut(mods, key, win_sel)
        return {"sent": {"mods": mods, "key": key}, "window": win_sel}

    return _wrap(_wrapped)


@mcp.tool(
    name="hypr_set_option",
    description=(
        "Set a Hyprland config option at runtime (e.g. 'general:border_size' '4'). "
        "Uses hl.config on 0.55+ (Lua config) and the legacy keyword form below."
    ),
    annotations=RW,
)
def hypr_set_option(
    option: Annotated[str, "Option name, e.g. 'general:border_size'."],
    value: Annotated[str, "Option value."],
) -> dict[str, Any]:
    _guard_write()

    def _wrapped():
        previous = _get_option_value(option)
        info = dsp.compositor_info()
        if info.uses_lua_dispatch:
            # option "general:border_size" -> hl.config({ general = { border_size = <v> } })
            parts = option.split(":")
            if len(parts) != 2:
                raise ToolError(
                    f"[E_BAD_OPTION] Option {option!r} must be in 'category:key' form."
                )
            category, key = parts
            # Try numeric first, else quote as string.
            try:
                value_lua = str(int(value))
            except ValueError:
                try:
                    value_lua = str(float(value))
                except ValueError:
                    value_lua = dsp.lua_str(value)
            expr = f"hl.config({{ {category} = {{ {key} = {value_lua} }} }})"
            out = dsp.eval_lua(expr)
        else:
            out = hyprctl("keyword", option, value)
        entry_id = _record(
            "hypr_set_option",
            {"option": option, "value": value},
            {"option": option, "value": previous},
            f"Set Hyprland option {option} to {value}",
        )
        return {"option": option, "value": value, "output": (out or "").strip(), "change_id": entry_id}

    return _wrap(_wrapped)


# ---------------------------------------------------------------------------
# Rollback / change ledger
# ---------------------------------------------------------------------------


def _restore_option(option: str, value: Any) -> str:
    """Restore a recorded option using the detected config API."""
    if value is None:
        raise HyprMCPError(
            f"No previous value was recorded for option {option!r}; cannot restore it.",
            hint="The option may not have been set before the recorded change.",
            code="E_NOT_REVERSIBLE",
        )
    text = str(value)
    if dsp.compositor_info().uses_lua_dispatch:
        parts = option.split(":")
        if len(parts) != 2:
            raise HyprMCPError(f"Cannot restore malformed option {option!r}.", code="E_BAD_OPTION")
        category, key = parts
        try:
            lua_value = str(int(text))
        except ValueError:
            try:
                lua_value = str(float(text))
            except ValueError:
                lua_value = dsp.lua_str(text)
        return dsp.eval_lua(f"hl.config({{ {category} = {{ {key} = {lua_value} }} }})")
    return hyprctl("keyword", option, text)


def _rollback_entry(entry: ChangeEntry) -> dict[str, Any]:
    if entry.tool_name != "hypr_set_option":
        raise HyprMCPError(
            f"No rollback operation is defined for {entry.tool_name!r}.",
            hint="Currently only hypr_set_option changes are reversible.",
            code="E_NOT_REVERSIBLE",
        )
    option = entry.previous_state.get("option") or entry.params.get("option")
    previous = entry.previous_state.get("value")
    if not option:
        raise HyprMCPError("Ledger entry has no option name.", code="E_CORRUPT_LEDGER")
    output = _restore_option(str(option), previous)
    return {"restored": option, "value": previous, "output": (output or "").strip()}


@mcp.tool(
    name="hypr_rollback_list",
    description="List recent reversible and non-reversible compositor changes from the change ledger.",
    annotations=RO,
)
def hypr_rollback_list() -> dict[str, Any]:
    return {
        "path": str(ledger.path),
        "count": len(ledger.entries()),
        "entries": [
            {
                "id": e.id,
                "timestamp": e.timestamp,
                "tool": e.tool_name,
                "description": e.description,
                "reversible": e.reversible and e.tool_name == "hypr_set_option",
            }
            for e in ledger.entries()
        ],
    }


@mcp.tool(
    name="hypr_rollback",
    description=(
        "Undo a recorded compositor mutation by change ID, or undo the most "
        "recent N changes. Rollbacks are not recorded as new changes. "
        "Currently hypr_set_option changes are reversible."
    ),
    annotations=DESTRUCTIVE,
)
def hypr_rollback(
    change_id: Annotated[str | None, "Specific change ID from hypr_rollback_list."] = None,
    count: Annotated[int, "Number of latest changes to undo when change_id is omitted."] = 1,
) -> dict[str, Any]:
    _guard_write()
    if count < 1 or count > 50:
        raise ToolError("[E_BAD_COUNT] count must be between 1 and 50.")

    if change_id:
        entries = [ledger.get(change_id)]
    else:
        entries = ledger.entries()[:count]
    if not entries or entries[0] is None:
        raise ToolError(
            f"[E_NOT_FOUND] No change entry found for {change_id!r}."
            if change_id
            else "[E_NOT_FOUND] No changes in the ledger."
        )

    rolled_back: list[dict[str, Any]] = []
    for entry in entries:
        if entry is None:
            continue
        try:
            result = _rollback_entry(entry)
        except HyprMCPError as e:
            raise _fail(e) from e
        ledger.remove(entry.id)
        rolled_back.append({"id": entry.id, "tool": entry.tool_name, "result": result})
    return {"rolled_back": rolled_back, "count": len(rolled_back)}


# ---------------------------------------------------------------------------
# Cursor positioning (handoff point for computer-use-linux)
# ---------------------------------------------------------------------------


@mcp.tool(
    name="hypr_move_cursor",
    description=(
        "Move the cursor to absolute global logical coordinates using "
        "Hyprland's native cursor move (pixel-exact on multi-monitor "
        "layouts). Pair with a computer-use tool for the actual click/scroll."
    ),
    annotations=RW,
)
def hypr_move_cursor(
    x: Annotated[int, "X coordinate in global logical space."],
    y: Annotated[int, "Y coordinate in global logical space."],
) -> dict[str, Any]:
    _guard_write()

    def _wrapped():
        dsp.move_cursor(int(x), int(y))
        return {"moved_to": {"x": int(x), "y": int(y)}}

    return _wrap(_wrapped)


# ---------------------------------------------------------------------------
# Screenshots
# ---------------------------------------------------------------------------


@mcp.tool(
    name="hypr_screenshot",
    description=(
        "Capture the screen with grim. Specify exactly one target: monitor "
        "name, window selector, or region [x,y,w,h] in global logical "
        "coordinates. Returns a file path plus a coordinate-mapping string "
        "that converts image pixels to absolute screen coordinates. For "
        "clicks, pair the mapped coordinates with a computer-use tool."
    ),
    annotations=RO,
)
def hypr_screenshot(
    monitor: Annotated[str | None, "Monitor name, e.g. 'DP-2'."] = None,
    window: Annotated[str | None, "Hyprland window selector (address preferred)."] = None,
    region: Annotated[list[int] | None, "Region as [x, y, width, height]."] = None,
    scale: Annotated[float | None, "Optional downscale factor (e.g. 0.5)."] = None,
) -> dict[str, Any]:
    def _wrapped():
        win_addr = None
        if window is not None:
            win_addr = _resolve_address(window)

        reg = tuple(region) if region else None
        if reg is not None and len(reg) != 4:
            raise ToolError("[E_BAD_REGION] region must be [x, y, width, height].")

        cap = screenshots.capture(
            monitor=monitor,
            window=win_addr,
            region=reg,
            scale=scale,
        )
        result: dict[str, Any] = {
            "path": str(cap.path),
            "image_size": [cap.image_width, cap.image_height],
            "screen_region": {
                "x": cap.screen_x,
                "y": cap.screen_y,
                "width": cap.screen_width,
                "height": cap.screen_height,
            },
            "scale": cap.scale,
            "coordinate_mapping": cap.mapping(),
        }
        if SCREENSHOT_MODE == "inline":
            data = cap.path.read_bytes()
            mime = "image/jpeg" if cap.path.suffix == ".jpg" else "image/png"
            result["image_base64"] = base64.b64encode(data).decode()
            result["mime_type"] = mime
        return result

    return _wrap(_wrapped)


# ---------------------------------------------------------------------------
# Events / waiting
# ---------------------------------------------------------------------------


@mcp.tool(
    name="hypr_wait_for",
    description=(
        "Block until a Hyprland IPC event fires. Useful after launching an app "
        "(wait for 'openwindow') or before asserting state. Events include: "
        "openwindow, closewindow, movwindow, workspace, activeworkspace, "
        "focusedmon, createworkspace, destroyworkspace, fullscreen, pin. "
        "Optionally match a substring/glob in the event data."
    ),
    annotations=RO,
)
def hypr_wait_for(
    event: Annotated[str, "Event name or glob, e.g. 'openwindow' or 'workspace*'."],
    matches: Annotated[str | None, "Optional substring/glob the event data must match."] = None,
    timeout: Annotated[float, "Max seconds to wait (default 10, max 60)."] = 10.0,
) -> dict[str, Any]:
    timeout = min(max(timeout, 0.1), 60.0)

    def _wrapped():
        data = events.wait_for(event, matches=matches, timeout=timeout)
        return {"event": event, "matched": data, "waited_up_to": timeout}

    return _wrap(_wrapped)


@mcp.tool(
    name="hypr_recent_events",
    description="Show the last N Hyprland IPC events the server has observed (diagnostics).",
    annotations=RO,
)
def hypr_recent_events(
    limit: Annotated[int, "How many recent events to return (default 20, max 100)."] = 20,
) -> dict[str, Any]:
    limit = min(max(limit, 1), 100)
    return {"events": events.recent_events(limit)}


# ---------------------------------------------------------------------------
# Resources: live state as subscribable URIs
# ---------------------------------------------------------------------------


@mcp.resource("hyprland://windows", mime_type="application/json")
def res_windows() -> str:
    """Live window list (compact)."""
    try:
        clients = hyprctl_json("clients", "-j") or []
        return json.dumps(state.slim_clients(clients), indent=1)
    except HyprMCPError:
        return json.dumps({"error": "hyprland not reachable"})


@mcp.resource("hyprland://workspaces", mime_type="application/json")
def res_workspaces() -> str:
    try:
        return json.dumps(state.slim_workspaces(hyprctl_json("workspaces", "-j") or []), indent=1)
    except HyprMCPError:
        return json.dumps({"error": "hyprland not reachable"})


@mcp.resource("hyprland://monitors", mime_type="application/json")
def res_monitors() -> str:
    try:
        return json.dumps(state.slim_monitors(hyprctl_json("monitors", "-j") or []), indent=1)
    except HyprMCPError:
        return json.dumps({"error": "hyprland not reachable"})


@mcp.resource("hyprland://config", mime_type="application/json")
def res_config() -> str:
    try:
        return json.dumps(hyprctl_json("config", "-j") or {}, indent=1)
    except HyprMCPError:
        return json.dumps({"error": "hyprland not reachable"})


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()