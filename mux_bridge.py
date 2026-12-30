#!/usr/bin/env python3
"""Single-tunnel multiplexed SSH bridge daemon for kitty-mux (Path A).

Runs 1 lightweight asyncio daemon per Mac user (`~/.local/state/kitty/kmux-bridge.sock`),
maintaining a single multiplexed SSH pipe (`ssh -T -e none ... kmux-relay stdio`) per
remote host for all `mux_attach.py` Kitty panes:

- Rides `~/.ssh/config` `ControlMaster` with `BatchMode=yes` (zero surprise key taps,
  seamless with external auth plugins); `[r]` reset breaks past wedged masters.
- Carries ONE `-R` `kmux-ctl` reverse-forward per host tunnel instead of N competing ones.
- 5s `PING` / 2.5s `PONG` dead-tunnel watchdog + backoff reconnect + automatic re-attach
  of all active panes over the new pipe.
- 3-tier priority tunnel writer (P0 control/keystrokes/resize/credits, P1 focused pane,
  P2 fair round-robin) + per-stream credit flow control.
- Idle auto-exit when 0 clients remain so it never lingers as an orphan after Kitty quits.
"""

from __future__ import annotations

import argparse
import asyncio
from collections import deque
from contextlib import suppress
import errno
import fcntl
import glob
import json
import os
import random
import re
import secrets
import signal
import socket
import struct
import sys
import threading
import time
from typing import Any

_PKG_DIR = os.path.dirname(os.path.realpath(__file__))
_PKG_PARENT = os.path.dirname(_PKG_DIR)
if _PKG_PARENT not in sys.path:
    sys.path.insert(0, _PKG_PARENT)

from kitty_mux import config as mux_config
from kitty_mux import mux_proto
from kitty_mux import paths
from kitty_mux import ssh_util

BACKOFF_SECS: tuple[float, ...] = (0.5, 1.0, 2.0, 4.0, 8.0, 15.0, 30.0)
STABLE_UPTIME_SECS = 10.0
DEFAULT_PING_INTERVAL = 5.0
DEFAULT_PING_TIMEOUT = 5.0
DEFAULT_PING_MAX_MISSES = 2
DEFAULT_AUTO_RECONNECT_MAX_SECS = 180.0
DEFAULT_AUTH_FAIL_PAUSE_AFTER = 2
DEFAULT_HOST_IDLE_SECS = 30.0
DEFAULT_BRIDGE_IDLE_SECS = 120.0
HELLO_TIMEOUT_SECS = 15.0
HOOK_WAIT_TIMEOUT_SECS = 180.0

DEFAULT_LATENCY_WARN_MS = 120
DEFAULT_LATENCY_DEGRADED_MS = 250
DEFAULT_LATENCY_SPIKE_RATIO = 2.5
DEFAULT_LATENCY_BURST_INTERVAL = 60.0
DEFAULT_LATENCY_BURST_PROBES = 5
DEFAULT_LATENCY_BURST_SPACING_SECS = 0.22
DEFAULT_LATENCY_RECHECK_SECS = 6.0
DEFAULT_LATENCY_WINDOW_SECS = 120.0
DEFAULT_LATENCY_MAX_SAMPLES = 30
DEFAULT_LATENCY_EVAL_WINDOW = 10
DEFAULT_LATENCY_NOTIFY = True
DEFAULT_LATENCY_NOTIFY_COOLDOWN = 900.0

is_auth_failure = ssh_util.is_auth_failure

REMOTE_RELAY_SH = (
    'export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"; '
    'for b in "$HOME/.local/bin/kmux-relay" "$(command -v kmux-relay 2>/dev/null)" '
    '/usr/local/bin/kmux-relay /usr/bin/kmux-relay; do '
    '[ -n "$b" ] && [ -x "$b" ] && exec "$b" stdio; '
    'done; echo "kmux-relay not found" >&2; exit 127'
)


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _cached_remote_ctl_dir(host: str) -> str:
    """Read cached remote ctl dir stamp written by `ssh.py` / `telemetry.py`, falling back to `/tmp`."""
    try:
        clean = paths.safe_host_slug(host)
        for fname in (f'ctl-dir-{clean}.ok', f'remote-ctl-dir-{clean}.txt'):
            stamp = os.path.join(paths.state_dir(), fname)
            if os.path.isfile(stamp):
                with open(stamp, encoding='utf-8') as f:
                    val = f.read().strip()
                if val.startswith('/') and len(val) <= 92 and not any(c in val for c in '\r\n\t '):
                    return val
    except OSError:
        pass
    return '/tmp'


def _resolve_local_ctl_sock(host: str, hint: str = '') -> tuple[str, str]:
    if hint and os.path.exists(hint):
        m = re.search(r'kmux-ctl-(\d+)-', os.path.basename(hint))
        if m is None or _pid_alive(int(m.group(1))):
            ktag = m.group(1) if m else str(os.getpid())
            return (hint, ktag)
    try:
        clean_h = paths.safe_host_slug(host)
        state_dir = paths.state_dir()
        cands = sorted(
            glob.glob(os.path.join(state_dir, f'kmux-ctl-*-{clean_h}.sock')),
            key=lambda p: os.path.getmtime(p) if os.path.exists(p) else 0.0,
            reverse=True,
        )
        for cand in cands:
            if not os.path.exists(cand):
                continue
            m = re.search(r'kmux-ctl-(\d+)-', os.path.basename(cand))
            if m is not None and not _pid_alive(int(m.group(1))):
                continue
            ktag = m.group(1) if m else str(os.getpid())
            return (cand, ktag)
    except OSError:
        pass
    return ('', '')


def _resolve_kitty_local_ctl_sock(hint: str = '') -> str:
    """Resolve the live local Kitty ctl socket (`kmux-ctl-<pid>-local.sock`) for bridge-to-Kitty signals."""
    state_dir = paths.state_dir()
    if hint:
        m = re.search(r'kmux-ctl-(\d+)-', os.path.basename(hint))
        if m is not None and _pid_alive(int(m.group(1))):
            cand = os.path.join(state_dir, f'kmux-ctl-{m.group(1)}-local.sock')
            if os.path.exists(cand):
                return cand
    try:
        cands = sorted(
            glob.glob(os.path.join(state_dir, 'kmux-ctl-*-local.sock')),
            key=lambda p: os.path.getmtime(p) if os.path.exists(p) else 0.0,
            reverse=True,
        )
        for cand in cands:
            m = re.search(r'kmux-ctl-(\d+)-local\.sock$', os.path.basename(cand))
            if m is not None and not _pid_alive(int(m.group(1))):
                continue
            if os.path.exists(cand):
                return cand
    except OSError:
        pass
    return ''


def _send_kitty_local_signal_bg(sock_path: str, window_id: int, kind: str, payload: str) -> None:
    """Fire-and-forget local Kitty ctl signal on a daemon thread so the bridge loop never blocks."""
    if not sock_path or window_id < 0:
        return

    def _worker() -> None:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(0.5)
        try:
            s.connect(sock_path)
            req = (json.dumps({
                'op': 'signal',
                'window_id': int(window_id),
                'kind': kind,
                'payload': payload,
            }, separators=(',', ':')) + '\n').encode('utf-8')
            s.sendall(req)
            s.recv(512)
        except OSError:
            pass
        finally:
            s.close()

    threading.Thread(target=_worker, name=f'kmux-bridge-sig-{kind}', daemon=True).start()


async def _read_frame_async(reader: asyncio.StreamReader) -> tuple[int, int, int, bytes] | None:
    try:
        hdr = await reader.readexactly(mux_proto.FRAME_HEADER_LEN)
    except asyncio.IncompleteReadError as exc:
        if not exc.partial:
            return None
        raise EOFError('truncated frame header')
    stream_id, msg_type, flags, plen = mux_proto.HEADER_STRUCT.unpack(hdr)
    if plen > mux_proto.MAX_PAYLOAD_LEN:
        raise ValueError(f'frame payload too large: {plen}')
    payload = await reader.readexactly(plen) if plen else b''
    return (stream_id, msg_type, flags, payload)


