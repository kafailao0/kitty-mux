# `kitty-mux` TODO

Planned work and follow-ups for `kitty-mux`.

## Multiplexed Transport (`mux_bridge` + Rust `kmux-relay`)

### Milestone 1 — Multiplexed Data Plane *(Merged to `main`)*
- [x] Implement 10-byte binary framing (`mux_proto.py`), single-tunnel user daemon (`mux_bridge.py`), lightweight per-pane shim (`mux_attach.py`), and stateless Rust `kmux-relay` (`native/kmux-relay/`) with 3-tier priority scheduling, 128 KiB credit flow control, single `-R` `kmux-ctl` forwarding, `PING`/`PONG` watchdog, and automatic reconnect.
- [x] Add opt-in `[transport]` config (`default = "ssh"`, `[transport.hosts]`), `kmux-ui <host> install-mux`, and `kmux-ui mux-status`.
- [x] Merge `feat/mux-transport` into `main`.
- [ ] Soak-test daily workloads under `[transport]` `mux` mode (editors, TUI apps, high-throughput output, laptop sleep/wake, auth/network reconnects).

### Milestone 2 — Multiplexed Control Plane *(Merged to `main`)*
- [x] Extend wire protocol (`MSG_RPC_REQ` / `MSG_RPC_RESP`, 1 MiB frames, `HELLO_ACK` capability negotiation, RPC priority tier below focused PTY output and above background floods).
- [x] Implement hybrid RPC handlers in Rust `kmux-relay`: generic bounded `exec` plus native Rust fast-paths for `metrics` (direct `/proc` + `statvfs` + workspace owners + `ctl_sock` self-heal), `session_cwds`, `zmx_list`, `zmx_kill`, and atomic `persist_pane_vars`.
- [x] Expose passive, opportunistic control-plane helpers (`mux_bridge.rpc_call`, `ssh_util.is_host_connected`, `ssh_util.run_remote_cmd`, plus plugin `helpers`) with transparent fallback to `ssh` when no tunnel is active (never waking sleeping hosts).
- [x] Wire `telemetry.py`, `mux.py`, `state.py`, `kmux_tree.py`, `actions_nav.py`, `watcher.py`, `ctl_server.py`, and external plugin helpers to eliminate background `ssh` / `ssh -O check` subprocess spawns while a `mux` tunnel is live.

### Milestone 3 — Distribution & Remote Access
- [x] Add GitHub Actions release builds for prebuilt static `kmux-relay` binaries (`linux/x86_64`, `linux/aarch64`), with `kmux-ui <host> install-mux` preferring release binaries (SHA-256 verified locally, streamed over SSH) and falling back to remote `cargo build` (or `--from-source`).
- [ ] Evaluate a persistent remote `kmux-relay` daemon socket (optional upgrade over `kmux-relay stdio` for faster reconnects).
- [x] Add `kmux` / `kmux attach` (alias `a`) interactive workspace/tab/pane picker for raw-SSH clients (e.g., phone/tablet without Kitty), reusing workspace JSON + persisted `pane-vars` + `zmx` + `/proc` introspection with fuzzy search, live `zmx history --screen` preview, touch/mouse click support, direct `[query]` jump, and `Ctrl+\` detach-back-to-picker loop (`--once` / `--all` / `--no-preview`), and rename client workspace/admin CLI to `kmux-ui`.

## UX & Workflow Enhancements
- [x] **`kmux` popup auto-focus on current session & active tab**: On `kmux` popup open (including persistent panel re-show), always focus and scroll to the currently active session; when `Tab` or `l`/`→` expands sessions, automatically jump selection to the active tab (and land cleanly back on the parent session on collapse/`h`/`←`).
- [x] **Move a pane into any target tab**: `Cmd+M t` opens the fuzzy target-tab picker (`move pane → tab:`, same host across sessions and OS windows with atomic remote `transfer_panes` + final-pane confirmation), `Cmd+M 1..9` joins directly into tab 1..9 of the current session, and `Cmd+M ,`/`.` replaces `Cmd+B <`/`>` for prev/next tab join.
- [x] **Configurable `Cmd+G` jump table (`[goto]` in `kitty_mux.toml`)**: Define `goto` key bindings declaratively in `kitty_mux.toml` (`icon`, `title_regex`, `label`, optional `action`, or fallback `cmd`/`host`/`launch_type`/`cwd`/`workspace`) with hot-reloading `goto_key` dispatch and automatic `Goto Shortcuts` section in `hotkeys_panel.py`.

## Hygiene & Polish
- [x] Auto-reap orphaned `kitty-quick-access` panel processes when their owning Kitty PID exits (macOS `kqueue` `EVFILT_PROC` parent-exit watchdog + Linux polling fallback in `kmux.py`/`hotkeys_panel.py`, `atexit` panel cleanup + startup `reap_orphaned_panels()` sweep in `watcher.py`, and `close_on_child_death` / `macos_quit_when_last_window_closed` in `popup.conf`).
