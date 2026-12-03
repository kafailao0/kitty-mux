#!/usr/bin/env python3
"""Single-tunnel multiplexed SSH bridge daemon for kitty-mux (Path A).

Runs 1 lightweight asyncio daemon per Mac user (`~/.local/state/kitty/kmux-bridge.sock`),
maintaining a single multiplexed SSH pipe (`ssh -T -e none ... kmux-relay stdio`) per
remote host for all `mux_attach.py` Kitty panes:

- Rides `~/.ssh/config` `ControlMaster` with `BatchMode=yes` (zero surprise key taps,
  seamless with external gcert/auth plugins); `[r]` reset breaks past wedged masters.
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
import re
import secrets
import signal
import socket
import struct
import sys
import time
from typing import Any

_PKG_DIR = os.path.dirname(os.path.realpath(__file__))
_PKG_PARENT = os.path.dirname(_PKG_DIR)
if _PKG_PARENT not in sys.path:
    sys.path.insert(0, _PKG_PARENT)

from kitty_mux import mux_proto
from kitty_mux import paths
from kitty_mux import ssh_util

BACKOFF_SECS: tuple[float, ...] = (0.5, 1.0, 2.0, 4.0, 5.0)
STABLE_UPTIME_SECS = 10.0
DEFAULT_PING_INTERVAL = 5.0
DEFAULT_PING_TIMEOUT = 2.5
DEFAULT_HOST_IDLE_SECS = 30.0
DEFAULT_BRIDGE_IDLE_SECS = 120.0
HELLO_TIMEOUT_SECS = 10.0

REMOTE_RELAY_SH = (
    'export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"; '
    'for b in "$HOME/.local/bin/kmux-relay" "$(command -v kmux-relay 2>/dev/null)" '
    '/usr/local/bin/kmux-relay /usr/bin/kmux-relay; do '
    '[ -n "$b" ] && [ -x "$b" ] && exec "$b" stdio; '
    'done; echo "kmux-relay not found" >&2; exit 127'
)


def _cached_remote_ctl_dir(host: str) -> str:
    """Read cached remote ctl dir stamp written by `ssh.py` if present and valid."""
    try:
        clean = paths.safe_host_slug(host)
        stamp = os.path.join(paths.state_dir(), f'remote-ctl-dir-{clean}.txt')
        if os.path.isfile(stamp):
            with open(stamp, encoding='utf-8') as f:
                val = f.read().strip()
            if val.startswith('/') and len(val) <= 92 and not any(c in val for c in '\r\n\t '):
                return val
    except OSError:
        pass
    return ''


def _resolve_local_ctl_sock(host: str, hint: str = '') -> tuple[str, str]:
    if hint and os.path.exists(hint):
        m = re.search(r'kmux-ctl-(\d+)-', os.path.basename(hint))
        ktag = m.group(1) if m else str(os.getpid())
        return (hint, ktag)
    try:
        clean_h = paths.safe_host_slug(host)
        state_dir = paths.state_dir()
        cands = sorted(
            glob.glob(os.path.join(state_dir, f'kmux-ctl-*-{clean_h}.sock')),
            key=lambda p: os.path.getmtime(p) if os.path.exists(p) else 0.0,
        )
        if cands and os.path.exists(cands[-1]):
            m = re.search(r'kmux-ctl-(\d+)-', os.path.basename(cands[-1]))
            ktag = m.group(1) if m else str(os.getpid())
            return (cands[-1], ktag)
    except OSError:
        pass
    return ('', '')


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


class TunnelPriorityQueue:
    """3-tier priority frame queue for the bridge -> relay SSH pipe.

    - P0: control frames (`HELLO`, `PING`, `FOCUS_HINT`, `ATTACH`, `DETACH`, `RESIZE`, `WINDOW_UPDATE`)
    - P1: `PTY_IN` for the currently focused stream
    - P2: fair round-robin across remaining streams
    """

    def __init__(self) -> None:
        self._p0: deque[bytes] = deque()
        self._streams: dict[int, deque[bytes]] = {}
        self._rr: deque[int] = deque()
        self._focused: int = 0
        self._wake: asyncio.Event | None = None
        self._closed = False

    def _event(self) -> asyncio.Event:
        if self._wake is None:
            self._wake = asyncio.Event()
        return self._wake

    def set_focus(self, stream_id: int) -> None:
        self._focused = stream_id

    def put_control(self, raw_frame: bytes) -> None:
        if self._closed:
            return
        self._p0.append(raw_frame)
        if self._wake is not None:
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
        if self._wake is not None:
            self._wake.set()

    def drop_stream(self, stream_id: int) -> None:
        self._streams.pop(stream_id, None)

    def clear_and_reopen(self) -> None:
        self._p0.clear()
        self._streams.clear()
        self._rr.clear()
        self._closed = False
        if self._wake is not None:
            self._wake.clear()

    def close(self) -> None:
        self._closed = True
        if self._wake is not None:
            self._wake.set()

    def has_pending(self) -> bool:
        return bool(self._p0 or self._streams)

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
        ev = self._event()
        while True:
            item = self._pop_nowait()
            if item is not None:
                return item
            if self._closed:
                return None
            ev.clear()
            await ev.wait()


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
        self.attached_once: bool = False
        self.writer = writer
        self.closed = False
        self._send_q: deque[bytes] = deque()
        self._send_wake = asyncio.Event()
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
        self.bytes_tx: int = 0
        self.bytes_rx: int = 0
        self.ssh_pid: int | None = None
        self.remote_pid: int | None = None
        self.focused_stream_id: int = 0
        self.local_ctl_hint: str = ''

        self._tx_q = TunnelPriorityQueue()
        self._retry_ev = asyncio.Event()
        self._force_reset = False
        self._stop = False
        self._proc: asyncio.subprocess.Process | None = None
        self._hello_ack_ev = asyncio.Event()
        self._pong_ev = asyncio.Event()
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
        self.ensure_running()
        if self.state == 'connected':
            self._send_attach_for_client(client, is_reconnect=client.attached_once)
        elif self.state in ('connecting', 'disconnected', 'error'):
            client.enqueue(mux_proto.encode_json_frame(0, mux_proto.MSG_TUNNEL_STATE, {
                'host': self.host,
                'state': self.state,
                'detail': self.last_error,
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

    def request_retry(self, *, reset: bool = False) -> None:
        if reset:
            self._force_reset = True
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

    def status_dict(self) -> dict[str, Any]:
        return {
            'host': self.host,
            'state': self.state,
            'ssh_pid': self.ssh_pid,
            'remote_pid': self.remote_pid,
            'attached_streams': len(self.clients),
            'reconnect_count': self.reconnect_count,
            'last_rtt_ms': self.last_rtt_ms,
            'bytes_tx': self.bytes_tx,
            'bytes_rx': self.bytes_rx,
            'last_error': self.last_error,
        }

    async def shutdown(self) -> None:
        self._stop = True
        self._retry_ev.set()
        self._tx_q.close()
        proc = self._proc
        if proc is not None and proc.returncode is None:
            with suppress(ProcessLookupError, OSError):
                proc.terminate()
        if self._runner_task is not None:
            self._runner_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await self._runner_task

    def _broadcast_state(self, state: str, detail: str = '') -> None:
        self.state = state
        self.last_error = detail
        frame = mux_proto.encode_json_frame(0, mux_proto.MSG_TUNNEL_STATE, {
            'host': self.host,
            'state': state,
            'detail': detail,
        })
        for cl in list(self.clients.values()):
            cl.enqueue(frame)

    def _send_attach_for_client(self, client: ClientConn, *, is_reconnect: bool) -> None:
        req = dict(client.req)
        if client.session:
            req['session'] = client.session
        req['cols'] = client.cols
        req['rows'] = client.rows
        req['is_reconnect'] = bool(is_reconnect)
        # Never re-run one-shot exec/resurrect/prefill on reconnect
        if is_reconnect:
            req['exec_cmd'] = ''
            req['resurrect_cmd'] = ''
            req['prefill_cmd'] = ''
        self._tx_q.put_control(mux_proto.encode_json_frame(client.stream_id, mux_proto.MSG_ATTACH, req))

    def _build_tunnel_argv(self, *, force_no_cm: bool) -> tuple[list[str], str, str]:
        override = self.bridge.relay_cmd_override
        if override:
            return (list(override), '', '')

        ssh_bin = ssh_util.get_ssh_bin()
        extra_opts: list[str] = [
            '-e', 'none',
            '-o', 'BatchMode=yes',
            '-o', 'ServerAliveInterval=15',
            '-o', 'ServerAliveCountMax=3',
            '-o', 'ConnectTimeout=8',
        ]
        if force_no_cm:
            extra_opts.extend(['-o', 'ControlMaster=no', '-o', 'ControlPath=none'])

        ctl_remote_dir = _cached_remote_ctl_dir(self.host)
        local_ctl_sock, ktag = _resolve_local_ctl_sock(self.host, self.local_ctl_hint)
        ctl_remote_abs = ''
        if local_ctl_sock and ctl_remote_dir:
            rand_tok = secrets.token_hex(6)
            ctl_remote_abs = f'{ctl_remote_dir.rstrip("/")}/kmux-ctl-mux-{ktag}-{rand_tok}.sock'
            extra_opts.extend([
                '-o', 'ExitOnForwardFailure=no',
                '-o', 'StreamLocalBindUnlink=yes',
                '-R', f'{ctl_remote_abs}:{local_ctl_sock}',
            ])

        argv = [ssh_bin, '-T', *extra_opts, '--', self.host, REMOTE_RELAY_SH]
        return (argv, ctl_remote_abs, ctl_remote_dir)

    async def _run_loop(self) -> None:
        backoff_idx = 0
        attempt = 0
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

            attempt += 1
            if attempt > 1:
                self.reconnect_count += 1
            force_no_cm = self._force_reset
            self._force_reset = False
            self._retry_ev.clear()
            self._broadcast_state('connecting', '' if attempt == 1 else f'attempt {attempt}')

            started_at = time.monotonic()
            reason, fatal_code = await self._run_single_connection(force_no_cm=force_no_cm)
            uptime = time.monotonic() - started_at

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
            delay = BACKOFF_SECS[min(backoff_idx, len(BACKOFF_SECS) - 1)]
            backoff_idx = min(backoff_idx + 1, len(BACKOFF_SECS) - 1)
            self._broadcast_state('disconnected', reason or 'connection closed')

            try:
                await asyncio.wait_for(self._retry_ev.wait(), timeout=delay)
                self._retry_ev.clear()
                backoff_idx = 0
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
                limit=512 * 1024,
            )
        except OSError as exc:
            return (f'failed to spawn ssh: {exc}', '')

        self._proc = proc
        self.ssh_pid = proc.pid
        self.remote_pid = None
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

            ping_iv = self.bridge.ping_interval
            ping_to = self.bridge.ping_timeout
            while not self._stop and proc.returncode is None:
                await asyncio.sleep(ping_iv)
                if not self.clients and self._empty_since is not None:
                    if (time.monotonic() - self._empty_since) >= self.bridge.host_idle_secs:
                        self._tx_q.put_control(mux_proto.encode_frame(0, mux_proto.MSG_SHUTDOWN))
                        await asyncio.sleep(0.1)
                        with suppress(ProcessLookupError, OSError):
                            proc.terminate()
                        return
                token = struct.pack('>Q', int(time.monotonic() * 1_000_000) & 0xFFFFFFFFFFFFFFFF)
                self._pending_ping_id = token
                self._pending_ping_sent = time.monotonic()
                self._pong_ev.clear()
                self._tx_q.put_control(mux_proto.encode_frame(0, mux_proto.MSG_PING, token))
                try:
                    await asyncio.wait_for(self._pong_ev.wait(), timeout=ping_to)
                except asyncio.TimeoutError:
                    self.last_error = 'ping timeout'
                    with suppress(ProcessLookupError, OSError):
                        proc.terminate()
                    return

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
        rc = proc.returncode
        err_msg = ' | '.join(stderr_lines[-2:]) if stderr_lines else ''
        if rc == 127 or 'kmux-relay not found' in err_msg:
            return (err_msg or 'kmux-relay not found on remote host', 'relay_not_found')
        if not err_msg and self.last_error == 'ping timeout':
            err_msg = 'tunnel ping timeout'
        elif not err_msg:
            err_msg = f'ssh exited ({rc})'
        return (err_msg, '')

    def _handle_relay_frame(self, sid: int, mtype: int, payload: bytes) -> None:
        if mtype == mux_proto.MSG_HELLO_ACK:
            ack = mux_proto.decode_json_payload(payload)
            self.remote_pid = int(ack.get('server_pid') or 0) or None
            self.state = 'connected'
            self.last_error = ''
            self._hello_ack_ev.set()
            # Re-attach all active panes over the newly established tunnel
            for cl in list(self.clients.values()):
                self._send_attach_for_client(cl, is_reconnect=cl.attached_once)
            if self.focused_stream_id:
                self.set_focus(stream_id=self.focused_stream_id)
            return

        if mtype == mux_proto.MSG_PONG:
            if payload == self._pending_ping_id:
                self.last_rtt_ms = max(0, int((time.monotonic() - self._pending_ping_sent) * 1000))
                self._pong_ev.set()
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
        host_idle_secs: float = DEFAULT_HOST_IDLE_SECS,
        bridge_idle_secs: float = DEFAULT_BRIDGE_IDLE_SECS,
        relay_cmd_override: list[str] | None = None,
    ) -> None:
        self.sock_path = sock_path
        self.ping_interval = ping_interval
        self.ping_timeout = ping_timeout
        self.host_idle_secs = host_idle_secs
        self.bridge_idle_secs = bridge_idle_secs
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

                if mtype == mux_proto.MSG_RETRY_NOW:
                    cmd = mux_proto.decode_json_payload(payload)
                    host = str(cmd.get('host') or '').strip()
                    reset = bool(cmd.get('reset'))
                    if host:
                        t = self.tunnels.get(host)
                        if t is not None:
                            t.request_retry(reset=reset)
                    else:
                        for t in self.tunnels.values():
                            t.request_retry(reset=reset)
                    if client is None:
                        # Control-only client (e.g. wake_host_panes)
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
            limit=512 * 1024,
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
            err = f" err={t['last_error']}" if t.get('last_error') else ''
            print(
                f"  {t['host']}: {t['state']} streams={t['attached_streams']} "
                f"ssh_pid={t.get('ssh_pid')} remote_pid={t.get('remote_pid')} "
                f"rtt={rtt} reconnects={t['reconnect_count']} "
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