class LatencyMonitor:
    """Rolling SSH tunnel RTT & periodic-stall detector.

    Tracks recent PING/PONG RTTs in a bounded time window and classifies tunnel health
    using a spike-resistant tail percentile (`p90_ms` = 2nd-highest of up to the last 10
    samples, i.e. two 1.1s confirm bursts). This filters isolated single-probe blips while
    reliably catching periodic stalls (e.g. once-per-second relay/proxy pauses) and steady
    high latency.
    """

    def __init__(
        self,
        *,
        max_samples: int = DEFAULT_LATENCY_MAX_SAMPLES,
        window_secs: float = DEFAULT_LATENCY_WINDOW_SECS,
        eval_window: int = DEFAULT_LATENCY_EVAL_WINDOW,
    ) -> None:
        self._samples: deque[tuple[float, int]] = deque(maxlen=max(10, int(max_samples)))
        self.window_secs = max(10.0, float(window_secs))
        self.eval_window = max(2, int(eval_window))
        self.last_rtt_ms: int | None = None
        self.missed_pings: int = 0
        self.ping_timeout_ms: int = 0

    def reset(self) -> None:
        self._samples.clear()
        self.last_rtt_ms = None
        self.missed_pings = 0
        self.ping_timeout_ms = 0

    def _fresh_values(self, now: float) -> list[int]:
        cutoff = now - self.window_secs
        vals = [rtt for ts, rtt in self._samples if ts >= cutoff]
        if len(vals) < 2 and self._samples:
            fallback_cutoff = now - max(self.window_secs, 300.0)
            recent = [rtt for ts, rtt in self._samples if ts >= fallback_cutoff]
            if recent:
                vals = recent[-2:]
        return vals

    def baseline_ms(self, *, now: float | None = None) -> int | None:
        ts = time.monotonic() if now is None else float(now)
        vals = self._fresh_values(ts)
        if not vals:
            return None
        s = sorted(vals)
        return s[int((len(s) - 1) * 0.25)]

    def is_spike(
        self,
        rtt_ms: int,
        *,
        warn_ms: int = DEFAULT_LATENCY_WARN_MS,
        spike_ratio: float = DEFAULT_LATENCY_SPIKE_RATIO,
        now: float | None = None,
    ) -> bool:
        val = max(0, int(rtt_ms))
        warn_t = max(10, int(warn_ms))
        if val >= warn_t:
            return True
        base = self.baseline_ms(now=now)
        if base is not None and base >= 15:
            rel_t = max(80, int(round(base * max(1.1, float(spike_ratio)))))
            if val >= rel_t:
                return True
        return False

    def record_rtt(self, rtt_ms: int, *, now: float | None = None) -> None:
        ts = time.monotonic() if now is None else float(now)
        val = max(0, int(rtt_ms))
        self.last_rtt_ms = val
        self.missed_pings = 0
        self.ping_timeout_ms = 0
        self._samples.append((ts, val))

    def record_timeout(self, timeout_ms: int, *, now: float | None = None) -> None:
        _ = now
        self.missed_pings += 1
        self.ping_timeout_ms = max(0, int(timeout_ms))
        self.last_rtt_ms = None

    def snapshot(
        self,
        *,
        warn_ms: int = DEFAULT_LATENCY_WARN_MS,
        degraded_ms: int = DEFAULT_LATENCY_DEGRADED_MS,
        now: float | None = None,
    ) -> dict[str, Any]:
        ts = time.monotonic() if now is None else float(now)
        warn_t = max(10, int(warn_ms))
        deg_t = max(warn_t + 1, int(degraded_ms))
        all_vals = self._fresh_values(ts)
        eval_vals = all_vals[-self.eval_window :] if all_vals else []
        p50_ms: int | None = None
        p90_ms: int | None = None
        max_ms: int | None = None
        base_ms: int | None = None

        if eval_vals:
            s_eval = sorted(eval_vals)
            n = len(s_eval)
            p50_ms = s_eval[(n - 1) // 2]
            max_ms = s_eval[-1]
            s_all = sorted(all_vals)
            base_ms = s_all[int((len(s_all) - 1) * 0.25)]
            if n == 1:
                p90_ms = s_eval[0]
            else:
                p90_idx = min(n - 2, int((n - 1) * 0.9))
                p90_ms = s_eval[p90_idx]

        if self.missed_pings > 0:
            health = 'degraded'
        elif not eval_vals:
            health = 'unknown'
        elif len(eval_vals) < 2:
            health = 'ok'
        elif p90_ms is not None and p90_ms >= deg_t:
            health = 'degraded'
        elif p90_ms is not None and p90_ms >= warn_t:
            health = 'elevated'
        else:
            health = 'ok'

        return {
            'last_rtt_ms': self.last_rtt_ms,
            'p50_ms': p50_ms,
            'p90_ms': p90_ms,
            'max_ms': max_ms,
            'baseline_ms': base_ms,
            'sample_count': len(eval_vals),
            'missed_pings': self.missed_pings,
            'ping_timeout_ms': self.ping_timeout_ms,
            'health': health,
        }


class _LazyEvent:
    """Python 3.9-safe ``asyncio.Event`` wrapper that binds to the running loop lazily.

    In Python 3.9, ``asyncio.Event()`` eagerly calls ``asyncio.get_event_loop()`` in
    ``__init__``, raising ``RuntimeError`` when constructed outside a running loop
    (e.g. after ``asyncio.run()`` clears the thread's default event loop).
    """

    def __init__(self) -> None:
        self._flag: bool = False
        self._ev: asyncio.Event | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

    def _ensure_event(self) -> asyncio.Event:
        loop = asyncio.get_running_loop()
        if self._ev is None or self._loop is not loop:
            self._ev = asyncio.Event()
            self._loop = loop
            if self._flag:
                self._ev.set()
        return self._ev

    def is_set(self) -> bool:
        return self._flag

    def set(self) -> None:
        self._flag = True
        if self._ev is not None and self._loop is not None and not self._loop.is_closed():
            self._ev.set()

    def clear(self) -> None:
        self._flag = False
        if self._ev is not None and self._loop is not None and not self._loop.is_closed():
            self._ev.clear()

    async def wait(self) -> bool:
        if self._flag:
            return True
        ev = self._ensure_event()
        return await ev.wait()


class TunnelPriorityQueue:
    """4-tier priority frame queue for the bridge -> relay SSH pipe.

    - P0: control frames (`HELLO`, `PING`, `FOCUS_HINT`, `ATTACH`, `DETACH`, `RESIZE`, `WINDOW_UPDATE`)
    - P1: `PTY_IN` for the currently focused stream
    - P2a: control-plane `MSG_RPC_REQ` frames
    - P2b: fair round-robin across remaining streams
    """

    def __init__(self) -> None:
        self._p0: deque[bytes] = deque()
        self._rpc: deque[bytes] = deque()
        self._streams: dict[int, deque[bytes]] = {}
        self._rr: deque[int] = deque()
        self._focused: int = 0
        self._wake = _LazyEvent()
        self._closed = False

    def set_focus(self, stream_id: int) -> None:
        self._focused = stream_id

    def put_control(self, raw_frame: bytes) -> None:
        if self._closed:
            return
        self._p0.append(raw_frame)
        self._wake.set()

    def put_rpc(self, raw_frame: bytes) -> None:
        if self._closed:
            return
        self._rpc.append(raw_frame)
        self._wake.set()

    def put_stream(self, stream_id: int, raw_frame: bytes) -> None:
        if self._closed:
            return
        q = self._streams.get(stream_id)
        if q is None:
            q = deque()
            self._streams[stream_id] = q
            self._rr.append(stream_id)
        q.append(raw_frame)
        self._wake.set()

    def drop_stream(self, stream_id: int) -> None:
        self._streams.pop(stream_id, None)

    def clear_and_reopen(self) -> None:
        self._p0.clear()
        self._rpc.clear()
        self._streams.clear()
        self._rr.clear()
        self._closed = False
        self._wake.clear()

    def close(self) -> None:
        self._closed = True
        self._wake.set()

    def has_pending(self) -> bool:
        return bool(self._p0 or self._rpc or self._streams)

    def _pop_nowait(self) -> bytes | None:
        if self._p0:
            return self._p0.popleft()
        if self._focused and self._focused in self._streams:
            fq = self._streams[self._focused]
            if fq:
                item = fq.popleft()
                if not fq:
                    del self._streams[self._focused]
                return item
        if self._rpc:
            return self._rpc.popleft()
        while self._rr:
            sid = self._rr.popleft()
            q = self._streams.get(sid)
            if not q:
                continue
            item = q.popleft()
            if q:
                self._rr.append(sid)
            else:
                del self._streams[sid]
            return item
        return None

    async def get(self) -> bytes | None:
        while True:
            item = self._pop_nowait()
            if item is not None:
                return item
            if self._closed:
                return None
            self._wake.clear()
            await self._wake.wait()


class ClientConn:
    """Represents one connected local `mux_attach.py` Kitty pane."""

    def __init__(
        self,
        stream_id: int,
        host: str,
        req: dict[str, Any],
        writer: asyncio.StreamWriter,
    ) -> None:
        self.stream_id = stream_id
        self.host = host
        self.req: dict[str, Any] = dict(req)
        self.session: str = str(req.get('session') or '')
        self.cols: int = int(req.get('cols') or 80)
        self.rows: int = int(req.get('rows') or 24)
        self.attached_once: bool = bool(req.get('is_reconnect'))
        self.writer = writer
        self.closed = False
        self._send_q: deque[bytes] = deque()
        self._send_wake = _LazyEvent()
        self._sender_task: asyncio.Task[None] | None = None

    def start_sender(self) -> None:
        if self._sender_task is None:
            self._sender_task = asyncio.create_task(self._sender_loop())

    def enqueue(self, raw_frame: bytes) -> None:
        if self.closed:
            return
        self._send_q.append(raw_frame)
        self._send_wake.set()

    async def _sender_loop(self) -> None:
        try:
            while not self.closed:
                while self._send_q:
                    batch = bytearray()
                    while self._send_q and len(batch) < 65536:
                        batch.extend(self._send_q.popleft())
                    self.writer.write(batch)
                    await self.writer.drain()
                self._send_wake.clear()
                if not self._send_q and not self.closed:
                    await self._send_wake.wait()
        except (OSError, ConnectionError, asyncio.CancelledError):
            self.closed = True

    async def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        self._send_wake.set()
        if self._sender_task is not None:
            self._sender_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await self._sender_task
        with suppress(Exception):
            self.writer.close()
            await self.writer.wait_closed()


class HostTunnel:
    """Manages ONE multiplexed SSH pipe (`kmux-relay stdio`) for a single remote host."""

    def __init__(
        self,
        bridge: 'MuxBridge',
        host: str,
    ) -> None:
        self.bridge = bridge
        self.host = host
        self.clients: dict[int, ClientConn] = {}
        self.state: str = 'idle'
        self.last_error: str = ''
        self.reconnect_count: int = 0
        self.last_rtt_ms: int | None = None
        self._latency = LatencyMonitor()
        self._prev_latency_health: str = 'ok'
        self._latency_notify_sent_at: float | None = None
        self.bytes_tx: int = 0
        self.bytes_rx: int = 0
        self.ssh_pid: int | None = None
        self.remote_pid: int | None = None
        self.remote_boot_id: str = ''
        self.remote_caps: set[str] = set()
        self.rpc_count: int = 0
        self.focused_stream_id: int = 0
        self.local_ctl_hint: str = ''
        self.active_local_ctl_sock: str = ''
        self._reboot_signal_sent_at: float | None = None

        self._tx_q = TunnelPriorityQueue()
        self._next_rpc_id: int = 1
        self._pending_rpcs: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._retry_ev = _LazyEvent()
        self._force_reset = False
        self._wake_req: str = ''  # '' | 'auto' | 'force'
        self._connected_at: float | None = None
        self._skip_next_hook = False
        self._hook_wake_proceed = False
        self._manual_retry_requested = False
        self._hook_pause_req: tuple[str, bool] | None = None
        self._stop = False
        self._proc: asyncio.subprocess.Process | None = None
        self._hello_ack_ev = _LazyEvent()
        self._pong_ev = _LazyEvent()
        self._pending_ping_id: bytes = b''
        self._pending_ping_sent: float = 0.0
        self._runner_task: asyncio.Task[None] | None = None
        self._empty_since: float | None = None

    def ensure_running(self) -> None:
        self._empty_since = None
        if self._runner_task is None or self._runner_task.done():
            self._stop = False
            self._runner_task = asyncio.create_task(self._run_loop())

    def add_client(self, client: ClientConn) -> None:
        self.clients[client.stream_id] = client
        self._empty_since = None
        hint = str(client.req.get('local_ctl_sock') or '')
        if hint and os.path.exists(hint):
            self.local_ctl_hint = hint
            # If a previous Kitty quit and a new Kitty started while this tunnel stayed warm,
            # rotate the tunnel so `-R` rebinds to the new Kitty PID's live kmux-ctl socket.
            if (
                self.state == 'connected'
                and not self.bridge.relay_cmd_override
                and (
                    not self.active_local_ctl_sock
                    or (self.active_local_ctl_sock != hint and not os.path.exists(self.active_local_ctl_sock))
                )
            ):
                self.active_local_ctl_sock = ''
                proc = self._proc
                if proc is not None and proc.returncode is None:
                    with suppress(ProcessLookupError, OSError):
                        proc.terminate()
                self._retry_ev.set()
                return
        self.ensure_running()
        if self.state == 'connected':
            self._send_attach_for_client(client, is_reconnect=client.attached_once)
        elif self.state in ('connecting', 'waking', 'disconnected', 'paused', 'error'):
            client.enqueue(mux_proto.encode_json_frame(0, mux_proto.MSG_TUNNEL_STATE, {
                'host': self.host,
                'state': self.state,
                'detail': self.last_error,
                'paused': self.state == 'paused',
                'can_wake': self._can_wake(),
            }))

    def remove_client(self, stream_id: int, *, send_detach: bool = True) -> None:
        client = self.clients.pop(stream_id, None)
        if client is None:
            return
        self._tx_q.drop_stream(stream_id)
        if send_detach and self.state == 'connected':
            self._tx_q.put_control(mux_proto.encode_frame(stream_id, mux_proto.MSG_DETACH))
        if not self.clients:
            self._empty_since = time.monotonic()

    def request_retry(
        self,
        *,
        reset: bool = False,
        skip_hook: bool = False,
        pause: bool = False,
        detail: str = '',
        auth_failed: bool = False,
        manual: bool = False,
        wake: bool = False,
        force_wake: bool = False,
    ) -> None:
        if pause:
            if self.state != 'connected':
                self._hook_pause_req = (str(detail or ''), bool(auth_failed))
                self._retry_ev.set()
            return
        self._hook_pause_req = None
        if skip_hook:
            self._skip_next_hook = True
            self._hook_wake_proceed = True
            self._manual_retry_requested = False
        elif manual:
            self._manual_retry_requested = True
        if wake:
            if force_wake or self._wake_req != 'force':
                self._wake_req = 'force' if force_wake else 'auto'
            if force_wake:
                self._force_reset = True
        if reset:
            self._force_reset = True
            proc = self._proc
            if proc is not None and proc.returncode is None:
                with suppress(ProcessLookupError, OSError):
                    proc.terminate()
        elif (skip_hook or wake) and self.state != 'connected':
            # Post-hook wakeup or explicit WoL: interrupt any stale in-flight SSH attempt
            proc = self._proc
            if proc is not None and proc.returncode is None:
                with suppress(ProcessLookupError, OSError):
                    proc.terminate()
        self._retry_ev.set()

    def set_focus(self, *, stream_id: int = 0, session: str = '') -> None:
        sid = stream_id
        if sid == 0 and session:
            for cid, cl in self.clients.items():
                if cl.session == session:
                    sid = cid
                    break
        self.focused_stream_id = sid
        self._tx_q.set_focus(sid)
        if self.state == 'connected':
            self._tx_q.put_control(mux_proto.encode_json_frame(0, mux_proto.MSG_FOCUS_HINT, {
                'host': self.host,
                'session': session,
                'stream_id': sid,
            }))

    def forward_pty_in(self, stream_id: int, payload: bytes) -> None:
        if self.state == 'connected' and payload:
            self._tx_q.put_stream(stream_id, mux_proto.encode_frame(stream_id, mux_proto.MSG_PTY_IN, payload))

    def forward_resize(self, stream_id: int, cols: int, rows: int) -> None:
        cl = self.clients.get(stream_id)
        if cl is not None:
            cl.cols = cols
            cl.rows = rows
        if self.state == 'connected':
            self._tx_q.put_control(mux_proto.encode_resize(stream_id, cols, rows))

    def forward_window_update(self, stream_id: int, delta: int) -> None:
        if self.state == 'connected' and delta > 0:
            self._tx_q.put_control(mux_proto.encode_window_update(stream_id, delta))

    def _latency_snapshot(self, mux_opts: dict[str, Any] | None = None) -> dict[str, Any]:
        opts = mux_opts if mux_opts is not None else self._effective_mux_opts()
        warn_ms = int(opts.get('latency_warn_ms', DEFAULT_LATENCY_WARN_MS))
        deg_ms = int(opts.get('latency_degraded_ms', DEFAULT_LATENCY_DEGRADED_MS))
        return self._latency.snapshot(warn_ms=warn_ms, degraded_ms=deg_ms)

    def status_dict(self) -> dict[str, Any]:
        return {
            'host': self.host,
            'state': self.state,
            'ssh_pid': self.ssh_pid,
            'remote_pid': self.remote_pid,
            'boot_id': self.remote_boot_id,
            'caps': sorted(self.remote_caps),
            'rpc_count': self.rpc_count,
            'attached_streams': len(self.clients),
            'reconnect_count': self.reconnect_count,
            'last_rtt_ms': self.last_rtt_ms,
            'latency': self._latency_snapshot(),
            'bytes_tx': self.bytes_tx,
            'bytes_rx': self.bytes_rx,
            'last_error': self.last_error,
        }

    def _fail_pending_rpcs(self, reason: str) -> None:
        if not self._pending_rpcs:
            return
        pending = list(self._pending_rpcs.items())
        self._pending_rpcs.clear()
        for rid, fut in pending:
            if not fut.done():
                fut.set_result({'id': rid, 'ok': False, 'error': reason})

    async def call_rpc(
        self,
        method: str,
        params: dict[str, Any],
        *,
        timeout: float = 5.0,
    ) -> dict[str, Any]:
        if self.state != 'connected':
            return {'ok': False, 'error': 'tunnel_not_connected'}
        if 'rpc' not in self.remote_caps:
            return {'ok': False, 'error': 'rpc_unsupported'}
        rid = self._next_rpc_id
        self._next_rpc_id = (rid % 0x7FFFFFFF) + 1
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending_rpcs[rid] = fut
        timeout_s = max(0.1, min(60.0, float(timeout)))
        try:
            frame = mux_proto.encode_json_frame(0, mux_proto.MSG_RPC_REQ, {
                'id': rid,
                'method': method,
                'params': params,
                'timeout_ms': int(timeout_s * 1000),
            })
        except ValueError as exc:
            self._pending_rpcs.pop(rid, None)
            return {'ok': False, 'error': f'rpc_encode_error: {exc}'}
        self.rpc_count += 1
        self._tx_q.put_rpc(frame)
        try:
            return await asyncio.wait_for(fut, timeout=timeout_s + 0.5)
        except asyncio.TimeoutError:
            return {'ok': False, 'error': 'rpc_timeout'}
        finally:
            self._pending_rpcs.pop(rid, None)

    async def shutdown(self) -> None:
        self._stop = True
        self._retry_ev.set()
        self._fail_pending_rpcs('tunnel_disconnected')
        self._tx_q.close()
        proc = self._proc
        if proc is not None and proc.returncode is None:
            with suppress(ProcessLookupError, OSError):
                proc.terminate()
        if self._runner_task is not None:
            self._runner_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await self._runner_task

    def _effective_mux_opts(self) -> dict[str, Any]:
        with suppress(Exception):
            return mux_config.resolve_mux_tunnel_options(self.host)
        return {}

    def _load_wol_config(self) -> dict[str, Any] | None:
        with suppress(Exception):
            return ssh_util.load_wol_config(self.host)
        return None

    def _can_wake(self) -> bool:
        return self._load_wol_config() is not None

    async def _tcp_port_open_async(self, target: str, port: int, timeout: float = 0.5) -> bool:
        writer = None
        try:
            _reader, writer = await asyncio.wait_for(
                asyncio.open_connection(target, port),
                timeout=timeout,
            )
            return True
        except (OSError, asyncio.TimeoutError):
            return False
        finally:
            if writer is not None:
                with suppress(Exception):
                    writer.close()
                    await writer.wait_closed()

    async def _wake_host(self, *, force: bool) -> bool:
        """Asynchronously wake a suspended LAN host via WoL; returns True if a WoL packet was sent."""
        cfg = self._load_wol_config()
        if not cfg:
            return False
        ip = str(cfg.get('ip') or '')
        mac = str(cfg.get('mac') or '')
        broadcast = str(cfg.get('broadcast') or '255.255.255.255')
        mdns = str(cfg.get('mdns') or '')
        port = int(cfg.get('port') or 22)
        wait_secs = float(cfg.get('wait_secs') or ssh_util.DEFAULT_WOL_WAIT_SECS)
        probe_target = ip or mdns
        if not mac or not probe_target:
            return False

        if not force:
            if await self._tcp_port_open_async(probe_target, port, timeout=0.4):
                return False
            if ip and not ssh_util.is_same_lan(ip):
                return False

        if not ssh_util.send_wol_packet(mac, broadcast):
            return False

        started = time.monotonic()
        deadline = started + max(0.2, wait_secs)
        resent = False
        last_shown = -1
        loop = asyncio.get_running_loop()

        while not self._stop and self.clients and time.monotonic() < deadline:
            elapsed = time.monotonic() - started
            if not resent and elapsed >= 5.0:
                ssh_util.send_wol_packet(mac, broadcast)
                resent = True

            secs = int(elapsed)
            if secs != last_shown:
                last_shown = secs
                self._broadcast_state(
                    'waking',
                    f'Waking {self.host} via Wake-on-LAN ({secs}s)…',
                )

            if await self._tcp_port_open_async(probe_target, port, timeout=0.5):
                # Give Avahi/mDNS a brief moment if needed so HostName <host>.local resolves
                if mdns and mdns != probe_target:
                    mdns_deadline = time.monotonic() + 2.5
                    while not self._stop and time.monotonic() < mdns_deadline:
                        try:
                            await asyncio.wait_for(loop.getaddrinfo(mdns, port), timeout=0.5)
                            break
                        except (OSError, asyncio.TimeoutError):
                            await asyncio.sleep(0.2)
                with suppress(Exception):
                    ssh_util.unlink_dead_cm_sockets()
                total = time.monotonic() - started
                self._broadcast_state('connecting', f'{self.host} is awake ({total:.1f}s)')
                return True
            await asyncio.sleep(0.3)

        if not self._stop and self.clients:
            self._broadcast_state(
                'disconnected',
                f'{self.host} did not respond within {int(wait_secs)}s',
            )
        return True

    def _broadcast_state(self, state: str, detail: str = '', **extra: Any) -> None:
        self.state = state
        self.last_error = detail
        payload: dict[str, Any] = {
            'host': self.host,
            'state': state,
            'detail': detail,
            'can_wake': self._can_wake(),
        }
        if extra:
            payload.update(extra)
        frame = mux_proto.encode_json_frame(0, mux_proto.MSG_TUNNEL_STATE, payload)
        for cl in list(self.clients.values()):
            cl.enqueue(frame)

    def _send_attach_for_client(
        self,
        client: ClientConn,
        *,
        is_reconnect: bool,
        force_create: bool = False,
        bare_shell: bool = False,
    ) -> None:
        req = dict(client.req)
        if client.session:
            req['session'] = client.session
        req['cols'] = client.cols
        req['rows'] = client.rows
        if force_create:
            req['is_reconnect'] = False
            req['no_create'] = False
            if bare_shell:
                req['exec_cmd'] = ''
                req['resurrect_cmd'] = ''
                req['prefill_cmd'] = ''
        else:
            req['is_reconnect'] = bool(is_reconnect)
            # Never re-run one-shot exec/resurrect/prefill on reconnect, and never silently
            # spawn a bare shell if the remote session vanished (e.g. after a host reboot).
            if is_reconnect:
                req['exec_cmd'] = ''
                req['resurrect_cmd'] = ''
                req['prefill_cmd'] = ''
                if client.attached_once and client.session and 'no_create' in self.remote_caps:
                    req['no_create'] = True
        self._tx_q.put_control(mux_proto.encode_json_frame(client.stream_id, mux_proto.MSG_ATTACH, req))

    def _build_tunnel_argv(self, *, force_no_cm: bool) -> tuple[list[str], str, str]:
        override = self.bridge.relay_cmd_override
        if override:
            return (list(override), '', '')

        mux_opts = self._effective_mux_opts()
        ssh_bin = ssh_util.get_ssh_bin()
        connect_timeout = int(mux_opts.get('connect_timeout', 8))
        extra_opts: list[str] = [
            '-e', 'none',
            '-o', 'BatchMode=yes',
            '-o', f'ConnectTimeout={connect_timeout}',
        ]
        # Respect ~/.ssh/config ServerAliveInterval/ServerAliveCountMax unless explicitly
        # overridden in [transport.mux] (so roaming SSH proxies keep their configured window).
        if 'server_alive_interval' in mux_opts:
            sai = int(mux_opts['server_alive_interval'])
            extra_opts.extend(['-o', f'ServerAliveInterval={sai}'])
            if sai > 0 and 'server_alive_count_max' in mux_opts:
                extra_opts.extend(['-o', f'ServerAliveCountMax={int(mux_opts["server_alive_count_max"])}'])
        elif 'server_alive_count_max' in mux_opts:
            extra_opts.extend(['-o', f'ServerAliveCountMax={int(mux_opts["server_alive_count_max"])}'])
        if force_no_cm:
            extra_opts.extend(['-o', 'ControlMaster=no', '-o', 'ControlPath=none'])

        ctl_remote_dir = _cached_remote_ctl_dir(self.host)
        local_ctl_sock, ktag = _resolve_local_ctl_sock(self.host, self.local_ctl_hint)
        self.active_local_ctl_sock = local_ctl_sock
        ctl_remote_abs = ''
        if local_ctl_sock and ctl_remote_dir:
            rand_tok = secrets.token_hex(6)
            ctl_remote_abs = f'{ctl_remote_dir.rstrip("/")}/kmux-ctl-mux-{ktag}-{rand_tok}.sock'
            extra_opts.extend([
                '-o', 'ExitOnForwardFailure=no',
                '-o', 'StreamLocalBindUnlink=yes',
                '-R', f'{ctl_remote_abs}:{local_ctl_sock}',
            ])

        argv = [ssh_bin, '-T', *extra_opts, '--', self.host, f'sh -c {ssh_util.quote_remote_arg(REMOTE_RELAY_SH)}']
        return (argv, ctl_remote_abs, ctl_remote_dir)

    async def _request_kitty_before_reconnect(
        self,
        *,
        reset: bool,
        auth_failed: bool,
        auto: bool,
        reason: str,
    ) -> bool:
        """Ask Kitty's local ctl socket if an external plugin handles pre-reconnect prep for `self.host`."""
        sock_path = _resolve_kitty_local_ctl_sock(self.local_ctl_hint or self.active_local_ctl_sock)
        if not sock_path:
            return False
        wid = 0
        for cl in list(self.clients.values()):
            raw_wid = str(cl.req.get('kitty_window_id') or '').strip()
            if raw_wid.isdigit():
                wid = int(raw_wid)
                break
        payload_str = json.dumps({
            'host': self.host,
            'reset': bool(reset),
            'auth_failed': bool(auth_failed),
            'auto': bool(auto),
            'reason': str(reason or '')[:240],
        }, separators=(',', ':'))
        req = (json.dumps({
            'op': 'signal',
            'window_id': wid,
            'kind': 'before_reconnect',
            'payload': payload_str,
        }, separators=(',', ':')) + '\n').encode('utf-8')
        writer = None
        try:
            reader, writer = await asyncio.wait_for(asyncio.open_unix_connection(sock_path), timeout=0.5)
            writer.write(req)
            await asyncio.wait_for(writer.drain(), timeout=0.5)
            raw = await asyncio.wait_for(reader.readline(), timeout=0.5)
            if not raw:
                return False
            resp = json.loads(raw.decode('utf-8', errors='replace'))
            return bool(isinstance(resp, dict) and resp.get('ok') and resp.get('handled'))
        except Exception:
            return False
        finally:
            if writer is not None:
                with suppress(Exception):
                    writer.close()
                    await writer.wait_closed()

    async def _run_before_reconnect_hook(
        self,
        *,
        reset: bool,
        auth_failed: bool,
        auto: bool,
        reason: str,
    ) -> tuple[str, str, bool]:
        """Coordinate pre-reconnect plugin preparation for `self.host` before spawning SSH.

        Returns `(outcome, detail, auth_failed)` where `outcome` is `'proceed'`, `'paused'`, or `'stop'`.
        """
        # Clear before awaiting the ctl socket so synchronous plugin wakeups are never lost.
        self._retry_ev.clear()
        self._hook_pause_req = None
        self._hook_wake_proceed = False
        handled = await self._request_kitty_before_reconnect(
            reset=reset,
            auth_failed=auth_failed,
            auto=auto,
            reason=reason,
        )
        if not handled:
            return ('proceed', '', False)

        self._broadcast_state(
            'connecting',
            reason or '',
            preparing=True,
        )
        deadline = time.monotonic() + max(0.5, float(self.bridge.hook_wait_timeout))
        while not self._stop:
            if self._hook_pause_req is not None:
                p_det, p_auth = self._hook_pause_req
                self._hook_pause_req = None
                self._retry_ev.clear()
                return ('paused', p_det or reason or 'Pre-reconnect hook cancelled', p_auth)
            if self._hook_wake_proceed:
                self._hook_wake_proceed = False
                self._retry_ev.clear()
                return ('proceed', '', False)
            if self._manual_retry_requested:
                self._manual_retry_requested = False
                self._retry_ev.clear()
                rehandled = await self._request_kitty_before_reconnect(
                    reset=self._force_reset,
                    auth_failed=auth_failed,
                    auto=False,
                    reason=reason,
                )
                if not rehandled:
                    return ('proceed', '', False)
                deadline = time.monotonic() + max(0.5, float(self.bridge.hook_wait_timeout))
                continue
            if not self.clients:
                if self._empty_since is not None and (time.monotonic() - self._empty_since) >= self.bridge.host_idle_secs:
                    return ('stop', '', False)
            rem = deadline - time.monotonic()
            if rem <= 0.0:
                return ('paused', reason or 'Pre-reconnect hook timed out — press Enter to retry', True)
            try:
                await asyncio.wait_for(self._retry_ev.wait(), timeout=min(1.0, rem))
                self._retry_ev.clear()
            except asyncio.TimeoutError:
                pass
        return ('stop', '', False)

    async def _park_paused(self, detail: str, *, auth_failed: bool) -> bool:
        """Broadcast `paused` and wait until woken by `MSG_RETRY_NOW`, stop, or idle timeout."""
        self._broadcast_state(
            'paused',
            detail or 'connection closed',
            paused=True,
            auth_failed=bool(auth_failed),
        )
        while not self._stop and not self._retry_ev.is_set():
            if not self.clients:
                if self._empty_since is not None and (time.monotonic() - self._empty_since) >= self.bridge.host_idle_secs:
                    self.state = 'idle'
                    return False
            try:
                await asyncio.wait_for(self._retry_ev.wait(), timeout=1.0)
                break
            except asyncio.TimeoutError:
                pass
        if self._stop:
            return False
        self._retry_ev.clear()
        return True

    async def _run_loop(self) -> None:
        backoff_idx = 0
        total_attempts = 0
        disconnect_attempt = 0
        disconnect_since: float | None = None
        auth_fail_count = 0
        last_reason = ''
        last_was_auth_fail = False
        while not self._stop:
            if not self.clients:
                if self._empty_since is not None and (time.monotonic() - self._empty_since) >= self.bridge.host_idle_secs:
                    self.state = 'idle'
                    return
                try:
                    await asyncio.wait_for(self._retry_ev.wait(), timeout=1.0)
                    self._retry_ev.clear()
                except asyncio.TimeoutError:
                    pass
                continue

            if self._hook_pause_req is not None:
                p_det, p_auth = self._hook_pause_req
                self._hook_pause_req = None
                if not await self._park_paused(p_det or last_reason, auth_failed=p_auth):
                    return
                backoff_idx = 0
                disconnect_attempt = 0
                disconnect_since = None
                auth_fail_count = 0
                continue

            skip_hook = self._skip_next_hook
            self._skip_next_hook = False
            self._hook_wake_proceed = False
            manual_retry = self._manual_retry_requested
            self._manual_retry_requested = False

            wake_req = self._wake_req
            self._wake_req = ''
            if wake_req:
                # Wake-on-LAN is strictly manual-only (triggered only by explicit [w] wake).
                woke = await self._wake_host(force=(wake_req == 'force'))
                if self._stop:
                    return
                if not self.clients:
                    self.state = 'idle'
                    return
                if woke:
                    backoff_idx = 0
                    disconnect_attempt = 0
                    disconnect_since = None
                    auth_fail_count = 0
                    self._force_reset = True

            should_run_hook = (
                not skip_hook
                and (
                    total_attempts > 0
                    or manual_retry
                    or any(cl.attached_once for cl in self.clients.values())
                )
            )
            if should_run_hook:
                outcome, p_det, p_auth = await self._run_before_reconnect_hook(
                    reset=self._force_reset,
                    auth_failed=last_was_auth_fail,
                    auto=not manual_retry,
                    reason=last_reason,
                )
                if outcome == 'stop':
                    self.state = 'idle'
                    return
                if outcome == 'paused':
                    if not await self._park_paused(p_det or last_reason, auth_failed=p_auth):
                        return
                    backoff_idx = 0
                    disconnect_attempt = 0
                    disconnect_since = None
                    auth_fail_count = 0
                    continue
                self._skip_next_hook = False
                self._hook_wake_proceed = False
                self._manual_retry_requested = False

            total_attempts += 1
            disconnect_attempt += 1
            if total_attempts > 1:
                self.reconnect_count += 1
            force_no_cm = self._force_reset
            self._force_reset = False
            self._retry_ev.clear()
            self._broadcast_state(
                'connecting',
                '' if disconnect_attempt == 1 else f'attempt {disconnect_attempt}',
                attempt=disconnect_attempt,
            )

            reason, fatal_code = await self._run_single_connection(force_no_cm=force_no_cm)
            now = time.monotonic()
            uptime = (now - self._connected_at) if self._connected_at is not None else 0.0

            if self._stop:
                break
            if fatal_code == 'relay_not_found':
                err_frame = mux_proto.encode_json_frame(1, mux_proto.MSG_ATTACH_ERR, {
                    'code': 'relay_not_found',
                    'message': reason or 'kmux-relay not installed on remote host',
                    'retryable': False,
                })
                for cl in list(self.clients.values()):
                    cl.enqueue(err_frame)
                self.state = 'error'
                self.last_error = reason
                # Wait briefly for clients to detach/fallback
                await asyncio.sleep(0.5)
                if not self.clients:
                    self.state = 'idle'
                    return
                continue

            if not self.clients:
                self.state = 'idle'
                return

            if uptime >= STABLE_UPTIME_SECS:
                backoff_idx = 0
                disconnect_attempt = 0
                disconnect_since = None
                auth_fail_count = 0
                last_was_auth_fail = False
            if disconnect_since is None:
                disconnect_since = now

            last_reason = reason or 'connection closed'
            mux_opts = self._effective_mux_opts()
            max_auto_secs = float(mux_opts.get('auto_reconnect_max_secs', self.bridge.auto_reconnect_max_secs))
            auth_pause_after = int(mux_opts.get('auth_fail_pause_after', self.bridge.auth_fail_pause_after))

            if is_auth_failure(reason):
                auth_fail_count += 1
                last_was_auth_fail = True
            else:
                auth_fail_count = 0
                last_was_auth_fail = False

            if self._skip_next_hook or self._wake_req:
                backoff_idx = 0
                disconnect_attempt = 0
                disconnect_since = None
                auth_fail_count = 0
                last_was_auth_fail = False
                continue

            auth_paused = auth_pause_after > 0 and auth_fail_count >= auth_pause_after
            time_paused = max_auto_secs > 0.0 and (now - disconnect_since) >= max_auto_secs

            if auth_paused or time_paused:
                if auth_paused and not should_run_hook:
                    outcome, p_det, p_auth = await self._run_before_reconnect_hook(
                        reset=False,
                        auth_failed=True,
                        auto=True,
                        reason=last_reason,
                    )
                    if outcome == 'stop':
                        self.state = 'idle'
                        return
                    if outcome == 'proceed' and self._skip_next_hook:
                        backoff_idx = 0
                        disconnect_attempt = 0
                        disconnect_since = None
                        auth_fail_count = 0
                        last_was_auth_fail = False
                        continue
                    if outcome == 'paused' and p_det:
                        last_reason = p_det
                if not await self._park_paused(last_reason, auth_failed=auth_paused):
                    return
                backoff_idx = 0
                disconnect_attempt = 0
                disconnect_since = None
                auth_fail_count = 0
                continue

            if auth_fail_count > 0:
                delay = 2.0
            else:
                delay = BACKOFF_SECS[min(backoff_idx, len(BACKOFF_SECS) - 1)]
                backoff_idx = min(backoff_idx + 1, len(BACKOFF_SECS) - 1)
            self._broadcast_state(
                'disconnected',
                last_reason,
                retry_in=delay,
                attempt=disconnect_attempt,
            )

            try:
                await asyncio.wait_for(self._retry_ev.wait(), timeout=delay)
                self._retry_ev.clear()
                backoff_idx = 0
                disconnect_attempt = 0
                disconnect_since = None
                auth_fail_count = 0
            except asyncio.TimeoutError:
                pass

    async def _run_single_connection(self, *, force_no_cm: bool) -> tuple[str, str]:
        argv, ctl_remote_abs, ctl_remote_dir = self._build_tunnel_argv(force_no_cm=force_no_cm)
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=2 * 1024 * 1024,
            )
        except OSError as exc:
            return (f'failed to spawn ssh: {exc}', '')

        self._proc = proc
        self.ssh_pid = proc.pid
        self.remote_pid = None
        self._connected_at = None
        self.remote_caps.clear()
        self.last_rtt_ms = None
        self._latency.reset()
        self._prev_latency_health = 'ok'
        self._latency_notify_sent_at = None
        self._hello_ack_ev.clear()
        self._tx_q.clear_and_reopen()

        stderr_lines: list[str] = []

        async def _drain_stderr() -> None:
            assert proc.stderr is not None
            try:
                while True:
                    line = await proc.stderr.readline()
                    if not line:
                        break
                    txt = line.decode('utf-8', errors='replace').strip()
                    if txt:
                        stderr_lines.append(txt)
                        if len(stderr_lines) > 8:
                            stderr_lines.pop(0)
            except Exception:
                pass

        async def _writer_loop() -> None:
            assert proc.stdin is not None
            try:
                while True:
                    raw = await self._tx_q.get()
                    if raw is None:
                        return
                    proc.stdin.write(raw)
                    self.bytes_tx += len(raw)
                    if not self._tx_q.has_pending():
                        await proc.stdin.drain()
            except (OSError, ConnectionError, asyncio.CancelledError):
                pass

        async def _reader_loop() -> None:
            assert proc.stdout is not None
            try:
                while True:
                    item = await _read_frame_async(proc.stdout)
                    if item is None:
                        return
                    sid, mtype, _flags, payload = item
                    self.bytes_rx += mux_proto.FRAME_HEADER_LEN + len(payload)
                    self._handle_relay_frame(sid, mtype, payload)
            except (OSError, EOFError, ValueError, asyncio.CancelledError):
                pass

        async def _watchdog_loop() -> None:
            try:
                await asyncio.wait_for(self._hello_ack_ev.wait(), timeout=HELLO_TIMEOUT_SECS)
            except asyncio.TimeoutError:
                with suppress(ProcessLookupError, OSError):
                    proc.terminate()
                return

            mux_opts = self._effective_mux_opts()
            ping_iv = float(mux_opts.get('ping_interval', self.bridge.ping_interval))
            ping_to = float(mux_opts.get('ping_timeout', self.bridge.ping_timeout))
            ping_max_misses = max(1, int(mux_opts.get('ping_max_misses', self.bridge.ping_max_misses)))
            ping_kill = bool(mux_opts.get('ping_kill', self.bridge.ping_kill))
            warn_ms = int(mux_opts.get('latency_warn_ms', DEFAULT_LATENCY_WARN_MS))
            deg_ms = int(mux_opts.get('latency_degraded_ms', DEFAULT_LATENCY_DEGRADED_MS))
            spike_ratio = float(mux_opts.get('latency_spike_ratio', DEFAULT_LATENCY_SPIKE_RATIO))
            burst_iv = float(mux_opts.get('latency_burst_interval', DEFAULT_LATENCY_BURST_INTERVAL))
            notify_enabled = bool(mux_opts.get('latency_notify', DEFAULT_LATENCY_NOTIFY))
            notify_cooldown = float(mux_opts.get('latency_notify_cooldown', DEFAULT_LATENCY_NOTIFY_COOLDOWN))
            burst_spacing = min(DEFAULT_LATENCY_BURST_SPACING_SECS, max(0.05, ping_iv))
            missed_pings = 0
            next_burst_at: float | None = (time.monotonic() + burst_iv) if burst_iv > 0.0 else None

            async def _send_one_ping() -> tuple[int | None, bool]:
                """Send one PING/PONG probe. Returns `(rtt_ms_or_None, should_abort_tunnel)`."""
                nonlocal missed_pings
                token = struct.pack('>Q', int(time.monotonic() * 1_000_000) & 0xFFFFFFFFFFFFFFFF)
                self._pending_ping_id = token
                self._pending_ping_sent = time.monotonic()
                self._pong_ev.clear()
                self._tx_q.put_control(mux_proto.encode_frame(0, mux_proto.MSG_PING, token))
                try:
                    await asyncio.wait_for(self._pong_ev.wait(), timeout=ping_to)
                    missed_pings = 0
                    rtt = self.last_rtt_ms if self.last_rtt_ms is not None else 0
                    self._latency.record_rtt(rtt)
                    return (rtt, False)
                except asyncio.TimeoutError:
                    missed_pings += 1
                    self._latency.record_timeout(int(round(ping_to * 1000)))
                    if ping_kill and missed_pings >= ping_max_misses:
                        self.last_error = 'ping timeout'
                        with suppress(ProcessLookupError, OSError):
                            proc.terminate()
                        return (None, True)
                    if not ping_kill:
                        self.last_rtt_ms = None
                    return (None, False)

            def _evaluate_latency() -> dict[str, Any]:
                snap = self._latency.snapshot(warn_ms=warn_ms, degraded_ms=deg_ms)
                health = str(snap.get('health') or 'ok')
                prev = self._prev_latency_health
                self._prev_latency_health = health
                if health == 'degraded' and prev != 'degraded' and notify_enabled:
                    now_m = time.monotonic()
                    if (
                        self._latency_notify_sent_at is None
                        or (now_m - self._latency_notify_sent_at) >= notify_cooldown
                    ):
                        self._latency_notify_sent_at = now_m
                        self._notify_kitty_latency_degraded(snap)
                return snap

            while not self._stop and proc.returncode is None:
                if ping_iv <= 0.0:
                    await asyncio.sleep(1.0)
                    if not self.clients and self._empty_since is not None:
                        if (time.monotonic() - self._empty_since) >= self.bridge.host_idle_secs:
                            self._tx_q.put_control(mux_proto.encode_frame(0, mux_proto.MSG_SHUTDOWN))
                            await asyncio.sleep(0.1)
                            with suppress(ProcessLookupError, OSError):
                                proc.terminate()
                            return
                    continue
                base_sleep = ping_iv if (missed_pings == 0 or not ping_kill) else min(1.0, ping_iv)
                if next_burst_at is not None and missed_pings == 0:
                    until_burst = max(0.25, next_burst_at - time.monotonic())
                    base_sleep = min(base_sleep, until_burst)
                if base_sleep >= 2.0:
                    sleep_iv = max(0.25, base_sleep + random.uniform(-0.35, 0.35))
                else:
                    sleep_iv = base_sleep
                await asyncio.sleep(sleep_iv)
                if self._stop or proc.returncode is not None:
                    return
                if not self.clients and self._empty_since is not None:
                    if (time.monotonic() - self._empty_since) >= self.bridge.host_idle_secs:
                        self._tx_q.put_control(mux_proto.encode_frame(0, mux_proto.MSG_SHUTDOWN))
                        await asyncio.sleep(0.1)
                        with suppress(ProcessLookupError, OSError):
                            proc.terminate()
                        return

                rtt, abort = await _send_one_ping()
                if abort:
                    return
                if rtt is None:
                    _evaluate_latency()
                    continue

                now_m = time.monotonic()
                first_was_spike = self._latency.is_spike(rtt, warn_ms=warn_ms, spike_ratio=spike_ratio, now=now_m)
                periodic_due = (
                    next_burst_at is not None
                    and (now_m + 0.4) >= next_burst_at
                    and bool(self.clients)
                )
                burst_had_spike = first_was_spike
                if (first_was_spike or periodic_due) and DEFAULT_LATENCY_BURST_PROBES > 1:
                    for _ in range(DEFAULT_LATENCY_BURST_PROBES - 1):
                        if self._stop or proc.returncode is not None:
                            return
                        await asyncio.sleep(burst_spacing)
                        if self._stop or proc.returncode is not None:
                            return
                        b_rtt, b_abort = await _send_one_ping()
                        if b_abort:
                            return
                        if b_rtt is None:
                            burst_had_spike = True
                            break
                        if self._latency.is_spike(b_rtt, warn_ms=warn_ms, spike_ratio=spike_ratio):
                            burst_had_spike = True

                snap = _evaluate_latency()
                health = str(snap.get('health') or 'ok')
                now_after = time.monotonic()
                if burst_had_spike and health == 'ok':
                    # Single-burst spike: schedule a quick follow-up burst to confirm periodic stalls
                    # or clear isolated transient blips.
                    recheck_delay = min(DEFAULT_LATENCY_RECHECK_SECS, max(0.2, ping_iv))
                    next_burst_at = now_after + recheck_delay
                elif health in ('elevated', 'degraded'):
                    # Check faster while degraded so recovery clears promptly.
                    recheck_delay = min(15.0, max(0.2, min(ping_iv, DEFAULT_LATENCY_RECHECK_SECS))) if ping_iv < DEFAULT_LATENCY_RECHECK_SECS else max(DEFAULT_LATENCY_RECHECK_SECS, min(ping_iv, 15.0))
                    next_burst_at = now_after + recheck_delay
                elif periodic_due or (first_was_spike and burst_iv > 0.0):
                    next_burst_at = (now_after + burst_iv) if burst_iv > 0.0 else None

        stderr_task = asyncio.create_task(_drain_stderr())
        writer_task = asyncio.create_task(_writer_loop())
        reader_task = asyncio.create_task(_reader_loop())
        watchdog_task = asyncio.create_task(_watchdog_loop())

        # Send HELLO immediately
        self._tx_q.put_control(mux_proto.encode_json_frame(0, mux_proto.MSG_HELLO, {
            'version': mux_proto.PROTO_VERSION,
            'host': self.host,
            'ctl_remote_sock': ctl_remote_abs,
            'ctl_remote_dir': ctl_remote_dir,
        }))

        # Wait for reader EOF or process exit
        await reader_task
        self.remote_caps.clear()
        self._fail_pending_rpcs('tunnel_disconnected')
        watchdog_task.cancel()
        self._tx_q.close()
        writer_task.cancel()
        with suppress(asyncio.CancelledError, Exception):
            await asyncio.gather(watchdog_task, writer_task, return_exceptions=True)
        if proc.returncode is None:
            with suppress(ProcessLookupError, OSError):
                proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=1.5)
            except asyncio.TimeoutError:
                with suppress(ProcessLookupError, OSError):
                    proc.kill()
                with suppress(Exception):
                    await proc.wait()
        with suppress(Exception):
            await asyncio.wait_for(stderr_task, timeout=0.5)

        self._proc = None
        self.ssh_pid = None
        self.last_rtt_ms = None
        self._latency.reset()
        self._prev_latency_health = 'ok'
        rc = proc.returncode
        raw_stderr = '\n'.join(stderr_lines)
        if rc == 127 or 'kmux-relay not found' in raw_stderr:
            err_msg = ' | '.join(stderr_lines[-2:]) if stderr_lines else ''
            return (err_msg or 'kmux-relay not found on remote host', 'relay_not_found')
        err_msg = ssh_util._extract_concise_ssh_error(raw_stderr) if raw_stderr else ''
        if not err_msg and stderr_lines:
            err_msg = ' | '.join(stderr_lines[-2:])
        if not err_msg and self.last_error == 'ping timeout':
            err_msg = 'tunnel ping timeout'
        elif not err_msg:
            err_msg = f'ssh exited ({rc})'
        return (err_msg, '')

    def _enqueue_session_lost(self, cl: ClientConn, code: str, message: str) -> None:
        """Deliver `host_rebooted`/`session_gone` safely to both new and legacy `mux_attach.py` panes."""
        if cl.req.get('supports_host_rebooted'):
            cl.enqueue(mux_proto.encode_json_frame(1, mux_proto.MSG_ATTACH_ERR, {
                'code': code,
                'message': message,
                'retryable': False,
            }))
        else:
            # Legacy mux_attach.py exits on retryable=False ATTACH_ERR (which could close tabs
            # and trigger delete_workspace_if_owner). Keep it safely paused instead!
            cl.enqueue(mux_proto.encode_json_frame(0, mux_proto.MSG_TUNNEL_STATE, {
                'host': self.host,
                'state': 'paused',
                'detail': message,
                'paused': True,
            }))

    def _notify_kitty_host_rebooted(self, clients: list[ClientConn]) -> None:
        now = time.monotonic()
        if self._reboot_signal_sent_at is not None and (now - self._reboot_signal_sent_at) < 2.0:
            return
        sock_path = _resolve_kitty_local_ctl_sock(self.local_ctl_hint or self.active_local_ctl_sock)
        if not sock_path:
            return
        wid = 0
        for cl in clients:
            raw_wid = str(cl.req.get('kitty_window_id') or '').strip()
            if raw_wid.isdigit() and str(cl.req.get('ws_id') or '').strip():
                wid = int(raw_wid)
                break
        if wid <= 0:
            for cl in clients:
                raw_wid = str(cl.req.get('kitty_window_id') or '').strip()
                if raw_wid.isdigit():
                    wid = int(raw_wid)
                    break
        if wid > 0:
            self._reboot_signal_sent_at = now
            _send_kitty_local_signal_bg(sock_path, wid, 'host_rebooted', self.host)

    def _notify_kitty_latency_degraded(self, snap: dict[str, Any]) -> None:
        sock_path = _resolve_kitty_local_ctl_sock(self.local_ctl_hint or self.active_local_ctl_sock)
        if not sock_path:
            return
        wid = 0
        for cl in list(self.clients.values()):
            raw_wid = str(cl.req.get('kitty_window_id') or '').strip()
            if raw_wid.isdigit():
                wid = int(raw_wid)
                break
        payload = json.dumps({
            'host': self.host,
            'last_rtt_ms': snap.get('last_rtt_ms'),
            'p50_ms': snap.get('p50_ms'),
            'p90_ms': snap.get('p90_ms'),
            'max_ms': snap.get('max_ms'),
            'baseline_ms': snap.get('baseline_ms'),
            'sample_count': snap.get('sample_count', 0),
            'missed_pings': snap.get('missed_pings', 0),
            'ping_timeout_ms': snap.get('ping_timeout_ms', 0),
            'health': str(snap.get('health') or 'degraded'),
        }, separators=(',', ':'))
        _send_kitty_local_signal_bg(sock_path, wid, 'latency_degraded', payload)

    def _handle_relay_frame(self, sid: int, mtype: int, payload: bytes) -> None:
        if mtype == mux_proto.MSG_HELLO_ACK:
            ack = mux_proto.decode_json_payload(payload)
            self.remote_pid = int(ack.get('server_pid') or 0) or None
            raw_caps = ack.get('caps')
            self.remote_caps = {str(c) for c in raw_caps} if isinstance(raw_caps, list) else set()
            new_boot_id = str(ack.get('boot_id') or '').strip()
            host_rebooted = bool(self.remote_boot_id and new_boot_id and new_boot_id != self.remote_boot_id)
            if new_boot_id:
                self.remote_boot_id = new_boot_id
            self.state = 'connected'
            self._connected_at = time.monotonic()
            self.last_error = ''
            self._hello_ack_ev.set()
            # Re-attach all active panes over the newly established tunnel (never spawning empty
            # shells over wiped sessions after a remote host reboot).
            rebooted_clients: list[ClientConn] = []
            for cl in list(self.clients.values()):
                if host_rebooted and cl.attached_once:
                    self._enqueue_session_lost(cl, 'host_rebooted', 'remote host rebooted — sessions lost')
                    rebooted_clients.append(cl)
                else:
                    self._send_attach_for_client(cl, is_reconnect=cl.attached_once)
            if rebooted_clients:
                self._notify_kitty_host_rebooted(rebooted_clients)
            if self.focused_stream_id:
                self.set_focus(stream_id=self.focused_stream_id)
            return

        if mtype == mux_proto.MSG_PONG:
            if payload == self._pending_ping_id:
                self.last_rtt_ms = max(0, int((time.monotonic() - self._pending_ping_sent) * 1000))
                self._pong_ev.set()
            return

        if mtype == mux_proto.MSG_RPC_RESP:
            resp = mux_proto.decode_json_payload(payload)
            rid = int(resp.get('id') or 0)
            fut = self._pending_rpcs.pop(rid, None)
            if fut is not None and not fut.done():
                fut.set_result(resp)
            return

        cl = self.clients.get(sid)
        if cl is None:
            return

        if mtype == mux_proto.MSG_PTY_OUT:
            cl.enqueue(mux_proto.encode_frame(1, mux_proto.MSG_PTY_OUT, payload))
        elif mtype == mux_proto.MSG_ATTACH_OK:
            info = mux_proto.decode_json_payload(payload)
            if info.get('session'):
                cl.session = str(info['session'])
            cl.attached_once = True
            cl.enqueue(mux_proto.encode_json_frame(1, mux_proto.MSG_ATTACH_OK, {
                'session': cl.session,
                'stream_id': sid,
                'reconnected': bool(info.get('reconnected')),
            }))
        elif mtype == mux_proto.MSG_ATTACH_ERR:
            ae = mux_proto.decode_json_payload(payload)
            code = str(ae.get('code') or '')
            if code in ('host_rebooted', 'session_gone'):
                msg = str(ae.get('message') or 'remote session lost')
                self._enqueue_session_lost(cl, code, msg)
                if code == 'host_rebooted':
                    self._notify_kitty_host_rebooted([cl])
            else:
                cl.enqueue(mux_proto.encode_frame(1, mux_proto.MSG_ATTACH_ERR, payload))
        elif mtype == mux_proto.MSG_EXITED:
            cl.enqueue(mux_proto.encode_frame(1, mux_proto.MSG_EXITED, payload))
            # Remove without sending redundant DETACH back to relay
            self.remove_client(sid, send_detach=False)


