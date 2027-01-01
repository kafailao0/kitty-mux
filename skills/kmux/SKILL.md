---
name: kmux
description: Control and inspect kitty-mux workspaces, tabs, and zmx panes via the `kmux` CLI. Use when running inside a kitty-mux managed session (`KMUX_MANAGED=1` or `ZMX_SESSION=kmux_*`) or over raw SSH to list/attach panes, capture TUI text or PNG screenshots, send commands/input to panes, open splits/tabs/overlay popups in Kitty, or focus/close panes.
---

# `kmux` — Kitty-Mux Pane Introspection, Attach Picker & UI Bridge

Use `kmux` whenever you are inside a `kitty-mux` (`zmx`-backed) terminal session (`KMUX_MANAGED=1` or `ZMX_SESSION` set) or SSH'd into a managed host and need to inspect sibling panes, attach over raw SSH, drive/test TUI apps, or open splits/tabs/overlays in Kitty.

## 1. 0-RTT Local Server-Side Commands (Work Even Headless / Detached)

These read workspace JSON + `zmx` + `/proc` locally on the server with zero network round-trip:

- **List panes in current workspace (or all workspaces on this host):**
  ```sh
  kmux ls                           # current workspace (0-RTT local)
  kmux ls --all                     # all workspaces on this host (0-RTT local)
  kmux ls --all --json              # structured JSON (ws_id, tab_idx, session, cwd, fg_cmd, fg_pid, attached)
  kmux ls --all --json --with-status # also merge live Kitty OSC 7501 program_status when attached (gracefully omitted if detached)
  ```
- **Interactive workspace/tab/pane attach picker (for raw SSH without Kitty):**
  ```sh
  kmux                 # bare `kmux` on a TTY opens the interactive attach picker (Ctrl+\ loops back)
  kmux attach          # same as bare `kmux`
  kmux attach dev      # attaches directly on unique match, or pre-fills filter
  kmux a --once --all  # short alias, include aux/stopped panes, exit after detach
  ```
- **Capture pane screen / scrollback (`zmx history`):**
  ```sh
  kmux capture <session> --lines 40
  kmux capture <session> --ansi --lines 60
  kmux capture <session> --screen
  kmux capture <session> --scrollback 200 --ansi
  ```
- **Send raw input / command to a pane (`zmx send`):**
  ```sh
  kmux send <session> "pytest -q"               # appends \r
  kmux send <session> --no-enter "@path:line "  # raw bytes, no \r
  printf '\x1b[200~hello\x1b[201~' | kmux send <session>  # stdin sent verbatim
  ```
- **Wait for a pane command to complete (`zmx wait`):**
  ```sh
  kmux wait <session>
  ```

## 2. Kitty UI Bridge Commands (Over SSH-Forwarded Unix Socket)

These talk to the attached Kitty client over `$KMUX_CTL_SOCK` (`$XDG_RUNTIME_DIR/kmux-ctl.sock`). By default, remote hosts are scoped to themselves and local callers can target any host; trusted remote hosts can be granted cross-host access (e.g. to `local` or another host) via `[ctl.allow_hosts]` in `kitty_mux.toml`.

- **List reachable hosts & allowed cross-host operations:**
  ```sh
  kmux hosts
  kmux hosts --json
  ```
- **Target panes on another host via `--host <host>` (or `-H <host>`, accepting `"local"`, raw SSH hostnames, or configured `[statusbar.host_aliases]`):**
  ```sh
  kmux ls --host local --all --json                # inspect local panes (with program_status) from a remote host
  kmux ls --host devbox --all --json               # inspect remote panes (with program_status) from local
  kmux capture --host local <session_or_win_id> --lines 40
  kmux send --host local <session_or_win_id> "message for local agent"
  kmux send --host local <session_or_win_id> --no-enter "draft text"
  kmux wait --host local <session> --timeout 120
  kmux screenshot --host local <session_or_win_id> --max-width 1600
  kmux new-tab --host local --dont-take-focus --cwd ~ --title "task" -- <cmd>
  kmux split --host local --target <session_or_win_id> --dir right --dont-take-focus
  kmux close --host local <session_or_win_id>
  ```
  *(Non-`zmx` Kitty panes are listed as `win:<window_id>` and also support `capture`, `send`, `screenshot`, `split`, and `close`. Run `kmux hosts` to check which operations are enabled per target host.)*
