# `kitty-mux` TODO

Planned work and follow-ups for `kitty-mux`.

## Multiplexed Transport (`mux_bridge` + Rust `kmux-relay`)

### Milestone 1 — Multiplexed Data Plane *(Implemented on `feat/mux-transport`)*
- [x] Implement 10-byte binary framing (`mux_proto.py`), single-tunnel user daemon (`mux_bridge.py`), lightweight per-pane shim (`mux_attach.py`), and stateless Rust `kmux-relay` (`native/kmux-relay/`) with 3-tier priority scheduling, 128 KiB credit flow control, single `-R` `kmux-ctl` forwarding, `PING`/`PONG` watchdog, and automatic reconnect.
- [x] Add opt-in `[transport]` config (`default = "ssh"`, `[transport.hosts]`), `kmux <host> install-mux`, and `kmux mux-status`.
- [ ] Soak-test daily workloads under `[transport]` `mux` mode (editors, TUI apps, high-throughput output, laptop sleep/wake, auth/network reconnects).
- [ ] Merge `feat/mux-transport` into `main` once soak testing is clean.

### Milestone 2 — Multiplexed Control Plane *(Implemented on `feat/mux-transport`)*
- [x] Extend wire protocol (`MSG_RPC_REQ` / `MSG_RPC_RESP`, 1 MiB frames, `HELLO_ACK` capability negotiation, RPC priority tier below focused PTY output and above background floods).
- [x] Implement hybrid RPC handlers in Rust `kmux-relay`: generic bounded `exec` plus native Rust fast-paths for `metrics` (direct `/proc` + `statvfs` + workspace owners + `ctl_sock` self-heal), `session_cwds`, `zmx_list`, `zmx_kill`, and atomic `persist_pane_vars`.
- [x] Expose passive, opportunistic control-plane helpers (`mux_bridge.rpc_call`, `ssh_util.is_host_connected`, `ssh_util.run_remote_cmd`, plus plugin `helpers`) with transparent fallback to `ssh` when no tunnel is active (never waking sleeping hosts).
- [x] Wire `telemetry.py`, `mux.py`, `state.py`, `kmux_tree.py`, `actions_nav.py`, `watcher.py`, `ctl_server.py`, and external plugin helpers to eliminate background `ssh` / `ssh -O check` subprocess spawns while a `mux` tunnel is live.

### Milestone 3 — Distribution & Remote Access
- [ ] Add GitHub Actions release builds for prebuilt static `kmux-relay` binaries (`linux/x86_64`, `linux/aarch64`), with `kmux <host> install-mux` preferring release binaries and falling back to remote `cargo build`.
- [ ] Evaluate a persistent remote `kmux-relay` daemon socket (optional upgrade over `kmux-relay stdio` for faster reconnects).
- [ ] Add a lightweight remote `zmx` workspace/session picker CLI for raw-SSH clients (e.g., phone/tablet without Kitty) that shows friendly workspace/tab names from workspace JSON and attaches directly via `zmx attach`.

## Hygiene & Polish
- [ ] Auto-reap orphaned `kitty-quick-access` panel processes when their owning Kitty PID exits (keeps persistent panels instant while preventing leaked panels across Kitty restarts).
