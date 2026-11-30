# kitty-mux

Turn [Kitty](https://sw.kovidgoyal.net/kitty/) into a full **tmux-grade terminal workbench** with persistent local/remote [zmx](https://github.com/neurosnap/zmx) workspaces, instant in-window session switching, Vi-style scrollback & copy mode, pane move/join/break, an extensible Catppuccin Mocha status bar with live async telemetry, AI agent status badges & desktop notifications, session autosave with command prefill, and a dynamic floating hotkeys cheatsheet.

## Features

- **Persistent workspaces (`kmux` + `zmx`) & instant in-window session switching**:
  - **Multi-session OS windows (0 ms switching)**: Load multiple workspaces (even across different hosts) into the same Kitty OS window via Kitty 0.51 native sessions + `tab_bar_filter session:~`, keeping local scrollback intact with zero SSH reconnects.
  - **Tmux `prefix+s`-style live tree (`Cmd+S`)**: Floating `kitten panel` TUI (`kmux`) showing all active OS windows, nested `zmx` + unmanaged local sessions, per-session color pool + inline `c` color picker, and direct switch/attach/detach/rename/kill actions.
  - **Native `zmx` labels & orphan pruning**: Every pane is named `kmux_<ws_id>_p<N>` and labeled `managed_by=kmux ws_id=<ws_id>` in `zmx` (`ZMX_NO_DETACH_KEY=1`), with `kmux <host> prune` to clean up orphaned sessions.
  - **Single-client hand-off**: Layouts persist atomically in `~/.local/state/kitty-mux/workspaces/<id>.json`; claiming from another machine transitions the previous client's session into a `"Taken over"` reconnect screen.
- **Vi-style scrollback & copy mode (`copy_mode.py`)**:
  - Zero-dependency Catppuccin Mocha overlay (`Cmd+Opt+C` at top-left, `Cmd+/` direct incremental `/` search) with ANSI color preservation, `v`/`V`/`Ctrl-V` selection, `y`/`Y` clipboard yank, `u`/`d` half-page scroll, and `w`/`b`/`e`/`gg`/`G` motions.
- **Pane move / join / break**:
  - `Cmd+B` → `<` / `>` joins a pane into the previous/next tab within the active session, `Cmd+B` → `!` breaks a pane into its own tab, and `Cmd+Opt+M` opens modal `move_pane` mode (`h/j/k/l` far-edge move, `<`/`>`, `!`).
- **Extensible Catppuccin Mocha bottom tab/status bar**:
  - Far-left OS / workspace pill with per-session color pool accents, multi-session dots (`•◦`), distro icons, and hidden-session alert badges.
  - Per-tab badges for pane zoom (`stack` layout), terminal activity, bells, unread OSC 99 notifications, and live AI agent states (`✦` running, `✧` idle, `?` needs input, `✔` done, `✖` error).
  - Right-aligned live **CPU / RAM / Disk** telemetry tray for both local and remote SSH hosts.
  - **External extensibility outside this repo**: Customize host aliases/colors/rules in `~/.config/kitty/kitty_mux.toml` and drop custom tab-bar chips, async pollers, or custom kitten actions into `~/.config/kitty/kitty_mux.d/*.py`.
- **AI Agent Status & Alert Jumping**:
  - Built-in lifecycle hook ([`hooks/kitty_agent_hook.py`](hooks/kitty_agent_hook.py)) for Antigravity CLI (`agy`) emitting `OSC 1337 SetUserVar=agent_status` + unfocused `OSC 99` desktop notifications (with tmux fallback).
  - `next_alert` action cycles focus directly to any tab/pane with unread notifications, bells, or `done`/`needs_input`/`error` agent alerts.
- **Dynamic Floating Hotkeys Cheatsheet (`Cmd+?`)**:
  - Parses `~/.config/kitty/kitty.conf` (including `include`d files) dynamically into a 1–2 column Catppuccin Mocha card TUI with live `/` filtering and plugin hotkey descriptions.
- **Session Autosave & Command Prompt Prefill**:
  - Periodically autosaves `~/.config/kitty/last.kitty-session` and snapshots each local pane's running foreground command, then prefills commands safely at the restored shell prompt without auto-executing.
- **Remote URL Opener (`OSC 1337`)**:
  - Opens validated `http(s)://` URLs emitted via `OSC 1337 SetUserVar=open_url` (e.g., `kitty-open-url https://...` over SSH).

---

## Installation

### Option 1: Standalone (macOS / Linux / manual setup)

```bash
git clone https://github.com/kafailao0/kitty-mux.git ~/.config/kitty/kitty_mux
~/.config/kitty/kitty_mux/install.sh
# Or also create a `sp` compatibility symlink alongside `kmux`:
# ~/.config/kitty/kitty_mux/install.sh --sp-alias
```

`install.sh` will:
1. Symlink `~/.local/bin/kmux` -> `~/.config/kitty/kitty_mux/kmux.py`.
2. Create the thin `~/.config/kitty/tab_bar.py` shim (`from kitty_mux.tab_bar import draw_tab`) if one doesn't already exist.

### Option 2: With [chezmoi](https://www.chezmoi.io/)

Add to `.chezmoiexternal.toml`:

```toml
[".config/kitty/kitty_mux"]
    type = "git-repo"
    url = "https://github.com/kafailao0/kitty-mux.git"
    refreshPeriod = "168h"
```

Create a thin `private_dot_config/kitty/tab_bar.py` shim in your chezmoi repo:

```python
"""Kitty custom tab bar entrypoint delegating to kitty_mux."""

import sys
from kitty.constants import config_dir

if config_dir not in sys.path:
    sys.path.insert(0, config_dir)

from kitty_mux.tab_bar import draw_tab  # noqa: F401
```

And a CLI wrapper at `dot_local/bin/executable_kmux` (and optional `executable_sp`):

```python
#!/usr/bin/env python3
import os, runpy, sys
script = os.path.expanduser('~/.config/kitty/kitty_mux/kmux.py')
if not os.path.exists(script):
    print(f'kmux: plugin script not found at {script}', file=sys.stderr)
    sys.exit(1)
runpy.run_path(script, run_name='__main__')
```

---

## Kitty Configuration (`~/.config/kitty/kitty.conf`)

Include the bundled [`kitty_mux.conf`](kitty_mux.conf) (which wires the watcher, `tab_bar_filter session:~`, splits, session switching, `kmux`, Vi copy mode, and pane move/join/break shortcuts), and add any per-machine overrides below it:

```conf
# Remote control (required for floating `kmux` popup and workspace hand-off)
allow_remote_control socket-only
listen_on unix:/tmp/kitty-{kitty_pid}       # macOS (or unix:${XDG_RUNTIME_DIR}/kitty on Linux)

# Session restore
restore_session_after_logout yes
startup_session ~/.config/kitty/last.kitty-session

# kitty-mux defaults & keybindings
include kitty_mux/kitty_mux.conf
```

*(On Linux, you can override `cmd+...` bindings with `super+...` below the `include` line.)*
map super+shift+w     kitten kitty_mux/kitten.py detach_workspace

# Prefix shortcuts (tmux-style Super+B / Cmd+B -> <key>)
map super+b>h         kitten kitty_mux/kitten.py split left
map super+b>j         kitten kitty_mux/kitten.py split down
map super+b>k         kitten kitty_mux/kitten.py split up
map super+b>l         kitten kitty_mux/kitten.py split right
map super+b>shift+h   kitten kitty_mux/kitten.py split_full left
map super+b>shift+j   kitten kitty_mux/kitten.py split_full down
map super+b>shift+k   kitten kitty_mux/kitten.py split_full up
map super+b>shift+l   kitten kitty_mux/kitten.py split_full right
map super+b>p         kitten kitty_mux/kitten.py pick
map super+b>b         kitten kitty_mux/kitten.py toggle_bar
map super+b>s         kitten kitty_mux/kitten.py save_session
map super+b>x         kitten kitty_mux/kitten.py reset_ssh
map super+b>?         kitten kitty_mux/kitten.py hotkeys
map super+b>/         kitten kitty_mux/kitten.py hotkeys
map super+b>shift+r   kitten kitty_mux/kitten.py reload_config
```

### SSH `ControlMaster` Setup (Recommended for Remote Telemetry & Fast Splits)

In `~/.ssh/config`, enable persistent multiplexing for your remote hosts so panes, `kmux`, and live telemetry all share a single SSH connection:

```sshconfig
Host devbox
    HostName devbox.example.com
    ControlMaster auto
    ControlPath ~/.ssh/cm-%C
    ControlPersist 10m
    ServerAliveInterval 15
```

---

## Shell Integration

Source the companion script for your shell (on both local and remote hosts) to report `OSC 7` CWDs, remote OS icons, `shpool` context, `KITTY_TTY`, and helper commands (`kitty-notify`, `kitty-open-url`, `spls`, `spkill`, `spdetach`):

- **Fish**: symlink or source `~/.config/kitty/kitty_mux/shell/kitty_mux.fish` in `~/.config/fish/conf.d/`
- **Zsh** (`~/.zshrc`):
  ```zsh
  [[ -r ~/.config/kitty/kitty_mux/shell/kitty_mux.zsh ]] && source ~/.config/kitty/kitty_mux/shell/kitty_mux.zsh
  ```
- **Bash** (`~/.bashrc`):
  ```bash
  [ -r ~/.config/kitty/kitty_mux/shell/kitty_mux.bash ] && source ~/.config/kitty/kitty_mux/shell/kitty_mux.bash
  ```

---

## Installing Antigravity CLI (`agy`) Agent Hooks

`kitty-mux` ships with [`hooks/kitty_agent_hook.py`](hooks/kitty_agent_hook.py) so `agy` automatically updates tab badges (`✦` running, `✧` idle, `?` needs input, `✔` done, `✖` error) and fires unfocused desktop notifications (with `next_alert` jumping).

1. **Install or reference the hook script** (either point directly to `~/.config/kitty/kitty_mux/hooks/kitty_agent_hook.py` or symlink it to `~/.gemini/antigravity-cli/kitty_agent_hook.py`):

   ```bash
   mkdir -p ~/.gemini/antigravity-cli
   ln -sf ~/.config/kitty/kitty_mux/hooks/kitty_agent_hook.py ~/.gemini/antigravity-cli/kitty_agent_hook.py
   ```

2. **Add the hook definitions to `~/.gemini/config/hooks.json`**:

   ```json
   {
     "kitty-mux-agent-status": {
       "PreInvocation": [
         {
           "type": "command",
           "command": "python3 ~/.config/kitty/kitty_mux/hooks/kitty_agent_hook.py pre_invocation"
         }
       ],
       "PreToolUse": [
         {
           "matcher": "ask_.*",
           "hooks": [
             {
               "type": "command",
               "command": "python3 ~/.config/kitty/kitty_mux/hooks/kitty_agent_hook.py pre_tool_use"
             }
           ]
         }
       ],
       "PostToolUse": [
         {
           "matcher": "ask_.*",
           "hooks": [
             {
               "type": "command",
               "command": "python3 ~/.config/kitty/kitty_mux/hooks/kitty_agent_hook.py post_tool_use"
             }
           ]
         }
       ],
       "Stop": [
         {
           "type": "command",
           "command": "python3 ~/.config/kitty/kitty_mux/hooks/kitty_agent_hook.py stop"
         }
       ]
     }
   }
   ```

3. **Enable shell integration** (above) so `KITTY_TTY` is exported — this allows detached `agy` hook processes (and remote SSH/`shpool` sessions) to write OSC sequences back to the exact owning Kitty pane.

> **Using another AI CLI (Claude Code, Codex, etc.)?** Any tool can participate in `kitty-mux` tab badges by emitting `OSC 1337 SetUserVar=agent_status=<base64(running|idle|needs_input|done|error)>` terminated with ST (`\x1b\\`).

---

## CLI Usage (`kmux`)

```bash
kmux                              # Open interactive Workspace TUI
kmux local                        # Open Workspace TUI for this machine (local shpool)
kmux local ls                     # List local workspaces on this machine
kmux devbox                       # Open Workspace TUI for SSH host "devbox"
kmux devbox ls                    # List workspaces on devbox
kmux devbox new work              # Create & open workspace "work" in a new Kitty window
kmux devbox work                  # Attach (or create) workspace "work"
kmux devbox rename work prod      # Rename workspace "work" -> "prod"
kmux devbox kill work             # Kill workspace and all its remote shpool sessions
kmux devbox kill --all            # Kill all workspaces on devbox
kmux devbox reset                 # Reset SSH ControlMaster & stale sockets
```

---

## Per-Machine Customization & External Plugins

Keep machine-specific or work-specific config **completely outside** this git repository using two extension points:

### 1. Declarative Config: `~/.config/kitty/kitty_mux.toml`

See [`examples/kitty_mux.toml.example`](examples/kitty_mux.toml.example) for all options:
- `[features]`: toggle `workspaces`, `telemetry`, `session_prefill`, `open_url` individually.
- `[statusbar.host_aliases]` & `[statusbar.host_colors]`: shorten long hostnames and pin Catppuccin accent colors per host.
- `[statusbar]`: `home_dirs`, `path_workspace_patterns` (regex with 1 capture group), `auto_hide_patterns`, `agent_commands`.
- `[session_prefill.resume_commands]`: bare commands rewritten on restore (e.g. `agy = "agy -c"`).
- `[hotkeys.descriptions]`: custom hotkey descriptions for the hotkeys cheatsheet popup.

### 2. External Python Plugins: `~/.config/kitty/kitty_mux.d/*.py`

Drop any `.py` file into `~/.config/kitty/kitty_mux.d/` (loaded in alphabetical order and hot-reloaded on `kitten kitty_mux/kitten.py reload_config`). Each plugin may define any subset of:

| Export | Purpose |
| :--- | :--- |
| `get_right_pills(ctx)` | Return custom right-tray status bar chips: `[{'order': 40, 'segments': [(text, fg_rgb, bold)], 'bg': bg_rgb}]`. Built-in pills use `order=10` (alerts) and `order=20` (sysstat); higher `order` values render further right and survive narrow windows longest. |
| `get_left_pills(ctx)` | Return extra left-side chips rendered immediately after the workspace chip. |
| `on_load(boss, data)` | Called once when Kitty loads (and again on `reload_config`). |
| `on_tick(boss, active_hosts)` | Called every 2s from the watcher timer; return `True` to trigger a tab-bar redraw. |
| `on_quit(boss, window, data)` | Cleanup hook when Kitty quits cleanly. |
| `on_focus_change(boss, window, data)` / `on_set_user_var(boss, window, data)` | Optional watcher event hooks; return `True` to mark tab bars dirty. |
| `handle_action(action, args, target_window_id, boss)` | Handle custom `kitten kitty_mux/kitten.py <action>` shortcuts. Return `True` if handled. |
| `HOTKEY_DESCRIPTIONS` | `dict[str, tuple[category, description, sort_order]]` merged into `hotkeys_panel.py`. |

`ctx` passed to `get_right_pills` / `get_left_pills` includes `os_window_id`, `active_window`, `remote_host`, `is_local`, `telemetry`, `palette` (Catppuccin Mocha `as_rgb` color map), `config`, and `helpers` (`as_rgb`, `ssh_bin`, `is_control_master_alive`). Background threads can trigger redraws safely via `kitty_mux.plugins.mark_tab_bars_dirty()`.

See [`examples/custom_chip_plugin.py`](examples/custom_chip_plugin.py) for a complete, ready-to-adapt template (async local/SSH poller + statusbar chip + custom refresh action).

### 3. Floating Popup Theme Override

Floating panels (`kmux` picker & hotkeys cheatsheet) automatically load `~/.config/kitty/popup.conf` if present, otherwise they fall back to `kitty_mux/popup.conf` (which also `globinclude`s `~/.config/kitty/popup_local.conf`).
