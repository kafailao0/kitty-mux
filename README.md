# kitty-mux

Turn [Kitty](https://sw.kovidgoyal.net/kitty/) into a full **tmux-grade terminal workbench** with persistent local/remote [zmx](https://github.com/neurosnap/zmx) workspaces, instant in-window session switching, Vi-style scrollback & copy mode, pane move/join/break, an extensible Catppuccin Mocha status bar with live async telemetry, AI agent status badges & desktop notifications, session autosave with command prefill, and a dynamic floating hotkeys cheatsheet.

![kitty-mux workbench with splits, pinned icon tabs, AI agent badges, and live telemetry](assets/workbench.png)

## Screenshots

### Workspace & Session Picker (`Cmd+S`)
Group sessions by host or OS window (`v`), expand nested tabs inline (`Space`), jump across local and remote SSH `zmx` workspaces, reorder sessions (`K`/`J`), assign colors (`c`), and view disconnected SSH hosts in one place.

![kmux floating workspace picker grouped by host](assets/workspace-picker.png)

### Vi-Style Scrollback & Copy Mode (`Cmd+Shift+C` / `Cmd+/`)
Zero-dependency overlay inside any pane with ANSI color preservation, incremental `/` search match highlighting, character/line/block visual selection (`v`/`V`/`Ctrl-V`), and clipboard yank (`y`/`Y`).

![Vi-style copy mode overlay with search highlights and visual line selection](assets/copy-mode.png)

### Dynamic Hotkeys Cheatsheet (`Cmd+?`)
Automatically parses your `~/.config/kitty/kitty.conf`, included files, and `--mode` leader tables into a filterable Catppuccin Mocha reference card.

![Dynamic floating hotkeys cheatsheet popup](assets/hotkeys.png)

## Features

- **Persistent workspaces (`kmux` + `zmx`) & instant in-window session switching**:
  - **Multi-session OS windows (0 ms switching)**: Load multiple workspaces (even across different hosts) into the same Kitty OS window via Kitty 0.51 native sessions + `tab_bar_filter session:~`, keeping local scrollback intact with zero SSH reconnects (`Cmd+E` cycles sessions within the active OS window, preserving each session's last active tab).
  - **Group-by-Host / Group-by-Window live picker (`Cmd+S`)**: Floating `kitten panel` TUI (`kmux`) grouping sessions by host or OS window (`v` toggle), with expandable nested tabs (`Space`/`l`/`Tab`), `/` fuzzy filter across hosts/sessions/tabs, session reorder (`K`/`J`), per-session color pool (`c`), context-sensitive move (`m`: session→OS window `1..9`/`n` or tab→session), and direct switch/attach/detach/rename/kill actions.
  - **Cross-session tab move (`Cmd+Shift+E` & `kmux` `m`)**: Move any live tab (zero-reconnect, preserving splits and pinned icon) to another session on the same host while keeping both workspace JSONs synced.
  - **Command-level post-reboot resurrect (`[resurrect]`)**: Automatically captures each `zmx` pane's root-shell CWD and foreground process; on a full host reboot wipe, auto-relaunches allowlisted/overridden commands (e.g., `nvim`, `claude --continue`, `codex resume --last`) inside an interactive login shell and prefills non-allowlisted foreground commands at the prompt via `zmx send` (never re-running on normal Kitty restarts).
  - **Native `zmx` labels & orphan pruning**: Every pane is named `kmux_<ws_id>_p<N>` and labeled `managed_by=kmux ws_id=<ws_id>` in `zmx` (`ZMX_NO_DETACH_KEY=1`), with `kmux-ui <host> prune` to clean up orphaned sessions.
  - **Single-client hand-off**: Layouts persist atomically in `~/.local/state/kitty-mux/workspaces/<id>.json`; claiming from another machine transitions the previous client's session into a `"Taken over"` reconnect screen.
- **Pinned icon tabs, dynamic badges & `goto` leader mode (`Cmd+G`)**:
  - Set `pin_icon`, `pin_badge`, `tab_badge`, `notify_priority` (`none` / `low` / `high`), and `notify_suppress` (`1`) via `kmux set-var` or `OSC 1337 SetUserVar` to render compact Nerd Font icon pills with live unread/countdown badges and close-confirmation protection (`Cmd+W`).
  - Persists `pin_icon` in workspace JSON across detach/reattach; define `[goto]` entries in `kitty_mux.toml` (`icon`, `title_regex`, `label`, plus optional `action` or fallback `cmd`/`host`/`launch_type`/`cwd`/`workspace`) to jump straight to pinned tabs across all sessions and OS windows and auto-populate the hotkeys cheatsheet (`Cmd+B ?`).
- **Single-tunnel multiplexed SSH transport (`[transport]` = `"mux"`, opt-in)**:
  - Runs 1 local `mux_bridge.py` daemon per user maintaining a **single** persistent SSH pipe (`kmux-relay stdio`, lightweight Rust binary deployed via `kmux-ui <host> install-mux`) per remote host while keeping `zmx` as the crash-isolated PTY owner per pane.
  - **Multiplexed data plane**: ~4–5× faster warm tab/split opens, ~50% lower per-pane local RAM, 1 shared `-R` `kmux-ctl` forward per host, 4-tier priority scheduling with 128 KiB per-stream credit flow control, an automatic slow-stream / RSS circuit breaker (recycles bloated or stalled `zmx attach` clients in-place to free `zmx` backpressure queues without disturbing the underlying session), configurable `PING`/`PONG` watchdog (roaming-proxy friendly via `ping_kill = false`), progressive backoff with auto-pause on prolonged disconnect or auth failures, and in-place disconnect banners that never flood scrollback.
  - **Multiplexed control plane**: Opportunistically routes status-bar `metrics` (native Rust `/proc` + `statvfs` + workspace owners), `session_cwds`, `zmx list`/`kill`, `pane-vars` persistence, workspace JSON sync, and external plugin `run_remote_cmd()` calls over the same single tunnel with zero background `ssh` spawns, falling back transparently to `ssh` when no tunnel is connected (never waking sleeping hosts).
  - Seamless coexistence with legacy `ssh.py` panes (even inside the same workspace/tab) and automatic fallback if `kmux-relay` isn't installed. Inspect live tunnels with `kmux-ui mux-status`.
- **Host-scoped pane CLI, cross-host bridge & raw-SSH attach picker (`kmux`)**:
  - Zero-dependency standalone CLI installed to `~/.local/bin/kmux` via `kmux-ui <host> install-cli`, over a host-scoped SSH reverse-forwarded Unix socket (`$XDG_RUNTIME_DIR/kmux-ctl.sock`), enabling scripts, editors, and AI agents to inspect/drive sibling panes (`hosts`, `ls --all [--with-status] --json`, `attach [query]`, `capture --ansi/--screen`, `send --no-enter`, `wait`, `new-tab [--location after|before|first|last] [--target SESSION]`, `split [--zoom]`, `overlay [--in-pane | --in-tab] [--columns N|P%] [--lines N|P%] --wait`, `focus`, `close`, `set-var`, `screenshot`).
  - **Bidirectional cross-host pane bridge (`--host <host>`)**: Pass `--host local` or `--host <host_or_alias>` to `ls`, `capture`, `send`, `wait`, `screenshot`, or `ping` (plus optional UI ops via `[ctl] allow_ops`) to coordinate across local and remote panes through Kitty. Remote callers are strictly host-scoped by default and opt into target hosts via `[ctl.allow_hosts]` in `kitty_mux.toml`.
  - **Bare `kmux` / `kmux attach`** (alias `kmux a`): built-in zero-dependency fuzzy TUI with live screen preview (`zmx history --screen`) and detach-back-to-picker loop (`Ctrl+\`) for raw-SSH clients (e.g., phone/tablet without Kitty) to browse and attach to workspaces/tabs/panes by friendly name.
- **Vi-style scrollback & copy mode (`copy_mode.py`)**:
  - Zero-dependency Catppuccin Mocha overlay (`Cmd+Shift+C` / `Cmd+B [` at top-left, `Cmd+/` direct incremental `/` search) with ANSI color preservation, `v`/`V`/`Ctrl-V` selection, `y`/`Y` clipboard yank, `r`/`R` run selection (`r` opens a new bottom split, `R` opens a new tab on the same host/workspace/CWD and prefills the visual selection without pressing Enter, using bracketed paste for multi-line text), `u`/`d` half-page scroll, and `w`/`b`/`e`/`gg`/`G` motions.
- **Pane move / join / break & one-shot prefix mode (`Cmd+M` / `Cmd+B`)**:
  - `Cmd+M` opens modal `move_pane` mode: `h/j/k/l` moves the active pane beside a chosen target pane (auto-picking on 2 panes, or flashing Kitty's visual pane selector `1`–`9`/click on 3+ panes), `H/J/K/L` moves the pane to a full-tab outer edge, `,`/`.` (or `<`/`>`) joins into the previous/next tab, `1`–`9` joins directly into tab 1..9 of the current session, `t` opens the fuzzy target-tab picker (`move pane → tab:`, same host across sessions/OS windows with atomic workspace sync), and `n` breaks a pane into a new tab.
  - `Cmd+B` enters a one-shot Kitty keyboard mode (highlighting the workspace chip yellow + `󰌌 prefix` on the right tray) for splits (`h/j/k/l` and `H/J/K/L`), break pane (`!`), resize mode (`r`), popup shell (`p`), and link picker (`o`).
- **Extensible Catppuccin Mocha bottom tab/status bar**:
  - Far-left OS / workspace pill with per-session color pool accents, multi-session dots (`•◦`), distro icons, and keyboard-mode indicator.
  - Per-tab badges for pane zoom (`stack` layout), terminal activity, bells, unread OSC 99 notifications, and live AI agent states (`✦` running, `✧` idle, `?` needs input, `✔` done, `✖` error).
  - Right-aligned global alert pill (`󰂚 ✦N ✔N ?N ✖N N N`, aggregated across all Kitty OS windows and workspaces) + live **CPU / RAM / Disk** telemetry tray for both local and remote SSH hosts.
  - **External extensibility outside this repo**: Customize host aliases/colors/rules in `~/.config/kitty/kitty_mux.toml` and drop custom tab-bar chips, async pollers, or custom kitten actions into `~/.config/kitty/kitty_mux.d/*.py`.
- **AI Agent Status, Alert Jumping (`Cmd+D`), Per-Tab Notification Modes (`Cmd+Shift+D`) & Agent Macros (`Cmd+A`)**:
  - Native **OSC 7501** (`program_status`, Kitty ≥ 0.51) support for agent badges and unfocused desktop notifications, plus a built-in lifecycle hook ([`hooks/kitty_agent_hook.py`](hooks/kitty_agent_hook.py)) emitting OSC 7501 (with tmux fallback).
  - `Cmd+D` (`next_alert`) cycles globally across all tabs, splits, workspaces, and Kitty OS windows — prioritizing High-tier alerts (`needs_attention`, unread OSC 99 notifications, `done`/`needs_input`/`error` agents, `0m`/`now` pinned countdowns, `notify_priority=high`) before Low-tier items (`running` agents, numeric `pin_badge`, `tab_badge`, `notify_priority=low`).
  - `Cmd+Shift+D` (`toggle_notify_mode`) cycles the current tab through `regular` → `muted` (`notify_suppress=1`, immediately clearing active alerts) → `always in alert cycle` (`notify_priority=low`) → `regular`, persisting durably to per-session `pane-vars` across Kitty restarts and SSH reconnects.
  - `Cmd+A` enters one-shot `agent` mode for Vi-mode AI CLI prompt macros (`n` runs `/new` preserving any draft and re-entering Insert mode; `g` prepends `/grill-me `). Extend with additional `map --mode agent <key> ...` lines in `kitty.conf`.
- **Built-in & Configurable Vimium Link Picker (`Cmd+O`) + Per-Host Browser Routing (`[open_url]`)**:
  - `Cmd+O` / `Cmd+B` → `o` dispatches per-host link picker commands configured in `[link_picker.hosts]`, falling back by default to the built-in zero-dependency client-side Vimium link picker (`link_picker.py`) on any local or remote host: dims the visible pane, underlines OSC 8 hyperlinks, plain/wrapped URLs, Markdown links, and `file:line` paths by semantic category, assigns bottom-up prefix-free home-row hints (`y`/`Y` copy, `w` browser, `Shift` new tab, `Tab`/`/` searchable list modal with clickable OSC 8 rows), and opens files in `nvim` on the pane's host.
  - Hooks `boss.open_url` so mouse clicks (`Shift+click`, plain click), `kitten hints`, and `OSC 1337 SetUserVar=open_url` all route through per-host / per-URL-pattern opener commands in `[open_url]` (e.g., separate work vs. personal browser profiles).
- **Dynamic Floating Hotkeys Cheatsheet (`Cmd+?`)**:
  - Parses `~/.config/kitty/kitty.conf` (including `include`d files and `--mode` leader tables) dynamically into a 1–2 column Catppuccin Mocha card TUI with live `/` filtering and plugin hotkey descriptions.
- **Session Autosave & Command Prompt Prefill**:
  - Periodically autosaves `~/.config/kitty/last.kitty-session` and snapshots each local pane's running foreground command, then prefills commands safely at the restored shell prompt without auto-executing.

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

And install the local `kmux` CLI (plus `kmux-ui` client workspace CLI symlink and `~/.agents/skills/kmux/SKILL.md`):

```bash
python3 ~/.config/kitty/kitty_mux/kmux.py local install-cli
```

---

## Kitty Configuration (`~/.config/kitty/kitty.conf`)

Include the bundled [`kitty_mux.conf`](kitty_mux.conf) (which wires the watcher, `tab_bar_filter session:~`, splits, session switching, `kmux`, Vi copy mode, and pane move/join/break shortcuts), and add any per-machine overrides below it:

```conf
# Per-OS control socket (remote control & session restore are enabled in kitty_mux.conf)
listen_on unix:/tmp/kitty-{kitty_pid}                 # macOS
# listen_on unix:${XDG_RUNTIME_DIR}/kitty-{kitty_pid}  # Linux

# kitty-mux defaults & keybindings
include kitty_mux/kitty_mux.conf
```

*(On Linux, you can override `cmd+...` bindings with `super+...` below the `include` line.)*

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

### Opt-In Single-Tunnel Multiplexed Transport (`mux`)

To multiplex all panes and background control-plane RPCs (telemetry, workspace sync, `zmx` ops, plugin probes) for a host over a single SSH pipe:

1. Install the Rust relay on the remote host (downloads the SHA-256 verified prebuilt static binary from GitHub Releases for Linux `x86_64`/`aarch64`, falling back to remote `cargo build` if unavailable — pass `--from-source` to force a remote build):
   ```bash
   kmux-ui devbox install-mux
   ```
2. Opt the host into `mux` in `~/.config/kitty/kitty_mux.toml`:
   ```toml
   [transport]
   default = "ssh"

   [transport.hosts]
   devbox = "mux"
   ```
3. Check live tunnel status, RTT, and RPC counts anytime with `kmux-ui mux-status` (or revert to `"ssh"` anytime with zero disruption to running `zmx` sessions).

### Declarative `Cmd+G` Jump Table (`[goto]` in `kitty_mux.toml`)

Define `Cmd+G <key>` shortcuts declaratively in `~/.config/kitty/kitty_mux.toml` (auto-reloaded on save and auto-populated in `hotkeys_panel.py`):

```toml
[goto]
# Jump to a pinned tab by pin_icon, title/workspace label (`title_regex`), or pane CWD (`cwd_regex`)
# Optional `host` (alias, `"local"`, or glob like `"*.example.com"`) scopes matches; `workspace` prefers that workspace
m = { icon = "󰇮", title_regex = "^mail([·(].*)?$", label = "mail" }
D = { icon = "", title_regex = "^dev$", cwd_regex = "/dev(/|$)", label = "dev", host = "devbox" }

# Jump if open, otherwise launch `cmd` (attaches to an open workspace on `host` for tab launches)
n = { icon = "󰎚", title_regex = "^notes", label = "notes", cmd = "nvim ~/notes.md", host = "local", launch_type = "tab", cwd = "~" }

# Launch a transient overlay directly
t = { icon = "", label = "htop", cmd = "htop", host = "devbox", launch_type = "overlay" }

# Dispatch any built-in or plugin (`kitty_mux.d/*.py`) kitten action
p = { icon = "󰓅", label = "workspaces", action = "pick" }

# Per-OS-window overrides keyed by host (exact, alias, "local", glob) or "host:workspace".
# Entries omit `host`/`workspace` to inherit the scope selector, and set `k = false` to unbind a global key.
[goto.hosts.personal]
m = { icon = "󰇮", title_regex = "^mail([·(].*)?$", label = "personal mail" }

[goto.hosts."devbox:alt"]
m = { icon = "󰇮", title_regex = "^mail([·(].*)?$", label = "alt mail" }
```

*(Any explicit `map --mode goto <key> ...` placed below `include kitty_mux/kitty_mux.conf` in `kitty.conf` continues to work and takes precedence.)*

---

## Shell Integration

Source the companion script for your shell (on both local and remote hosts) to report `OSC 7` CWDs, `KITTY_TTY`, and helper commands (`kitty-notify`, `kitty-open-url`):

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

3. **Enable shell integration** (above) so `KITTY_TTY` is exported — this allows detached `agy` hook processes (and remote SSH/`zmx` sessions) to write OSC sequences back to the exact owning Kitty pane.

> **Using another AI CLI (Claude Code, Codex, etc.)?** Any tool can participate in `kitty-mux` tab badges and unfocused desktop notifications by emitting native `OSC 7501` (`\x1b]7501;state=working|blocked|done|error|idle|clear\x1b\\`, with optional `kind=permission|question|auth`, `app=...`, and base64-encoded `title`/`msg`).

---

## CLI Usage (`kmux` & `kmux-ui`)

### Pane Control & Raw-SSH Attach (`kmux`, available on client and remote hosts)

```bash
kmux                              # Interactive workspace/tab/pane attach picker on a TTY (Ctrl+\ loops back)
kmux attach [query]               # Same (attaches directly on unique match; alias: `kmux a`)
kmux hosts [--json]               # List reachable hosts & allowed cross-host ops via Kitty bridge
kmux ls [--all] [--with-status] [--host HOST] [--json]  # List panes (0-RTT local; --with-status merges Kitty OSC 7501 program_status)
kmux capture <session> [--host HOST] --lines 40 # Capture pane output via zmx history (or Kitty window)
kmux screenshot [target] [--host HOST] [--tab] [--tab-bar] [-o out.png] # Capture PNG screenshot from Kitty (works over SSH & for inactive tabs)
kmux send <session> [--host HOST] "pytest -q"   # Send input to pane PTY
kmux wait <session> [--host HOST] [--timeout 60] # Wait for a zmx task to complete
kmux split --dir right -- htop    # Open a split in Kitty via UI bridge
```

### Kitty Client Workspace & Host Admin (`kmux-ui`, Kitty client only)

```bash
kmux-ui                           # Open interactive Kitty Workspace TUI
kmux-ui local                     # Open Workspace TUI for this machine (local zmx)
kmux-ui local install-cli         # Install local `kmux` CLI, `kmux-ui` symlink, and agent skill
kmux-ui devbox                    # Open Workspace TUI for SSH host "devbox"
kmux-ui devbox ls                 # List workspaces on devbox
kmux-ui devbox new work           # Create & open workspace "work" in current Kitty window (add --os-window for new)
kmux-ui devbox work               # Attach (or create) workspace "work" in current Kitty window (add --os-window for new)
kmux-ui devbox rename work prod   # Rename workspace "work" -> "prod"
kmux-ui devbox kill work          # Kill workspace and all its remote zmx sessions
kmux-ui devbox kill --all         # Kill all workspaces on devbox
kmux-ui devbox prune              # Clean up orphaned kmux_* zmx sessions
kmux-ui devbox install-cli        # Deploy `kmux` CLI & agent skill to devbox
kmux-ui devbox install-mux        # Install Rust kmux-relay on devbox (prebuilt static release, or --from-source)
kmux-ui mux-status                # Show live mux_bridge single-tunnel status & RTT
kmux-ui devbox reset              # Reset SSH ControlMaster & stale sockets
```

---

## Per-Machine Customization & External Plugins

Keep machine-specific or work-specific config **completely outside** this git repository using two extension points:

### 1. Declarative Config: `~/.config/kitty/kitty_mux.toml`

See [`examples/kitty_mux.toml.example`](examples/kitty_mux.toml.example) for all options:
- `[features]`: toggle `workspaces`, `telemetry`, `session_prefill`, `open_url` individually.
- `[statusbar.host_aliases]` & `[statusbar.host_colors]`: shorten long hostnames and pin Catppuccin accent colors per host.
- `[statusbar]`: `home_dirs`, `path_workspace_patterns` (regex with 1 capture group), `agent_commands`.
- `[session_prefill.resume_commands]`: bare commands rewritten on restore (e.g. `agy = "agy -c"`).
- `[resurrect]`: `enabled`, `prefill_unlisted` (prefill non-allowlisted foreground commands at the prompt on post-reboot recovery), `preserve_env` (optional list of glob patterns for per-command environment variables added or overridden relative to the pane's base shell to restore as `KEY=VAL` prefixes), `commands` allowlist, and `[resurrect.overrides]` (exact name or `re:<pattern>` -> relaunch command).
- `[link_picker]`: `fallback` (`"builtin"` default client-side Vimium overlay, `"hints"`, or `"none"`), `mode` (`"background"` or `"overlay"`), `[link_picker.hosts]` (exact host, alias, or glob -> `"builtin"` or command template with `{session}`, `{cwd}`, `{host}`), and `[link_picker.modes]` (per-host launch mode override — `"overlay"` launches directly in a single-hop Kitty `--type=overlay` pane with a PTY).
- `[open_url]`: `default`, `[open_url.hosts]`, and `[open_url.url_patterns]` to route HTTP(S) URLs to different browser profiles/openers per host or domain.
- `[ssh]`: optional `ssh_bin` path override (or `KITTY_MUX_SSH_BIN` env var); on macOS defaults to `/usr/local/bin/ssh` when present, else `PATH` lookup.
- `[transport]`: opt-in single-tunnel multiplexed transport (`default = "ssh"`, `[transport.hosts]` exact/alias/glob map to `"mux"` or `"ssh"`, plus optional `[transport.mux]` / `[transport.mux."<host-or-glob>"]` tuning: `ping_kill`, `ping_interval`, `ping_timeout`, `ping_max_misses`, `server_alive_interval`, `server_alive_count_max`, `auto_reconnect_max_secs`, `auth_fail_pause_after`).
- `[ctl]`: opt-in cross-host `kmux --host <target>` access policy (`[ctl.allow_hosts]` maps trusted source hosts/aliases/globs to allowed target hosts, e.g. `"*.example.com" = ["local"]`; local callers may target any host by default while remote callers are strictly host-scoped unless listed; optional `allow_ops` extends the default `hosts`/`ping`/`ls`/`capture`/`send`/`wait`/`screenshot` set with UI ops like `focus`/`new_tab`/`split`/`overlay`/`close`/`set_var`, while `signal` always remains strictly local-only).
- `[hotkeys.descriptions]`: custom hotkey descriptions for the hotkeys cheatsheet popup, and `[[hotkeys.sources]]`: external Markdown cheatsheet files (`path`, optional `exclude_sections`, `tab_aliases`, and `auto_tabs` regex rules) rendered as additional tabs with unified `/` search and offline cache fallback.

### 2. External Python Plugins: `~/.config/kitty/kitty_mux.d/*.py`

Drop any `.py` file into `~/.config/kitty/kitty_mux.d/` (loaded in alphabetical order and hot-reloaded on `kitten kitty_mux/kitten.py reload_config`). Each plugin may define any subset of:

| Export | Purpose |
| :--- | :--- |
| `get_right_pills(ctx)` | Return custom right-tray status bar chips: `[{'order': 40, 'segments': [(text, fg_rgb, bold)], 'bg': bg_rgb}]`. Built-in pills use `order=10` (alerts) and `order=20` (sysstat); higher `order` values render further right (while alerts and keyboard-mode pills are preserved during narrow-window eviction). |
| `get_left_pills(ctx)` | Return extra left-side chips rendered immediately after the workspace chip. |
| `on_load(boss, data)` | Called once when Kitty loads (and again on `reload_config`). |
| `on_tick(boss, active_hosts)` | Called every 2s from the watcher timer; return `True` to trigger a tab-bar redraw. |
| `on_quit(boss, window, data)` | Cleanup hook when Kitty quits cleanly. |
| `on_focus_change(boss, window, data)` / `on_set_user_var(boss, window, data)` | Optional watcher event hooks; return `True` to mark tab bars dirty. |
| `handle_action(action, args, target_window_id, boss)` | Handle custom `kitten kitty_mux/kitten.py <action>` shortcuts. Return `True` if handled. |
| `HOTKEY_DESCRIPTIONS` | `dict[str, tuple[category, description, sort_order]]` merged into `hotkeys_panel.py`. |

`ctx` passed to `get_right_pills` / `get_left_pills` includes `os_window_id`, `active_window`, `remote_host`, `is_local`, `telemetry`, `palette` (Catppuccin Mocha `as_rgb` color map), `config`, and `helpers` (`as_rgb`, `ssh_bin`, `is_control_master_alive`, `is_host_connected`, `run_remote_cmd`). Background threads can trigger redraws safely via `kitty_mux.plugins.mark_tab_bars_dirty()`, and plugins can run remote probes over active `mux` tunnels (with automatic SSH `ControlMaster` fallback) via `helpers['run_remote_cmd'](host, cmd, mux_only=True)`.

See [`examples/custom_chip_plugin.py`](examples/custom_chip_plugin.py) for a complete, ready-to-adapt template (async local/SSH poller + statusbar chip + custom refresh action).

### 3. Floating Popup Theme Override

Floating panels (`kmux` picker & hotkeys cheatsheet) automatically load `~/.config/kitty/popup.conf` if present, otherwise they fall back to `kitty_mux/popup.conf` (which also `globinclude`s `~/.config/kitty/popup_local.conf`).
