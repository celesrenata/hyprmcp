"""Safe dispatch policy: allow/deny lists for Hyprland dispatchers.

The raw dispatch surface includes commands that can break the user's session
or the agent's ability to observe it (``exec`` runs arbitrary commands,
``exit`` kills the compositor, ``pass`` blocks all input). Rather than
blocklisting forever, we default to a conservative allowlist and let the
operator widen it via env (``HYPRMCP_DISPATCH_ALLOW``) or bypass it
(``HYPRMCP_DISPATCH=full``).

The policy understands **both** naming schemes:

- Legacy (pre-0.55): ``killactive``, ``workspace``, ``movetoworkspace``, ...
- Lua (0.55+): ``hl.dsp.window.close``, ``hl.dsp.focus``, ``hl.dsp.window.move``, ...

For Lua expressions the *namespace path* is matched: ``hl.dsp.window.close``
is checked against the entry ``window.close`` (and also bare ``close``).
"""

from __future__ import annotations

import os
import re

from .ipc import DispatchDeniedError

# ---------------------------------------------------------------------------
# Allowlists
# ---------------------------------------------------------------------------

# Legacy dispatcher names considered safe for agent use.
DEFAULT_ALLOW_LEGACY = {
    # window management
    "killactive",
    "closewindow",
    "movefocus",
    "focuswindow",
    "workspace",
    "movetoworkspace",
    "movetoworkspacemissing",
    "movetowork",
    "togglegroup",
    "togglefloating",
    "fullscreen",
    "fullscreenstate",
    "pin",
    "pseudo",
    "pseudotile",
    "swapwindow",
    "swapmasters",
    "centerwindow",
    "movewindow",
    "movewindowpixel",
    "resizewindowpixel",
    "resizeactive",
    "resizepixel",
    # cursor / pointer positioning (complements computer-use-linux clicks)
    "movecursor",
    "movecursortocorner",
    # groups / layout
    "togglespecialworkspace",
    "togglefakefullscreen",
    "togglesplit",
    "changegrouplayout",
    "layout",
    "preselect",
    "moveintogroup",
    "moveoutofgroup",
    "bringwindowtoggletop",
    "toggletop",
    "cyclenext",
    "cyclprev",
}

# Lua namespace paths (after ``hl.dsp.``) considered safe.
DEFAULT_ALLOW_LUA = {
    # general
    "focus",
    "layout",
    "submap",
    "global",
    "no_op",
    "send_shortcut",
    "send_key_state",
    # window
    "window.close",
    "window.kill",
    "window.signal",
    "window.float",
    "window.fullscreen",
    "window.fullscreen_state",
    "window.pseudo",
    "window.move",
    "window.swap",
    "window.center",
    "window.cycle_next",
    "window.cycle_prev",
    "window.pin",
    "window.alter_zorder",
    "window.resize",
    "window.tag",
    "window.clear_tags",
    "window.set_prop",
    "window.deny_from_group",
    "window.toggle_swallow",
    # workspace
    "workspace.rename",
    "workspace.change_id",
    "workspace.move",
    "workspace.swap_monitors",
    "workspace.toggle_special",
    # group
    "group.toggle",
    "group.next",
    "group.prev",
    "group.active",
    "group.move_window",
    "group.lock",
    "group.lock_active",
    # cursor
    "cursor.move",
    "cursor.move_to_corner",
}

# Always denied regardless of mode: these can end the session, run arbitrary
# commands, or block all user input.
HARD_DENY_LEGACY = {
    "exit",
    "exec",
    "execr",
    "dpms",
    "pass",
    "forcerendererreload",
}

HARD_DENY_LUA = {
    "exit",
    "exec_cmd",
    "exec_raw",
    "dpms",
    "pass",
    "force_renderer_reload",
    "force_idle",
}


def _lua_path(expr: str) -> str | None:
    """Extract the hl.dsp.* namespace path from a Lua expression."""
    m = re.search(r"hl\.dsp\.([a-zA-Z_.]+)", expr)
    if not m:
        return None
    return m.group(1)