class MuxBridge:
    def __init__(
        self,
        sock_path: str,
        *,
        ping_interval: float = DEFAULT_PING_INTERVAL,
        ping_timeout: float = DEFAULT_PING_TIMEOUT,
        ping_max_misses: int = DEFAULT_PING_MAX_MISSES,
        ping_kill: bool = True,
        auto_reconnect_max_secs: float = DEFAULT_AUTO_RECONNECT_MAX_SECS,
        auth_fail_pause_after: int = DEFAULT_AUTH_FAIL_PAUSE_AFTER,
        host_idle_secs: float = DEFAULT_HOST_IDLE_SECS,
        bridge_idle_secs: float = DEFAULT_BRIDGE_IDLE_SECS,
        hook_wait_timeout: float = HOOK_WAIT_TIMEOUT_SECS,
        relay_cmd_override: list[str] | None = None,
    ) -> None:
        self.sock_path = sock_path
        self.ping_interval = ping_interval
        self.ping_timeout = ping_timeout
        self.ping_max_misses = ping_max_misses
        self.ping_kill = ping_kill
        self.auto_reconnect_max_secs = auto_reconnect_max_secs
        self.auth_fail_pause_after = auth_fail_pause_after
        self.host_idle_secs = host_idle_secs
        self.bridge_idle_secs = bridge_idle_secs
        self.hook_wait_timeout = hook_wait_timeout
        self.relay_cmd_override = relay_cmd_override

        self.started_at = time.monotonic()
        self.tunnels: dict[str, HostTunnel] = {}
        self._next_stream_id = 1
        self._stop_ev: asyncio.Event | None = None
        self._last_active = time.monotonic()
        self._lock_fd: int | None = None

    def _alloc_stream_id(self) -> int:
        sid = self._next_stream_id
        self._next_stream_id = (sid % 0x7FFFFFFF) + 1
        return sid

    def _get_tunnel(self, host: str) -> HostTunnel:
        t = self.tunnels.get(host)
        if t is None:
            t = HostTunnel(self, host)
            self.tunnels[host] = t
        return t

    def total_clients(self) -> int:
        return sum(len(t.clients) for t in self.tunnels.values())

    def status_payload(self) -> dict[str, Any]:
        return {
            'bridge_pid': os.getpid(),
            'uptime_secs': int(max(0.0, time.monotonic() - self.started_at)),
            'total_clients': self.total_clients(),
            'tunnels': [t.status_dict() for _, t in sorted(self.tunnels.items())],
        }

    async def handle_local_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        self._last_active = time.monotonic()
        client: ClientConn | None = None
        tunnel: HostTunnel | None = None
        try:
            while True:
                item = await _read_frame_async(reader)
                if item is None:
                    break
                _sid, mtype, _flags, payload = item
                self._last_active = time.monotonic()

                if mtype == mux_proto.MSG_STATUS_REQ:
                    writer.write(mux_proto.encode_json_frame(0, mux_proto.MSG_STATUS_RESP, self.status_payload()))
                    await writer.drain()
                    break

                if mtype == mux_proto.MSG_RPC_REQ:
                    req = mux_proto.decode_json_payload(payload)
                    req_id = int(req.get('id') or 0)
                    host = str(req.get('host') or '').strip()
                    method = str(req.get('method') or '').strip()
                    params = req.get('params')
                    if not isinstance(params, dict):
                        params = {}
                    timeout_ms = int(req.get('timeout_ms') or 5000)
                    timeout_s = max(0.1, min(60.0, timeout_ms / 1000.0))
                    t = self.tunnels.get(host) if host else None
                    if t is None or t.state != 'connected':
                        resp: dict[str, Any] = {'id': req_id, 'ok': False, 'error': 'tunnel_not_connected'}
                    else:
                        resp = await t.call_rpc(method, params, timeout=timeout_s)
                        resp['id'] = req_id
                    writer.write(mux_proto.encode_json_frame(0, mux_proto.MSG_RPC_RESP, resp))
                    await writer.drain()
                    break

                if mtype == mux_proto.MSG_RETRY_NOW:
                    cmd = mux_proto.decode_json_payload(payload)
                    host = str(cmd.get('host') or '').strip()
                    reset = bool(cmd.get('reset'))
                    skip_hook = bool(cmd.get('skip_hook'))
                    pause = bool(cmd.get('pause'))
                    wake = bool(cmd.get('wake'))
                    force_wake = bool(cmd.get('force_wake'))
                    detail = str(cmd.get('detail') or '')
                    auth_failed = bool(cmd.get('auth_failed'))
                    manual = not skip_hook and not pause
                    targets = [self.tunnels[host]] if (host and host in self.tunnels) else ([] if host else list(self.tunnels.values()))
                    for t in targets:
                        t.request_retry(
                            reset=reset,
                            skip_hook=skip_hook,
                            pause=pause,
                            detail=detail,
                            auth_failed=auth_failed,
                            manual=manual,
                            wake=wake,
                            force_wake=force_wake,
                        )
                    if client is None:
                        # Control-only client (e.g. wake_host_panes / pause_host_panes)
                        break
                    continue

                if mtype == mux_proto.MSG_FOCUS_HINT:
                    hint = mux_proto.decode_json_payload(payload)
                    host = str(hint.get('host') or '').strip()
                    if host and host in self.tunnels:
                        self.tunnels[host].set_focus(
                            stream_id=int(hint.get('stream_id') or 0),
                            session=str(hint.get('session') or ''),
                        )
                    if client is None:
                        break
                    continue

                if mtype == mux_proto.MSG_SHUTDOWN:
                    if self._stop_ev is not None:
                        self._stop_ev.set()
                    break

                if mtype == mux_proto.MSG_ATTACH and client is None:
                    req = mux_proto.decode_json_payload(payload)
                    host = str(req.get('host') or '').strip()
                    if not mux_proto.is_valid_host(host):
                        writer.write(mux_proto.encode_json_frame(1, mux_proto.MSG_ATTACH_ERR, {
                            'code': 'invalid_host',
                            'message': f'invalid host: {host!r}',
                            'retryable': False,
                        }))
                        await writer.drain()
                        break
                    sid = self._alloc_stream_id()
                    client = ClientConn(sid, host, req, writer)
                    client.start_sender()
                    tunnel = self._get_tunnel(host)
                    tunnel.add_client(client)
                    continue

                if mtype == mux_proto.MSG_ATTACH and client is not None and tunnel is not None:
                    req = mux_proto.decode_json_payload(payload)
                    if req.get('session'):
                        client.session = str(req['session'])
                    for k in ('cols', 'rows', 'local_ctl_sock'):
                        if k in req:
                            client.req[k] = req[k]
                    force_create = bool(req.get('force_create'))
                    bare_shell = bool(req.get('bare_shell'))
                    if tunnel.state == 'connected':
                        tunnel._send_attach_for_client(
                            client,
                            is_reconnect=False if force_create else True,
                            force_create=force_create,
                            bare_shell=bare_shell,
                        )
                    else:
                        tunnel.request_retry(reset=False)
                    continue

                if client is None or tunnel is None:
                    continue

                if mtype == mux_proto.MSG_PTY_IN:
                    tunnel.forward_pty_in(client.stream_id, payload)
                elif mtype == mux_proto.MSG_RESIZE:
                    with suppress(ValueError):
                        c, r = mux_proto.decode_resize(payload)
                        tunnel.forward_resize(client.stream_id, c, r)
                elif mtype == mux_proto.MSG_WINDOW_UPDATE:
                    with suppress(ValueError):
                        delta = mux_proto.decode_window_update(payload)
                        tunnel.forward_window_update(client.stream_id, delta)
                elif mtype == mux_proto.MSG_DETACH:
                    tunnel.remove_client(client.stream_id, send_detach=True)
                    await client.close()
                    client = None
                    break
        except (OSError, EOFError, ValueError, ConnectionError, asyncio.CancelledError):
            pass
        finally:
            if client is not None and tunnel is not None:
                tunnel.remove_client(client.stream_id, send_detach=True)
                await client.close()
            else:
                with suppress(Exception):
                    writer.close()
                    await writer.wait_closed()
            self._last_active = time.monotonic()

    def _acquire_lock(self) -> bool:
        parent = os.path.dirname(self.sock_path)
        if parent:
            os.makedirs(parent, mode=0o700, exist_ok=True)
        lock_path = self.sock_path + '.lock'
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(fd)
            if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                return False
            raise
        os.ftruncate(fd, 0)
        os.write(fd, f'{os.getpid()}\n'.encode('ascii'))
        self._lock_fd = fd
        return True

    def _release_lock(self) -> None:
        if self._lock_fd is not None:
            with suppress(OSError):
                fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
                os.close(self._lock_fd)
            self._lock_fd = None

    async def serve(self) -> int:
        if not self._acquire_lock():
            return 0  # Another bridge instance already holds the lock

        stop_ev = asyncio.Event()
        self._stop_ev = stop_ev

        with suppress(OSError):
            if os.path.exists(self.sock_path):
                os.unlink(self.sock_path)

        server = await asyncio.start_unix_server(
            self.handle_local_client,
            path=self.sock_path,
            limit=2 * 1024 * 1024,
        )
        with suppress(OSError):
            os.chmod(self.sock_path, 0o600)

        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            with suppress(NotImplementedError, ValueError, RuntimeError):
                loop.add_signal_handler(sig, stop_ev.set)

        async def _idle_reaper() -> None:
            if self.bridge_idle_secs <= 0:
                return
            while not stop_ev.is_set():
                await asyncio.sleep(2.0)
                if self.total_clients() == 0 and (time.monotonic() - self._last_active) >= self.bridge_idle_secs:
                    stop_ev.set()
                    return

        reaper = asyncio.create_task(_idle_reaper())
        try:
            await stop_ev.wait()
        finally:
            reaper.cancel()
            server.close()
            with suppress(Exception):
                await server.wait_closed()
            for t in list(self.tunnels.values()):
                await t.shutdown()
            with suppress(OSError):
                if os.path.exists(self.sock_path):
                    os.unlink(self.sock_path)
            self._release_lock()
        return 0