- **Check bridge connectivity:**
  ```sh
  kmux ping
  kmux ping --host local
  ```
- **Open a split pane (pass `--zoom` to immediately zoom the tab in `stack` layout onto the new pane; ignored with `--dont-take-focus`):**
  ```sh
  kmux split --dir right --cwd "$PWD" -- nvim file.py
  kmux split --edge top --bias 15 --dont-take-focus --ephemeral -- htop
  kmux split --dir down --bias 50 --tab-bias -- nvim file.py
  kmux split --dir down --bias 50 --tab-bias --zoom -- nvim file.py
  kmux split --dir down --wait -- bash -lc "make test"
  ```
- **Open a new tab (optionally positioned via `--location after|before|first|last`, defaulting to `last`; `after`/`before` from a pinned tab skip past the contiguous pinned group rather than splitting it):**
  ```sh
  kmux new-tab --cwd "$PWD" --title "logs" -- tail -f app.log
  kmux new-tab --location after --cwd "$PWD" --title "editor" -- nvim file.py
  ```
- **Open a modal overlay popup (floating `os-panel` by default, `--in-pane` over just the caller pane, or `--in-tab` covering the entire originating tab and restoring splits/focus on exit):**
  ```sh
  kmux overlay --title "Review" --wait -- bash -lc "git diff | less -R"
  kmux overlay --title "Confirm" --columns 60 --lines 5 --wait -- ./confirm.sh
  kmux overlay --title "Preview" --width 80% --height 70% --wait -- ./preview.sh
  kmux overlay --in-pane --title "Edit" -- nvim file.py
  kmux overlay --in-tab --title "Edit" -- nvim file.py
  ```
- **Focus or close a pane/session on the same host:**
  ```sh
  kmux focus <session_or_ws>
  kmux close <session>
  ```
- **Set a Kitty `user_var` on a pane (triggers tab bar redraw):**
  ```sh
  kmux set-var tab_badge "3"
  kmux set-var pin_badge "2" --target <session>
  ```
- **Take a PNG screenshot of a pane or tab in Kitty (works for inactive tabs too; restores previous tab automatically):**
  ```sh
  kmux screenshot                                    # caller pane -> prints temp PNG path
  kmux screenshot <session> -o /tmp/tui.png          # specific pane on this host
  kmux screenshot <session> --tab                    # full tab (all splits)
  kmux screenshot <session> --tab-bar --max-width 1600  # full tab + Kitty tab bar, scaled to max width
  kmux screenshot <session> --tab --json             # JSON metadata with saved `path`, `width`, `height`
  kmux screenshot <session> --focus                  # switch to tab and keep focus
  ```
- **Open or manage ephemeral SSH port forwards (loopback-only, TTL-capped, configured via `[tunnels]` in `kitty_mux.toml`):**
  ```sh
  kmux tunnel open --to-local 8080 --label "preview" --ttl 2h   # expose remote :8080 -> http://localhost:8080 (falls back to free port if busy)
  kmux tunnel open --to-local 3000 --local-port 0 --json        # auto-allocate a free local port
  kmux tunnel open --to-local 8080 --wait                       # stay in foreground and close tunnel on exit / Ctrl-C
  kmux tunnel open --to-remote 9222 --ttl 1h                    # expose an allowlisted local port on the remote host (SSH -R)
  kmux tunnel ls                                                # list active tunnels (scoped to this host from remote)
  kmux tunnel ls --json
  kmux tunnel extend <id> --ttl 1h                              # extend TTL (capped at [tunnels].max_ttl)
  kmux tunnel close <id>                                        # close a specific tunnel
  kmux tunnel close --all                                       # close all tunnels for this host
  ```

## Tips for Live TUI Testing

1. Prefer `kmux ls --json` to discover target `<session>` names (e.g. `kmux_<ws>_p2`).
2. To test a TUI cleanly without disturbing the user's active pane, spawn an ephemeral split or overlay (`kmux split --dir right --dont-take-focus --ephemeral -- <cmd>`) or a managed `zmx` tab (`kmux new-tab --cwd "$PWD"`), then inspect text with `kmux capture <session> --lines 40` or visual rendering with `kmux screenshot <session> --max-width 1600`, and clean up with `kmux close <session>`.
3. If `kmux ping` reports the socket is unavailable (e.g. client detached), 0-RTT commands (`ls`, `attach`, `capture`, `send`, `wait`) still work normally.
