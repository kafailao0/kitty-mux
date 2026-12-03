# `kitty-mux` TODO

Planned work and follow-ups for `kitty-mux`.

## Multiplexed Transport (`mux_bridge` + Rust `kmux-relay`)

### Milestone 1 — Data Plane Rollout (on `feat/mux-transport`)
- [ ] Soak-test daily workloads under `[transport]` `mux` mode (editors, TUI apps, high-throughput output, laptop sleep/wake, auth/network reconnects).
- [ ] Merge `feat/mux-transport` into `main` once soak testing is clean.
- [ ] Surface tunnel status / RTT / reconnect count in the `kmux` popup or status bar (via `kmux mux-status` / `query_bridge_status`).

### Milestone 2 — Multiplex the Control Plane
- [ ] Add `MSG_RPC_REQ` / `MSG_RPC_RESP` frames to `mux_proto.py`, `mux_bridge.py`, and `native/kmux-relay`.
- [ ] Route `telemetry.py` polling, `ws_sync.py` workspace sync, `zmx list`/`kill`, and plugin remote probes through the active host tunnel instead of spawning short-lived `ssh` subprocesses.
- [ ] Keep automatic fallback to `ssh` for hosts without an active `mux` tunnel.

### Milestone 3 — Distribution & Remote Access
- [ ] Add GitHub Actions release builds for prebuilt static `kmux-relay` binaries (`linux/x86_64`, `linux/aarch64`), with `kmux <host> install-mux` preferring release binaries and falling back to remote `cargo build`.
- [ ] Evaluate a persistent remote `kmux-relay` daemon socket (optional upgrade over `kmux-relay stdio` for faster reconnects).
- [ ] Add a lightweight remote `zmx` workspace/session picker CLI for raw-SSH clients (e.g., phone/tablet without Kitty) that shows friendly workspace/tab names from workspace JSON and attaches directly via `zmx attach`.

## Hygiene & Polish
- [ ] Auto-reap orphaned `kitty-quick-access` panel processes when their owning Kitty PID exits (keeps persistent panels instant while preventing leaked panels across Kitty restarts).