def query_bridge_status(sock_path: str | None = None, *, timeout: float = 1.5) -> dict[str, Any] | None:
    """Query live `mux_bridge.py` status synchronously; return None if bridge isn't running."""
    path = sock_path or mux_proto.default_bridge_sock_path()
    if not os.path.exists(path):
        return None
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(path)
        s.sendall(mux_proto.encode_frame(0, mux_proto.MSG_STATUS_REQ))
        buf = bytearray()
        while True:
            chunk = s.recv(16384)
            if not chunk:
                break
            buf.extend(chunk)
            frames = mux_proto.drain_frames(buf)
            for _sid, mtype, _fl, payload in frames:
                if mtype == mux_proto.MSG_STATUS_RESP:
                    return mux_proto.decode_json_payload(payload)
    except OSError:
        return None
    finally:
        s.close()
    return None


RPC_FALLBACK_ERRORS: frozenset[str] = frozenset((
    'bridge_unavailable',
    'tunnel_not_connected',
    'rpc_unsupported',
    'tunnel_disconnected',
))

_STATUS_CACHE_LOCK = threading.Lock()
_STATUS_CACHE: dict[str, tuple[float, dict[str, tuple[str, frozenset[str]]]]] = {}


def _get_cached_tunnel_states(
    sock_path: str | None = None,
    *,
    cache_ttl: float = 0.75,
) -> dict[str, tuple[str, frozenset[str]]]:
    path = sock_path or mux_proto.default_bridge_sock_path()
    if not os.path.exists(path):
        with _STATUS_CACHE_LOCK:
            _STATUS_CACHE.pop(path, None)
        return {}
    now = time.monotonic()
    with _STATUS_CACHE_LOCK:
        hit = _STATUS_CACHE.get(path)
        if hit is not None and (now - hit[0]) < cache_ttl:
            return hit[1]
    data = query_bridge_status(path, timeout=0.5)
    states: dict[str, tuple[str, frozenset[str]]] = {}
    if isinstance(data, dict):
        for t in data.get('tunnels') or []:
            if isinstance(t, dict) and t.get('host'):
                caps = frozenset(str(c) for c in (t.get('caps') or []))
                states[str(t['host'])] = (str(t.get('state') or ''), caps)
    with _STATUS_CACHE_LOCK:
        _STATUS_CACHE[path] = (time.monotonic(), states)
    return states


