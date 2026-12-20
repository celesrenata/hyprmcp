<div align="center">

# Hyprland MCP Server

</div>

<div align="center">

[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-blue.svg)
![Platform](https://img.shields.io/badge/platform-Linux-lightgrey.svg)
![Hyprland](https://img.shields.io/badge/Hyprland-0.40%2B-blueviolet.svg)
![MCP Server](https://badge.mcpx.dev?type=server 'MCP Server')

</div>

https://github.com/user-attachments/assets/b4fc1d26-ec04-451a-b7c9-7f87b44d9c9e

A [Model Context Protocol (MCP)](https://github.com/modelcontextprotocol) server that makes [Hyprland](https://wiki.hyprland.org/) the **compositor brain** for AI agents: semantic window/workspace state, version-correct dispatch, native selectors, event waiting, cursor positioning, and geometry-aware screenshots.

> **Note:** This project is experimental and in beta.

## 🧠 Design: the compositor brain, not another computer-use tool

This server deliberately does **not** reimplement pixels, clicks, OCR or accessibility trees. When paired with a desktop-control MCP (e.g. `computer-use-linux`), the division of labour is:

| Concern | Owner |
|---|---|
| Window tree, workspaces, monitors, geometry | **hyprmcp** (Hyprland IPC) |
| Focus / move / close / toggle / resize windows | **hyprmcp** (typed tools + native selectors) |
| Cursor positioning (pixel-exact, multi-monitor) | **hyprmcp** (`movecursor`) |
| Screenshots with coordinate mapping | **hyprmcp** (grim) |
| Waiting for window/workspace/focus events | **hyprmcp** (event socket) |
| Clicks, scrolls, drags, keyboard input | computer-use tool |
| OCR, accessibility trees, visual grounding | computer-use tool |

The handoff is explicit: `hypr_screenshot` returns a file path plus a
`coordinate_mapping` string that converts image pixels to absolute screen
coordinates; `hypr_move_cursor` places the cursor exactly where a click tool
should then act.

## ✨ What makes it different

- **One-call state.** `hypr_describe` returns monitors, workspaces, all windows,
  the active window and cursor position in a single token-lean snapshot —
  projected fields, never raw `hyprctl -j` blobs.
- **Version-correct dispatch.** Hyprland 0.55+ (Lua config) rejects the legacy
  `hyprctl dispatch workspace 2` form. hyprmcp auto-detects the compositor
  version and emits `hl.dsp.*` Lua on 0.55+ or legacy argv below — so the same
  tools work across the whole 0.40→0.57+ range.
- **Native selectors.** Target windows with Hyprland's own syntax
  (`address:0x…`, `class:^(firefox)$`, `pid:123`, `tagged:web`) or a bare
  substring; the same selector works for focus, move, close, screenshot.
- **Structured errors.** Every failure is a typed `ToolError` with a machine
  code (`E_BAD_SELECTOR`, `E_DISPATCH_DENIED`, …) and an actionable hint.
- **Event-driven, not poll-driven.** `hypr_wait_for` blocks on real compositor
  events (`openwindow`, `workspace`, `focusedmon`, …) from the event socket.
- **Safe by default.** Dispatch goes through an allowlist policy; `exec`,
  `exit` and `pass` are hard-denied. `HYPRMCP_READONLY=1` exposes observation
  tools only.
- **Change ledger + rollback.** Runtime option mutations are recorded under
  `$XDG_STATE_HOME/hyprmcp/change-ledger.json` (or
  `~/.local/state/hyprmcp/change-ledger.json`), and `hypr_rollback_list` /
  `hypr_rollback` can undo them safely. This preserves the most useful
  recovery feature from the retired `ii-desktop-mcp` branch without importing
  its unrelated desktop-tool sprawl.
- **Live resources.** `hyprland://windows`, `hyprland://workspaces`,
  `hyprland://monitors`, `hyprland://config` for clients that subscribe.
- **Stale-signature proof.** If `HYPRLAND_INSTANCE_SIGNATURE` points at a dead
  session, hyprmcp discovers the live instance from `$XDG_RUNTIME_DIR/hypr`
  and targets it with `hyprctl -i`.

## 🚀 Quick Start

### 1. Clone the repository

```bash
git clone https://github.com/stefanoamorelli/hyprmcp.git
cd hyprmcp
```

### 2. Install

```bash
pip install -e .
# or run without installing:
uv run --with mcp python -m hyprmcp.server
```

Requires `hyprctl` on PATH (ships with Hyprland) and, for screenshots, `grim`.

### 3. Register with your MCP client

For example, in Claude Desktop, modify the `claude_desktop_config.json` file:

```json
"hyprmcp": {
  "command": "uv",
  "args": ["run", "--with", "mcp", "python", "-m", "hyprmcp.server"],
  "env": {}
}
```

`HYPRLAND_INSTANCE_SIGNATURE` is **not** required — the server discovers the
live Hyprland instance automatically. Set it only if you run multiple
compositor sessions and want to pin one.

## 🧰 Available Tools

### Observation (read-only)

| Tool | Description |
|------|-------------|
| `hypr_doctor` | Connection health: instance discovery, sockets, version, dispatch mode, binaries |
| `hypr_describe` | One-call snapshot: monitors + workspaces + windows + active window + cursor |
| `hypr_list_windows` | List windows, filterable by workspace/monitor |
| `hypr_get_window` | One window by selector |
| `hypr_list_workspaces` | Workspaces with window counts |
| `hypr_list_monitors` | Monitors with geometry, scale, refresh |
| `hypr_cursor` | Cursor position (global logical coords) |
| `hypr_get_option` | Read a config option |
| `hypr_version` | Version + dispatch mode |
| `hypr_screenshot` | grim capture (monitor/window/region) + coordinate mapping |
| `hypr_wait_for` | Block until a compositor IPC event fires |
| `hypr_recent_events` | Recent IPC events (diagnostics) |

### Action

| Tool | Description |
|------|-------------|
| `hypr_focus_window` | Focus by selector |
| `hypr_focus_direction` | Move focus l/r/u/d |
| `hypr_close_window` | Graceful close (app may prompt to save) |
| `hypr_kill_window` | Force-kill by selector |
| `hypr_move_window` | Move window to a workspace |
| `hypr_set_workspace` | Switch workspace |
| `hypr_toggle` | Toggle floating / fullscreen / pin / pseudotile |
| `hypr_resize_window` | Resize to exact pixels |
| `hypr_move_cursor` | Pixel-exact cursor positioning (handoff to click tools) |
| `hypr_send_shortcut` | Send a key combo (bypasses user keybinds) |
| `hypr_dispatch` | Raw dispatch: Lua expression (0.55+) or argv (older), allowlisted |
| `hypr_batch` | Multiple dispatches in one call |
| `hypr_set_option` | Set a config option at runtime; records the previous value |
| `hypr_rollback_list` | List recorded compositor mutations |
| `hypr_rollback` | Undo a recorded option change by ID or undo the latest N changes |

### Resources

`hyprland://windows` · `hyprland://workspaces` · `hyprland://monitors` · `hyprland://config`

## ⚙️ Configuration (environment)

| Variable | Default | Effect |
|---|---|---|
| `HYPRLAND_INSTANCE_SIGNATURE` | auto-discovered | Pin a specific compositor instance |
| `HYPRMCP_READONLY` | off | `1`/`true` exposes observation tools only |
| `HYPRMCP_DISPATCH` | `allowlist` | `full` disables the dispatch allowlist |
| `HYPRMCP_DISPATCH_ALLOW` | — | Comma list of extra dispatchers to allow |
| `HYPRMCP_SCREENSHOT` | `file` | `inline` embeds base64 image in the result |

## 💡 Example Usage

**User Prompt:** "What's open and where?"

**Agent:** calls `hypr_describe` → gets the full desktop in one compact result.

**User Prompt:** "Move Firefox to workspace 3."

**Agent:** `hypr_move_window(selector="firefox", workspace="3")` — resolved via
native selector, dispatched as `hl.dsp.window.move({ workspace = "3", window = … })`
on 0.55+, legacy argv below.

**User Prompt:** "Click the send button in that chat app."

**Agent:** `hypr_screenshot(window="…")` → reads the coordinate mapping →
`hypr_move_cursor(x, y)` → hands the click to the computer-use tool.

## 🛠️ Development

```bash
pip install -e ".[dev]"
python -m hyprmcp.server   # stdio server
```

Run the server manually to smoke-test against a live compositor:

```bash
hypr_doctor   # via any MCP client, or:
python -c "from hyprmcp.server import mcp; import asyncio; \
  print(asyncio.run(mcp.call_tool('hypr_doctor', {})))"
```

## 📚 References

- [Hyprland Documentation](https://wiki.hyprland.org/)
- [Hyprland IPC / Dispatchers](https://wiki.hyprland.org/IPC/)
- [Model Context Protocol](https://github.com/modelcontextprotocol)
- [Python MCP SDK](https://github.com/modelcontextprotocol/python-sdk)

## 📜 License

[MIT License](LICENSE) © 2025 Stefano Amorelli