class DispatchPolicy:
    def __init__(
        self,
        allow_legacy: set[str] | None = None,
        allow_lua: set[str] | None = None,
        mode: str | None = None,
    ):
        self.mode = (mode or os.environ.get("HYPRMCP_DISPATCH", "allowlist")).lower()
        self.allow_legacy = set(DEFAULT_ALLOW_LEGACY if allow_legacy is None else allow_legacy)
        self.allow_lua = set(DEFAULT_ALLOW_LUA if allow_lua is None else allow_lua)
        extra = os.environ.get("HYPRMCP_DISPATCH_ALLOW", "")
        if extra:
            for token in (t.strip() for t in extra.split(",")):
                if not token:
                    continue
                if token.startswith("hl.dsp."):
                    self.allow_lua.add(token[len("hl.dsp.") :])
                else:
                    self.allow_legacy.add(token)

    # -- checks -------------------------------------------------------------

    def check(self, argv: tuple[str, ...]) -> None:
        """Check a legacy argv dispatch (pre-0.55 form)."""
        if not argv:
            raise DispatchDeniedError("Empty dispatch command.")
        head = argv[0]
        if head in HARD_DENY_LEGACY:
            raise DispatchDeniedError(
                f"Dispatcher {head!r} is hard-denied.",
                hint="This dispatcher can end the session, run arbitrary commands, or block input.",
            )
        if self.mode == "full":
            return
        if head not in self.allow_legacy:
            raise DispatchDeniedError(
                f"Dispatcher {head!r} is not in the allowlist.",
                hint=(
                    "Set HYPRMCP_DISPATCH=full to allow all dispatchers, or add it "
                    "via HYPRMCP_DISPATCH_ALLOW=foo,bar."
                ),
            )

    def check_lua(self, expr: str) -> None:
        """Check a Lua dispatch expression (0.55+ form)."""
        if not expr or not expr.strip():
            raise DispatchDeniedError("Empty dispatch command.")
        path = _lua_path(expr)
        if path is None:
            # Not an hl.dsp.* expression (e.g. a bare Lua function call).
            # Treat the leading identifier as the dispatcher name.
            m = re.match(r"\s*([a-zA-Z_][a-zA-Z0-9_]*)", expr)
            head = m.group(1) if m else expr.strip()
            if head in HARD_DENY_LUA or head in HARD_DENY_LEGACY:
                raise DispatchDeniedError(
                    f"Dispatcher {head!r} is hard-denied.",
                    hint="This dispatcher can end the session, run arbitrary commands, or block input.",
                )
            if self.mode == "full":
                return
            if head not in self.allow_legacy and head not in self.allow_lua:
                raise DispatchDeniedError(
                    f"Dispatch expression {expr!r} is not in the allowlist.",
                    hint=(
                        "Set HYPRMCP_DISPATCH=full to allow all dispatchers, or add it "
                        "via HYPRMCP_DISPATCH_ALLOW=foo,bar."
                    ),
                )
            return

        # Hard deny on any segment of the path.
        segments = path.split(".")
        for seg in segments:
            if seg in HARD_DENY_LUA:
                raise DispatchDeniedError(
                    f"Dispatcher hl.dsp.{path} is hard-denied.",
                    hint="This dispatcher can end the session, run arbitrary commands, or block input.",
                )
        if self.mode == "full":
            return
        # Allow if the full path is allowed, or any parent prefix is allowed
        # (e.g. allowing "window" would allow "window.close").
        allowed = path in self.allow_lua
        if not allowed:
            for i in range(1, len(segments)):
                if ".".join(segments[:i]) in self.allow_lua:
                    allowed = True
                    break
        if not allowed:
            raise DispatchDeniedError(
                f"Dispatcher hl.dsp.{path} is not in the allowlist.",
                hint=(
                    "Set HYPRMCP_DISPATCH=full to allow all dispatchers, or add it "
                    "via HYPRMCP_DISPATCH_ALLOW=hl.dsp.window.close,hl.dsp.focus."
                ),
            )


def get_policy() -> DispatchPolicy:
    return DispatchPolicy()