def invalidate_tunnel_status_cache(sock_path: str | None = None) -> None:
    with _STATUS_CACHE_LOCK:
        if sock_path is None:
            _STATUS_CACHE.clear()
        else:
            _STATUS_CACHE.pop(sock_path, None)


def is_host_tunnel_connected(
    host: str,
    *,
    sock_path: str | None = None,
    cache_ttl: float = 0.75,
) -> bool:
    """Return True if `mux_bridge.py` currently holds a live connected tunnel for `host`."""
    if not host:
        return False
    info = _get_cached_tunnel_states(sock_path=sock_path, cache_ttl=cache_ttl).get(host)
    return bool(info is not None and info[0] == 'connected')


def has_host_rpc_tunnel(
    host: str,
    *,
    sock_path: str | None = None,
    cache_ttl: float = 0.75,
) -> bool:
    """Return True if `host` has a live connected tunnel advertising `rpc` capability."""
    if not host:
        return False
    info = _get_cached_tunnel_states(sock_path=sock_path, cache_ttl=cache_ttl).get(host)
    return bool(info is not None and info[0] == 'connected' and 'rpc' in info[1])


def rpc_call(
    host: str,
    method: str,
    params: dict[str, Any] | None = None,
    *,
    timeout: float = 5.0,
    sock_path: str | None = None,
    require_cached_tunnel: bool = False,
) -> tuple[bool, Any, str]:
    """Execute a synchronous control-plane RPC over an active `mux_bridge` tunnel.

    Strictly passive: never auto-starts `mux_bridge` or opens a new host tunnel.
    Returns ``(ok, result, error)``. When ``error in RPC_FALLBACK_ERRORS`` the caller
    should fall back to the legacy SSH path.
    """
    if not host or not method:
        return (False, None, 'invalid_rpc_args')
    path = sock_path or mux_proto.default_bridge_sock_path()
    if not os.path.exists(path):
        return (False, None, 'bridge_unavailable')
    if require_cached_tunnel and not has_host_rpc_tunnel(host, sock_path=path):
        return (False, None, 'tunnel_not_connected')

    timeout_s = max(0.1, min(60.0, float(timeout)))
    req_payload = {
        'id': 1,
        'host': host,
        'method': method,
        'params': params or {},
        'timeout_ms': int(timeout_s * 1000),
    }
    try:
        raw_req = mux_proto.encode_json_frame(0, mux_proto.MSG_RPC_REQ, req_payload)
    except ValueError as exc:
        return (False, None, f'rpc_encode_error: {exc}')

    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout_s + 1.0)
    try:
        s.connect(path)
        s.sendall(raw_req)
        buf = bytearray()
        while True:
            chunk = s.recv(65536)
            if not chunk:
                break
            buf.extend(chunk)
            frames = mux_proto.drain_frames(buf)
            for _sid, mtype, _fl, payload in frames:
                if mtype == mux_proto.MSG_RPC_RESP:
                    resp = mux_proto.decode_json_payload(payload)
                    ok = bool(resp.get('ok'))
                    err = str(resp.get('error') or '')
                    if not ok and err in ('tunnel_not_connected', 'tunnel_disconnected'):
                        invalidate_tunnel_status_cache(path)
                    return (ok, resp.get('result'), err)
        return (False, None, 'tunnel_disconnected')
    except socket.timeout:
        return (False, None, 'rpc_timeout')
    except (OSError, ValueError):
        invalidate_tunnel_status_cache(path)
        return (False, None, 'bridge_unavailable')
    finally:
        s.close()


