"""Token-lean shaping of Hyprland state for agent consumption.

Raw ``hyprctl -j`` payloads are verbose (a busy desktop's ``clients`` dump runs
to thousands of tokens). These functions project the fields that matter for
deciding what to do next, and drop the rest.
"""

from __future__ import annotations

from typing import Any


def _window_slim(c: dict[str, Any]) -> dict[str, Any]:
    """Project a client down to the fields an agent acts on."""
    ws = c.get("workspace") or {}
    out: dict[str, Any] = {
        "address": c.get("address"),
        "class": c.get("class"),
        "title": c.get("title"),
        "pid": c.get("pid"),
        "workspace": ws.get("name") if isinstance(ws, dict) else ws,
        "monitor": c.get("monitor"),
        "at": c.get("at"),
        "size": c.get("size"),
        "floating": c.get("floating", False),
        "fullscreen": c.get("fullscreen", False),
        "pinned": c.get("pinned", False),
        "hidden": c.get("hidden", False),
        "focused": bool(c.get("focusHistoryID") == 0),
        "xwayland": c.get("xwayland", False),
    }
    if c.get("grouped"):
        out["grouped"] = True
    if c.get("xdgDescription"):
        out["xdgDescription"] = c["xdgDescription"]
    return out


def slim_clients(clients: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [_window_slim(c) for c in clients]


def slim_monitors(monitors: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for m in monitors:
        if m.get("disabled"):
            continue
        out.append(
            {
                "id": m.get("id"),
                "name": m.get("name"),
                "focused": m.get("focused", False),
                "activeWorkspace": m.get("activeWorkspace"),
                "size": [m.get("width"), m.get("height")],
                "at": [m.get("x"), m.get("y")],
                "scale": m.get("scale"),
                "refresh": m.get("refreshRate"),
                "transform": m.get("transform"),
                "dpms": m.get("dpmsStatus", True),
            }
        )
    return out


def slim_workspaces(workspaces: list[dict[str, Any]]) -> list[dict[str, Any]]:
    def _count(w: dict[str, Any]) -> int:
        # Hyprland 0.57 reports ``windows`` as an int count; older versions
        # report a list of window objects. Handle both.
        val = w.get("windows")
        if isinstance(val, list):
            return len(val)
        if isinstance(val, int):
            return val
        return 0

    return [
        {
            "id": w.get("id"),
            "name": w.get("name"),
            "monitor": w.get("monitor"),
            "windows": _count(w),
            "persistent": w.get("ispersistent", False),
        }
        for w in workspaces
    ]


def slim_active(active: dict[str, Any] | None) -> dict[str, Any] | None:
    if not active:
        return None
    return _window_slim(active)


def slim_devices(devices: dict[str, Any]) -> dict[str, Any]:
    """Keep only what an agent might query: keyboard layout, mouse presence."""
    out: dict[str, Any] = {}
    kbs = devices.get("keyboards") or []
    out["keyboards"] = [
        {
            "name": k.get("name"),
            "layout": k.get("layout"),
            "variant": k.get("variant"),
            "active_keymap": k.get("active_keymap"),
        }
        for k in kbs
    ]
    mice = devices.get("mice") or []
    out["mice"] = [{"name": m.get("name")} for m in mice]
    return out


def slim_layers(layers: dict[str, Any]) -> dict[str, Any]:
    """Compact layer-surface listing: layer name -> count + brief geometry."""
    out: dict[str, Any] = {}
    for monitor, info in (layers or {}).items():
        levels = (info or {}).get("levels") or {}
        per_level: dict[str, int] = {}
        for level, surfaces in levels.items():
            if surfaces:
                per_level[str(level)] = len(surfaces)
        if per_level:
            out[monitor] = per_level
    return out