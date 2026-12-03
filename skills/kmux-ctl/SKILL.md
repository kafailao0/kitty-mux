---
name: kmux-ctl
description: Control and inspect kitty-mux workspaces, tabs, and zmx panes via the `kmux-ctl` CLI. Use when running inside a kitty-mux managed session (`KMUX_MANAGED=1` or `ZMX_SESSION=kmux_*`) to list sibling panes, capture TUI output, send commands/input to panes, open splits/tabs/overlay popups in Kitty, or focus/close panes.
---

# `kmux-ctl` — Kitty-Mux Pane Introspection & UI Bridge

Use `kmux-ctl` whenever you are inside a `kitty-mux` (`zmx`-backed) terminal session (`KMUX_MANAGED=1` or `ZMX_SESSION` set) and need to inspect sibling panes, drive/test TUI apps, or open splits/tabs/overlays in Kitty.

## 1. 0-RTT Local Server-Side Commands (Work Even Headless / Detached)

These read workspace JSON + `zmx` + `/proc` locally on the server with zero network round-trip:

- **List panes in current workspace (or all workspaces on this host):**
  ```sh
  kmux-ctl ls              # current workspace
  kmux-ctl ls --all        # all workspaces on this host
  kmux-ctl ls --all --json # structured JSON (ws_id, tab_idx, session, cwd, fg_cmd, fg_pid, attached)
  ```
- **Interactive workspace/tab/pane attach picker (for raw SSH without Kitty):**
  ```sh
  kmux-ctl attach              # interactive fuzzy TUI + live screen preview (Ctrl+\ loops back)
  kmux-ctl attach dev          # attaches directly on unique match, or pre-fills filter
  kmux-ctl a --once --all      # short alias, include aux/stopped panes, exit after detach
  ```
- **Capture pane screen / scrollback (`zmx history`):**
  ```sh
  kmux-ctl capture <session> --lines 40
  kmux-ctl capture <session> --ansi --lines 60
  kmux-ctl capture <session> --screen
  kmux-ctl capture <session> --scrollback 200 --ansi
  ```
- **Send raw input / command to a pane (`zmx send`):**
  ```sh
  kmux-ctl send <session> "pytest -q"               # appends \r
  kmux-ctl send <session> --no-enter "@path:line "  # raw bytes, no \r
  printf '\x1b[200~hello\x1b[201~' | kmux-ctl send <session>  # stdin sent verbatim
  ```
- **Wait for a pane command to complete (`zmx wait`):**
  ```sh
  kmux-ctl wait <session>
  ```

## 2. Kitty UI Bridge Commands (Over SSH-Forwarded Unix Socket)

These talk to the attached Kitty client over `$KMUX_CTL_SOCK` (`$XDG_RUNTIME_DIR/kmux-ctl.sock`). All mutations are strictly scoped to the current host (across any session on that host).

- **Check bridge connectivity:**
  ```sh
  kmux-ctl ping
  ```
- **Open a split pane:**
  ```sh
  kmux-ctl split --dir right --cwd "$PWD" -- nvim file.py
  kmux-ctl split --edge top --bias 15 --dont-take-focus --ephemeral -- htop
  kmux-ctl split --dir down --wait -- bash -lc "make test"
  ```
- **Open a new tab:**
  ```sh
  kmux-ctl new-tab --cwd "$PWD" --title "logs" -- tail -f app.log
  ```
- **Open a modal overlay popup (optionally blocking until it closes):**
  ```sh
  kmux-ctl overlay --title "Review" --wait -- bash -lc "git diff | less -R"
  ```
- **Focus or close a pane/session on the same host:**
  ```sh
  kmux-ctl focus <session_or_ws>
  kmux-ctl close <session>
  ```
- **Set a Kitty `user_var` on a pane (triggers tab bar redraw):**
  ```sh
  kmux-ctl set-var agent_status running
  kmux-ctl set-var agent_status done --target <session>
  ```

## Tips for Live TUI Testing

1. Prefer `kmux-ctl ls --json` to discover target `<session>` names (e.g. `kmux_<ws>_p2`).
2. To test a TUI cleanly without disturbing the user's active pane, spawn an ephemeral split or overlay (`kmux-ctl split --dir right --dont-take-focus --ephemeral -- <cmd>`) or a managed `zmx` tab (`kmux-ctl new-tab --cwd "$PWD"`), then inspect output with `kmux-ctl capture <session> --lines 40` and clean up with `kmux-ctl close <session>`.
3. If `kmux-ctl ping` reports the socket is unavailable (e.g. client detached), 0-RTT commands (`ls`, `capture`, `send`, `wait`) still work normally.