def notify_bridge_control(
    msg_type: int,
    payload_obj: dict[str, Any],
    *,
    sock_path: str | None = None,
    timeout: float = 0.25,
) -> bool:
    """Fire-and-forget control frame (`MSG_RETRY_NOW`, `MSG_FOCUS_HINT`, `MSG_SHUTDOWN`) to bridge."""
    path = sock_path or mux_proto.default_bridge_sock_path()
    if not os.path.exists(path):
        return False
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(path)
        s.sendall(mux_proto.encode_json_frame(0, msg_type, payload_obj))
        return True
    except OSError:
        return False
    finally:
        s.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog='mux_bridge.py', description='kitty-mux single-tunnel SSH bridge daemon')
    sub = parser.add_subparsers(dest='cmd')

    p_run = sub.add_parser('run', help='Run the bridge daemon')
    p_run.add_argument('--sock', default=mux_proto.default_bridge_sock_path())
    p_run.add_argument('--ping-interval', type=float, default=DEFAULT_PING_INTERVAL)
    p_run.add_argument('--ping-timeout', type=float, default=DEFAULT_PING_TIMEOUT)
    p_run.add_argument('--host-idle', type=float, default=DEFAULT_HOST_IDLE_SECS)
    p_run.add_argument('--idle-timeout', type=float, default=DEFAULT_BRIDGE_IDLE_SECS)

    p_st = sub.add_parser('status', help='Print bridge status')
    p_st.add_argument('--sock', default=mux_proto.default_bridge_sock_path())
    p_st.add_argument('--json', action='store_true', dest='as_json')

    p_stop = sub.add_parser('stop', help='Stop running bridge daemon')
    p_stop.add_argument('--sock', default=mux_proto.default_bridge_sock_path())

    ns = parser.parse_args(argv)
    cmd = ns.cmd or 'run'

    if cmd == 'status':
        data = query_bridge_status(ns.sock)
        if data is None:
            print('mux-bridge: not running')
            return 1
        if ns.as_json:
            print(json.dumps(data, indent=2))
            return 0
        print(f"mux-bridge PID {data.get('bridge_pid')} (uptime {data.get('uptime_secs')}s, clients {data.get('total_clients')})")
        for t in data.get('tunnels') or []:
            rtt = f"{t['last_rtt_ms']}ms" if t.get('last_rtt_ms') is not None else '-'
            lat = t.get('latency') if isinstance(t.get('latency'), dict) else None
            lat_str = ''
            if lat and lat.get('health') not in (None, '', 'unknown'):
                p50 = lat.get('p50_ms')
                p90 = lat.get('p90_ms')
                hlth = lat.get('health')
                if p50 is not None and p90 is not None:
                    lat_str = f' (p50={p50}ms p90={p90}ms health={hlth})'
                elif lat.get('missed_pings'):
                    lat_str = f" (missed={lat['missed_pings']} health={hlth})"
                else:
                    lat_str = f' (health={hlth})'
            err = f" err={t['last_error']}" if t.get('last_error') else ''
            print(
                f"  {t['host']}: {t['state']} streams={t['attached_streams']} "
                f"ssh_pid={t.get('ssh_pid')} remote_pid={t.get('remote_pid')} "
                f"rtt={rtt}{lat_str} rpcs={t.get('rpc_count', 0)} reconnects={t['reconnect_count']} "
                f"tx={t['bytes_tx']}B rx={t['bytes_rx']}B{err}"
            )
        return 0

    if cmd == 'stop':
        ok = notify_bridge_control(mux_proto.MSG_SHUTDOWN, {}, sock_path=ns.sock)
        print('mux-bridge: shutdown sent' if ok else 'mux-bridge: not running')
        return 0 if ok else 1

    override_raw = (os.environ.get('KMUX_RELAY_CMD_OVERRIDE') or '').strip()
    override = json.loads(override_raw) if override_raw.startswith('[') else None
    bridge = MuxBridge(
        ns.sock,
        ping_interval=ns.ping_interval,
        ping_timeout=ns.ping_timeout,
        host_idle_secs=ns.host_idle,
        bridge_idle_secs=ns.idle_timeout,
        relay_cmd_override=override,
    )
    return asyncio.run(bridge.serve())


if __name__ == '__main__':
    raise SystemExit(main())
