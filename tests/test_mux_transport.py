"""Unit and integration tests for Path A single-tunnel mux transport (mux_proto, mux_bridge, mux_attach, config/manifest wiring)."""

from __future__ import annotations

import asyncio
from contextlib import suppress
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from typing import Any
from unittest import mock

_TESTS_DIR = os.path.dirname(os.path.realpath(__file__))
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)
import _bootstrap  # noqa: F401,E402

from kitty_mux import config as mux_config
from kitty_mux import kmux_tree
from kitty_mux import manifest
from kitty_mux import mux as shpool_mux
from kitty_mux import mux_bridge
from kitty_mux import mux_proto
from kitty_mux import remote_context
from kitty_mux import ssh_util
from kitty_mux import state as shpool_state
from kitty_mux import telemetry

try:
    from kitty_mux import actions_admin as _actions_admin
except ImportError:
    _actions_admin = None

try:
    from kitty_mux import actions_nav as _actions_nav
except ImportError:
    _actions_nav = None

# Tiny mock stdio relay script speaking the exact 10-byte kmux-proto binary framing.
_MOCK_RELAY_SCRIPT = r"""
import json, os, struct, sys

HDR = struct.Struct('>IBBI')
MODE = sys.argv[1] if len(sys.argv) > 1 else 'echo'

if MODE == 'missing':
    sys.stderr.write('kmux-relay not found\n')
    sys.stderr.flush()
    sys.exit(127)
if MODE == 'auth_fail':
    sys.stderr.write('Permission denied (publickey): unknown error 65535\n')
    sys.stderr.flush()
    sys.exit(255)
if MODE == 'net_fail':
    sys.stderr.write('ssh: connect to host devbox port 22: Connection timed out\n')
    sys.stderr.flush()
    sys.exit(255)

stdin = sys.stdin.buffer
stdout = sys.stdout.buffer

def write_f(sid, mt, payload=b''):
    stdout.write(HDR.pack(sid, mt, 0, len(payload)) + payload)
    stdout.flush()

def read_exact(n):
    buf = bytearray()
    while len(buf) < n:
        ch = stdin.read(n - len(buf))
        if not ch:
            return None
        buf.extend(ch)
    return bytes(buf)

sessions = {}
attach_counts = {}
ping_count = 0
while True:
    raw = read_exact(10)
    if raw is None:
        break
    sid, mt, fl, plen = HDR.unpack(raw)
    payload = read_exact(plen) if plen else b''
    if payload is None:
        break
    if mt == 0x01:  # HELLO
        ack = {
            'version': 1,
            'server_pid': os.getpid(),
            'zmx_bin': '/usr/bin/zmx',
            'ctl_sock_linked': '',
        }
        if MODE != 'no_rpc':
            ack['caps'] = ['rpc', 'exec', 'metrics', 'session_cwds', 'zmx', 'pane_vars']
        write_f(0, 0x02, json.dumps(ack).encode())
    elif mt == 0x03:  # PING
        ping_count += 1
        if MODE == 'hang_ping':
            pass
        elif MODE == 'drop_first_ping' and ping_count == 1:
            pass
        else:
            write_f(0, 0x04, payload)
    elif mt == 0x07:  # FOCUS_HINT
        pass
    elif mt == 0x0A:  # SHUTDOWN
        break
    elif mt == 0x0B:  # RPC_REQ
        req = json.loads(payload.decode())
        rid = req.get('id', 0)
        method = req.get('method', '')
        params = req.get('params') or {}
        if method == 'exec':
            argv = params.get('argv')
            cmd = params.get('cmd', '')
            sin = params.get('stdin', '')
            if argv and len(argv) >= 4 and argv[0] == 'python3' and argv[3] == 'list':
                res = {
                    'exit_code': 0,
                    'stdout': json.dumps({'ok': True, 'workspaces': [{'id': 'w1', 'name': 'demo'}], 'os_id': 'linux'}) + '\n',
                    'stderr': '',
                    'timed_out': False,
                }
            else:
                res = {
                    'exit_code': 0,
                    'stdout': f'RPC_EXEC:{cmd or argv}|STDIN:{sin}',
                    'stderr': '',
                    'timed_out': False,
                }
            write_f(0, 0x0C, json.dumps({'id': rid, 'ok': True, 'result': res}).encode())
        elif method == 'metrics':
            raw_lines = '\n'.join([
                'STAT 1000 400',
                'LOAD 0.50',
                'NCPU 4',
                'MEM 42',
                'DISK 33',
                'OS debian',
                'SESS_CWD 1234 kmux_w1_p1 /home/user/proj',
                'SESS_IDLE kmux_w1_p1',
                'WS_OWNERS {"w1":{"owner_client_id":"c1","owner_host":"mac","name":"demo","generation":2}}',
                'CTL_SOCK 1',
            ])
            write_f(0, 0x0C, json.dumps({'id': rid, 'ok': True, 'result': {'raw_lines': raw_lines, 'ctl_sock_ok': True}}).encode())
        elif method == 'session_cwds':
            write_f(0, 0x0C, json.dumps({'id': rid, 'ok': True, 'result': {'cwds': {'kmux_w1_p1': '/home/user/proj'}}}).encode())
        elif method == 'zmx_list':
            write_f(0, 0x0C, json.dumps({'id': rid, 'ok': True, 'result': {'exit_code': 0, 'stdout': 'name=kmux_w1_p1\tpid=1234\tclients=1\n'}}).encode())
        elif method == 'zmx_kill':
            write_f(0, 0x0C, json.dumps({'id': rid, 'ok': True, 'result': {'exit_code': 0, 'stdout': '', 'stderr': ''}}).encode())
        elif method == 'persist_pane_vars':
            batch = params.get('batch') or {}
            write_f(0, 0x0C, json.dumps({'id': rid, 'ok': True, 'result': {'updated': len(batch)}}).encode())
        else:
            write_f(0, 0x0C, json.dumps({'id': rid, 'ok': False, 'error': f'unknown:{method}'}).encode())
    elif mt == 0x10:  # ATTACH
        req = json.loads(payload.decode())
        sess = req.get('session') or 'auto1'
        attach_counts[sid] = attach_counts.get(sid, 0) + 1
        if MODE == 'retry_attach' and attach_counts[sid] == 1:
            write_f(sid, 0x12, json.dumps({
                'code': 'zmx_detached',
                'message': 'transient zmx attach failure',
                'retryable': True,
            }).encode())
            continue
        sessions[sid] = sess
        write_f(sid, 0x11, json.dumps({
            'session': sess, 'stream_id': sid, 'reconnected': bool(req.get('is_reconnect')),
        }).encode())
        tag = f"ATTACHED:{sess}:reconn={int(bool(req.get('is_reconnect')))}\n".encode()
        write_f(sid, 0x14, tag)
    elif mt == 0x13:  # PTY_IN
        if payload == b'__EXIT_42__':
            write_f(sid, 0x18, struct.pack('>i', 42) + b'bye')
            sessions.pop(sid, None)
        elif payload == b'__CRASH_TUNNEL__':
            sys.exit(2)
        else:
            write_f(sid, 0x14, b'ECHO:' + payload)
    elif mt == 0x15:  # RESIZE
        cols, rows = struct.unpack('>HH', payload[:4])
        write_f(sid, 0x14, f'RESIZED:{cols}x{rows}\n'.encode())
    elif mt == 0x16:  # WINDOW_UPDATE
        delta = struct.unpack('>I', payload[:4])[0]
        write_f(sid, 0x14, f'WINUPD:{delta}\n'.encode())
    elif mt == 0x17:  # DETACH
        sessions.pop(sid, None)
"""


def _recv_until(sock: socket.socket, buf: bytearray, predicate, timeout: float = 4.0) -> list[tuple[int, int, int, bytes]]:
    collected: list[tuple[int, int, int, bytes]] = []
    deadline = time.monotonic() + timeout
    sock.settimeout(0.2)
    while time.monotonic() < deadline:
        for f in mux_proto.drain_frames(buf):
            collected.append(f)
            if predicate(collected):
                return collected
        try:
            chunk = sock.recv(32768)
            if not chunk:
                break
            buf.extend(chunk)
        except socket.timeout:
            continue
    for f in mux_proto.drain_frames(buf):
        collected.append(f)
    return collected


class TestMuxProtoAndPriority(unittest.TestCase):
    def test_frame_roundtrip_and_partial_drain(self) -> None:
        raw = (
            mux_proto.encode_frame(3, mux_proto.MSG_PTY_OUT, b'hello')
            + mux_proto.encode_resize(3, 120, 40)
            + mux_proto.encode_window_update(3, 65536)
            + mux_proto.encode_exited(3, 7, 'done')
        )
        buf = bytearray()
        got: list[tuple[int, int, int, bytes]] = []
        # Feed 3 bytes at a time to exercise split header & split payload reassembly
        for i in range(0, len(raw), 3):
            buf.extend(raw[i : i + 3])
            got.extend(mux_proto.drain_frames(buf))
        self.assertEqual(len(buf), 0)
        self.assertEqual(len(got), 4)
        self.assertEqual(got[0], (3, mux_proto.MSG_PTY_OUT, 0, b'hello'))
        self.assertEqual(mux_proto.decode_resize(got[1][3]), (120, 40))
        self.assertEqual(mux_proto.decode_window_update(got[2][3]), 65536)
        self.assertEqual(mux_proto.decode_exited(got[3][3]), (7, 'done'))

    def test_oversized_frame_rejected(self) -> None:
        bad_hdr = mux_proto.HEADER_STRUCT.pack(1, mux_proto.MSG_PTY_OUT, 0, mux_proto.MAX_PAYLOAD_LEN + 1)
        with self.assertRaises(ValueError):
            mux_proto.drain_frames(bytearray(bad_hdr))
        with self.assertRaises(ValueError):
            mux_proto.encode_frame(1, mux_proto.MSG_PTY_OUT, b'x' * (mux_proto.MAX_PAYLOAD_LEN + 1))

    def test_validators(self) -> None:
        self.assertTrue(mux_proto.is_valid_host('devbox.example.com'))
        self.assertFalse(mux_proto.is_valid_host('-oProxyCommand=evil'))
        self.assertFalse(mux_proto.is_valid_host('bad host'))
        self.assertTrue(mux_proto.is_valid_session_name('kmux_7a083b_p1'))
        self.assertFalse(mux_proto.is_valid_session_name('-bad'))
        self.assertTrue(mux_proto.is_valid_ws_id('7a083b'))
        self.assertFalse(mux_proto.is_valid_ws_id('../etc'))

    def test_priority_queue_ordering_and_fair_round_robin(self) -> None:
        q = mux_bridge.TunnelPriorityQueue()
        q.set_focus(2)
        q.put_stream(1, b'1a')
        q.put_stream(1, b'1b')
        q.put_stream(3, b'3a')
        q.put_stream(2, b'2a')
        q.put_control(b'ctrl')

        async def _drain() -> list[bytes]:
            out: list[bytes] = []
            for _ in range(5):
                item = await q.get()
                assert item is not None
                out.append(item)
            return out

        got = asyncio.run(_drain())
        self.assertEqual(got, [b'ctrl', b'2a', b'1a', b'3a', b'1b'])


class TestMuxBridgeEndToEnd(unittest.TestCase):
    def _start_bridge_thread(
        self,
        sock_path: str,
        relay_script: str,
        mode: str = 'echo',
        *,
        ping_interval: float = 5.0,
        ping_timeout: float = 2.0,
    ) -> tuple[threading.Thread, list[int]]:
        rc_box: list[int] = []

        def _runner() -> None:
            bridge = mux_bridge.MuxBridge(
                sock_path,
                ping_interval=ping_interval,
                ping_timeout=ping_timeout,
                host_idle_secs=10.0,
                bridge_idle_secs=30.0,
                relay_cmd_override=[manifest.PYTHON_BIN, relay_script, mode],
            )
            rc_box.append(asyncio.run(bridge.serve()))

        t = threading.Thread(target=_runner, daemon=True)
        t.start()
        deadline = time.monotonic() + 3.0
        while not os.path.exists(sock_path) and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(os.path.exists(sock_path), 'bridge socket did not appear')
        return (t, rc_box)

    def test_multistream_io_resize_credits_reconnect_and_exit(self) -> None:
        with tempfile.TemporaryDirectory(prefix='km-', dir='/tmp') as td:
            sock_path = os.path.join(td, 'b.sock')
            relay_py = os.path.join(td, 'mock_relay.py')
            with open(relay_py, 'w', encoding='utf-8') as f:
                f.write(_MOCK_RELAY_SCRIPT)

            t, _ = self._start_bridge_thread(sock_path, relay_py, 'echo')
            c1 = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            c2 = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                c1.connect(sock_path)
                c2.connect(sock_path)
                c1.sendall(mux_proto.encode_json_frame(1, mux_proto.MSG_ATTACH, {
                    'host': 'devbox', 'session': 'kmux_w1_p1', 'cols': 80, 'rows': 24,
                }))
                c2.sendall(mux_proto.encode_json_frame(1, mux_proto.MSG_ATTACH, {
                    'host': 'devbox', 'session': 'kmux_w1_p2', 'cols': 100, 'rows': 30,
                }))

                b1, b2 = bytearray(), bytearray()
                f1 = _recv_until(c1, b1, lambda fs: any(m == mux_proto.MSG_PTY_OUT for _, m, _, _ in fs))
                f2 = _recv_until(c2, b2, lambda fs: any(m == mux_proto.MSG_PTY_OUT for _, m, _, _ in fs))
                self.assertIn(b'ATTACHED:kmux_w1_p1:reconn=0\n', b''.join(p for _, m, _, p in f1 if m == mux_proto.MSG_PTY_OUT))
                self.assertIn(b'ATTACHED:kmux_w1_p2:reconn=0\n', b''.join(p for _, m, _, p in f2 if m == mux_proto.MSG_PTY_OUT))

                # Bridge status reports 1 shared tunnel serving 2 attached streams!
                st = mux_bridge.query_bridge_status(sock_path)
                self.assertIsNotNone(st)
                assert st is not None
                self.assertEqual(st['total_clients'], 2)
                self.assertEqual(len(st['tunnels']), 1)
                self.assertEqual(st['tunnels'][0]['attached_streams'], 2)
                self.assertEqual(st['tunnels'][0]['state'], 'connected')
                orig_remote_pid = st['tunnels'][0]['remote_pid']

                # Bidirectional I/O + RESIZE + WINDOW_UPDATE credit forwarding
                c1.sendall(mux_proto.encode_frame(1, mux_proto.MSG_PTY_IN, b'ping1'))
                c2.sendall(mux_proto.encode_resize(1, 132, 42))
                c2.sendall(mux_proto.encode_window_update(1, 65536))
                r1 = _recv_until(c1, b1, lambda fs: any(b'ECHO:ping1' in p for _, m, _, p in fs if m == mux_proto.MSG_PTY_OUT))
                r2 = _recv_until(c2, b2, lambda fs: any(b'WINUPD:65536' in p for _, m, _, p in fs if m == mux_proto.MSG_PTY_OUT))
                self.assertIn(b'ECHO:ping1', b''.join(p for _, m, _, p in r1 if m == mux_proto.MSG_PTY_OUT))
                r2_out = b''.join(p for _, m, _, p in r2 if m == mux_proto.MSG_PTY_OUT)
                self.assertIn(b'RESIZED:132x42', r2_out)
                self.assertIn(b'WINUPD:65536', r2_out)

                # Crash the single shared tunnel -> BOTH clients auto-reattach on the new tunnel!
                c1.sendall(mux_proto.encode_frame(1, mux_proto.MSG_PTY_IN, b'__CRASH_TUNNEL__'))
                rec1 = _recv_until(
                    c1, b1,
                    lambda fs: any(b'ATTACHED:kmux_w1_p1:reconn=1' in p for _, m, _, p in fs if m == mux_proto.MSG_PTY_OUT),
                    timeout=5.0,
                )
                rec2 = _recv_until(
                    c2, b2,
                    lambda fs: any(b'ATTACHED:kmux_w1_p2:reconn=1' in p for _, m, _, p in fs if m == mux_proto.MSG_PTY_OUT),
                    timeout=5.0,
                )
                self.assertTrue(any(b'ATTACHED:kmux_w1_p1:reconn=1' in p for _, m, _, p in rec1 if m == mux_proto.MSG_PTY_OUT))
                self.assertTrue(any(b'ATTACHED:kmux_w1_p2:reconn=1' in p for _, m, _, p in rec2 if m == mux_proto.MSG_PTY_OUT))

                st2 = mux_bridge.query_bridge_status(sock_path)
                assert st2 is not None
                self.assertGreaterEqual(st2['tunnels'][0]['reconnect_count'], 1)
                self.assertNotEqual(st2['tunnels'][0]['remote_pid'], orig_remote_pid)

                # Clean remote exit propagates MSG_EXITED with exact exit code
                c1.sendall(mux_proto.encode_frame(1, mux_proto.MSG_PTY_IN, b'__EXIT_42__'))
                ex1 = _recv_until(c1, b1, lambda fs: any(m == mux_proto.MSG_EXITED for _, m, _, _ in fs))
                ex_frame = next(p for _, m, _, p in ex1 if m == mux_proto.MSG_EXITED)
                self.assertEqual(mux_proto.decode_exited(ex_frame), (42, 'bye'))
            finally:
                c1.close()
                c2.close()
                mux_bridge.notify_bridge_control(mux_proto.MSG_SHUTDOWN, {}, sock_path=sock_path)
                t.join(timeout=3.0)

    def test_ping_watchdog_kills_wedged_tunnel_and_missing_relay_returns_fatal_err(self) -> None:
        with tempfile.TemporaryDirectory(prefix='km-', dir='/tmp') as td:
            sock_hang = os.path.join(td, 'hang.sock')
            sock_miss = os.path.join(td, 'miss.sock')
            relay_py = os.path.join(td, 'mock_relay.py')
            with open(relay_py, 'w', encoding='utf-8') as f:
                f.write(_MOCK_RELAY_SCRIPT)

            # 1. Wedged relay ignoring PING triggers watchdog disconnect + reconnect
            t1, _ = self._start_bridge_thread(
                sock_hang, relay_py, 'hang_ping', ping_interval=0.2, ping_timeout=0.25,
            )
            c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                c.connect(sock_hang)
                c.sendall(mux_proto.encode_json_frame(1, mux_proto.MSG_ATTACH, {
                    'host': 'devbox', 'session': 's1', 'cols': 80, 'rows': 24,
                }))
                buf = bytearray()
                got = _recv_until(
                    c, buf,
                    lambda fs: any(b'ATTACHED:s1:reconn=1' in p for _, m, _, p in fs if m == mux_proto.MSG_PTY_OUT),
                    timeout=5.0,
                )
                self.assertTrue(any(b'ATTACHED:s1:reconn=1' in p for _, m, _, p in got if m == mux_proto.MSG_PTY_OUT))
            finally:
                c.close()
                mux_bridge.notify_bridge_control(mux_proto.MSG_SHUTDOWN, {}, sock_path=sock_hang)
                t1.join(timeout=3.0)

            # 2. Remote host missing kmux-relay returns non-retryable relay_not_found
            t2, _ = self._start_bridge_thread(sock_miss, relay_py, 'missing')
            c2 = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                c2.connect(sock_miss)
                c2.sendall(mux_proto.encode_json_frame(1, mux_proto.MSG_ATTACH, {
                    'host': 'devbox', 'session': 's1', 'cols': 80, 'rows': 24,
                }))
                buf2 = bytearray()
                got2 = _recv_until(c2, buf2, lambda fs: any(m == mux_proto.MSG_ATTACH_ERR for _, m, _, _ in fs))
                err_p = next(p for _, m, _, p in got2 if m == mux_proto.MSG_ATTACH_ERR)
                err_d = mux_proto.decode_json_payload(err_p)
                self.assertEqual(err_d['code'], 'relay_not_found')
                self.assertFalse(err_d['retryable'])
            finally:
                c2.close()
                mux_bridge.notify_bridge_control(mux_proto.MSG_SHUTDOWN, {}, sock_path=sock_miss)
                t2.join(timeout=3.0)

    def test_retryable_attach_err_reattach_and_single_missed_ping_tolerance(self) -> None:
        """Retryable MSG_ATTACH_ERR keeps client alive for re-attach, and a single missed ping does not kill the tunnel."""
        with tempfile.TemporaryDirectory(prefix='km-', dir='/tmp') as td:
            sock_retry = os.path.join(td, 'retry.sock')
            sock_ping = os.path.join(td, 'ping.sock')
            relay_py = os.path.join(td, 'mock_relay.py')
            with open(relay_py, 'w', encoding='utf-8') as f:
                f.write(_MOCK_RELAY_SCRIPT)

            # 1. Client receives retryable MSG_ATTACH_ERR, re-sends MSG_ATTACH on same socket -> attaches cleanly
            t1, _ = self._start_bridge_thread(sock_retry, relay_py, 'retry_attach')
            c1 = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                c1.connect(sock_retry)
                c1.sendall(mux_proto.encode_json_frame(1, mux_proto.MSG_ATTACH, {
                    'host': 'devbox', 'session': 'kmux_w1_p11', 'cols': 80, 'rows': 24,
                }))
                b1 = bytearray()
                got1 = _recv_until(c1, b1, lambda fs: any(m == mux_proto.MSG_ATTACH_ERR for _, m, _, _ in fs))
                err_p = next(p for _, m, _, p in got1 if m == mux_proto.MSG_ATTACH_ERR)
                err_d = mux_proto.decode_json_payload(err_p)
                self.assertEqual(err_d['code'], 'zmx_detached')
                self.assertTrue(err_d['retryable'])

                # Re-send MSG_ATTACH over the exact same bridge client connection
                c1.sendall(mux_proto.encode_json_frame(1, mux_proto.MSG_ATTACH, {
                    'host': 'devbox', 'session': 'kmux_w1_p11', 'cols': 80, 'rows': 24, 'is_reconnect': True,
                }))
                got2 = _recv_until(
                    c1, b1,
                    lambda fs: any(b'ATTACHED:kmux_w1_p11:reconn=1' in p for _, m, _, p in fs if m == mux_proto.MSG_PTY_OUT),
                )
                self.assertTrue(any(m == mux_proto.MSG_ATTACH_OK for _, m, _, _ in got2))
            finally:
                c1.close()
                mux_bridge.notify_bridge_control(mux_proto.MSG_SHUTDOWN, {}, sock_path=sock_retry)
                t1.join(timeout=3.0)

            # 2. Single missed ping (ping_max_misses=2) must NOT disconnect or increment reconnect_count
            t2, _ = self._start_bridge_thread(
                sock_ping, relay_py, 'drop_first_ping', ping_interval=0.15, ping_timeout=0.15,
            )
            c2 = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                c2.connect(sock_ping)
                c2.sendall(mux_proto.encode_json_frame(1, mux_proto.MSG_ATTACH, {
                    'host': 'devbox', 'session': 's1', 'cols': 80, 'rows': 24,
                }))
                b2 = bytearray()
                _recv_until(c2, b2, lambda fs: any(m == mux_proto.MSG_ATTACH_OK for _, m, _, _ in fs))
                st_before = mux_bridge.query_bridge_status(sock_ping)
                assert st_before is not None
                pid_before = st_before['tunnels'][0]['remote_pid']
                # Wait across first dropped ping + second succeeded ping
                time.sleep(0.75)
                st_after = mux_bridge.query_bridge_status(sock_ping)
                assert st_after is not None
                self.assertEqual(st_after['tunnels'][0]['reconnect_count'], 0)
                self.assertEqual(st_after['tunnels'][0]['remote_pid'], pid_before)
                self.assertIsNotNone(st_after['tunnels'][0]['last_rtt_ms'])
            finally:
                c2.close()
                mux_bridge.notify_bridge_control(mux_proto.MSG_SHUTDOWN, {}, sock_path=sock_ping)
                t2.join(timeout=3.0)

    def test_mux_attach_auto_retries_retryable_attach_err_without_exiting(self) -> None:
        """End-to-end mux_attach.py stays alive on retryable MSG_ATTACH_ERR and auto-reattaches."""
        with tempfile.TemporaryDirectory(prefix='km-', dir='/tmp') as td:
            sock_path = os.path.join(td, 'auto.sock')
            relay_py = os.path.join(td, 'mock_relay.py')
            with open(relay_py, 'w', encoding='utf-8') as f:
                f.write(_MOCK_RELAY_SCRIPT)
            t, _ = self._start_bridge_thread(sock_path, relay_py, 'retry_attach')
            master_fd, slave_fd = os.openpty()
            proc = None
            try:
                proc = subprocess.Popen(
                    [
                        manifest.PYTHON_BIN,
                        manifest.MUX_ATTACH_SCRIPT,
                        '--bridge-sock', sock_path,
                        '--no-autostart',
                        '--no-fallback',
                        '--session', 'kmux_w1_p11',
                        '--', 'devbox',
                    ],
                    stdin=slave_fd,
                    stdout=slave_fd,
                    stderr=slave_fd,
                    close_fds=True,
                )
                os.close(slave_fd)
                slave_fd = -1
                out = bytearray()
                deadline = time.monotonic() + 5.0
                import select as _sel
                while time.monotonic() < deadline:
                    r, _, _ = _sel.select([master_fd], [], [], 0.2)
                    if r:
                        chunk = os.read(master_fd, 4096)
                        if chunk:
                            out.extend(chunk)
                            if b'ATTACHED:kmux_w1_p11:reconn=1' in out:
                                break
                self.assertIn(b'ATTACHED:kmux_w1_p11:reconn=1', out)
                self.assertIsNone(proc.poll(), 'mux_attach.py exited prematurely on retryable attach error')
                # Cleanly terminate via __EXIT_42__
                os.write(master_fd, b'__EXIT_42__')
                rc = proc.wait(timeout=4.0)
                self.assertEqual(rc, 42)
            finally:
                if proc is not None and proc.poll() is None:
                    proc.terminate()
                    with suppress(Exception):
                        proc.wait(timeout=2.0)
                if slave_fd >= 0:
                    os.close(slave_fd)
                os.close(master_fd)
                mux_bridge.notify_bridge_control(mux_proto.MSG_SHUTDOWN, {}, sock_path=sock_path)
                t.join(timeout=3.0)


class TestMuxTransportWiring(unittest.TestCase):
    def test_config_manifest_remote_context_and_telemetry_integration(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = os.path.join(td, 'kitty_mux.toml')
            with open(cfg_path, 'w', encoding='utf-8') as f:
                f.write(
                    '[statusbar.host_aliases]\n'
                    '"devbox.example.com" = "devbox"\n'
                    '[transport]\n'
                    'default = "ssh"\n'
                    '[transport.hosts]\n'
                    '"devbox*" = "mux"\n'
                )
            with mock.patch.dict(os.environ, {'KITTY_MUX_CONFIG': cfg_path}):
                mux_config.reload_config()
                self.assertEqual(mux_config.resolve_transport('devbox.example.com'), 'mux')
                self.assertEqual(mux_config.resolve_transport('otherbox.example.com'), 'ssh')

                # Remote host opted into mux -> uses mux_attach.py
                mux_argv = manifest.build_managed_pane_launch_args(
                    'devbox.example.com', 'kmux_w1_p1', ws_id='w1', ws_name='main',
                )
                self.assertIn(manifest.MUX_ATTACH_SCRIPT, mux_argv)
                self.assertNotIn(manifest.SHPOOL_SSH_SCRIPT, mux_argv)

                # Unmatched remote host -> still uses ssh.py
                ssh_argv = manifest.build_managed_pane_launch_args(
                    'otherbox.example.com', 'kmux_w1_p1', ws_id='w1', ws_name='main',
                )
                self.assertIn(manifest.SHPOOL_SSH_SCRIPT, ssh_argv)

                # Local host -> always uses ssh.py (direct local zmx), even if default="mux"
                local_argv = manifest.build_managed_pane_launch_args(
                    'local', 'kmux_w1_p1', ws_id='w1', ws_name='main',
                )
                self.assertIn(manifest.SHPOOL_SSH_SCRIPT, local_argv)

            # remote_context parses mux_attach.py launch argv identically to ssh.py
            child_argv = [manifest.PYTHON_BIN, manifest.MUX_ATTACH_SCRIPT, '--session=kmux_w1_p1', '--ws-id=w1', '--', 'devbox.example.com']
            ident = remote_context.extract_identity_from_cmdline(child_argv)
            self.assertIsNotNone(ident)
            assert ident is not None
            self.assertEqual(ident['host'], 'devbox.example.com')
            self.assertEqual(ident['session'], 'kmux_w1_p1')
            self.assertEqual(ident['ws_id'], 'w1')

            # telemetry recognizes mux_attach.py as a managed zmx wrapper
            fake_win = mock.Mock(destroyed=False, child=mock.Mock(argv=child_argv, foreground_processes=[]))
            self.assertTrue(telemetry._is_local_zmx_wrapper(fake_win))

            # actions_admin reload order includes mux_proto before mux_bridge (checked when Kitty runtime present)
            if _actions_admin is not None:
                self.assertIn('kitty_mux.mux_proto', _actions_admin.RELOAD_MODULES)
                self.assertIn('kitty_mux.mux_bridge', _actions_admin.RELOAD_MODULES)
                self.assertLess(
                    _actions_admin.RELOAD_MODULES.index('kitty_mux.mux_proto'),
                    _actions_admin.RELOAD_MODULES.index('kitty_mux.mux_bridge'),
                )
            else:
                admin_src = os.path.join(os.path.dirname(manifest.__file__), 'actions_admin.py')
                with open(admin_src, encoding='utf-8') as f:
                    src = f.read()
                self.assertIn("'kitty_mux.mux_proto'", src)
                self.assertIn("'kitty_mux.mux_bridge'", src)
                self.assertLess(src.index("'kitty_mux.mux_proto'"), src.index("'kitty_mux.mux_bridge'"))

    def test_mux_attach_cli_pty_roundtrip(self) -> None:
        """Spawn real mux_attach.py attached to a local PTY against MuxBridge + mock relay."""
        import pty
        with tempfile.TemporaryDirectory(prefix='km-', dir='/tmp') as td:
            sock_path = os.path.join(td, 'attach.sock')
            relay_py = os.path.join(td, 'mock_relay.py')
            with open(relay_py, 'w', encoding='utf-8') as f:
                f.write(_MOCK_RELAY_SCRIPT)

            bridge = mux_bridge.MuxBridge(
                sock_path,
                ping_interval=5.0,
                ping_timeout=2.0,
                host_idle_secs=10.0,
                bridge_idle_secs=30.0,
                relay_cmd_override=[manifest.PYTHON_BIN, relay_py, 'echo'],
            )
            t = threading.Thread(target=lambda: asyncio.run(bridge.serve()), daemon=True)
            t.start()
            deadline = time.monotonic() + 3.0
            while not os.path.exists(sock_path) and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(os.path.exists(sock_path))

            mfd, sfd = pty.openpty()
            proc = None
            try:
                proc = subprocess.Popen(
                    [
                        manifest.PYTHON_BIN,
                        manifest.MUX_ATTACH_SCRIPT,
                        '--session=kmux_t1_p1',
                        '--ws-id=t1',
                        f'--bridge-sock={sock_path}',
                        '--no-autostart',
                        '--no-fallback',
                        '--',
                        'devbox',
                    ],
                    stdin=sfd,
                    stdout=sfd,
                    stderr=sfd,
                    close_fds=True,
                )
                os.close(sfd)
                sfd = -1

                import select as _sel
                out = bytearray()
                t_end = time.monotonic() + 4.0
                sent_hi = False
                sent_exit = False
                while time.monotonic() < t_end:
                    r, _, _ = _sel.select([mfd], [], [], 0.1)
                    if r:
                        try:
                            ch = os.read(mfd, 4096)
                            if not ch:
                                break
                            out.extend(ch)
                        except OSError:
                            break
                    if not sent_hi and b'ATTACHED:kmux_t1_p1' in out:
                        os.write(mfd, b'hello_pty')
                        sent_hi = True
                    elif sent_hi and not sent_exit and b'ECHO:hello_pty' in out:
                        os.write(mfd, b'__EXIT_42__')
                        sent_exit = True
                    if proc.poll() is not None:
                        break
                rc = proc.wait(timeout=3.0)
                self.assertIn(b'ATTACHED:kmux_t1_p1', bytes(out))
                self.assertIn(b'ECHO:hello_pty', bytes(out))
                self.assertEqual(rc, 42)
            finally:
                if sfd >= 0:
                    os.close(sfd)
                os.close(mfd)
                if proc is not None and proc.poll() is None:
                    proc.terminate()
                    proc.wait(timeout=2.0)
                mux_bridge.notify_bridge_control(mux_proto.MSG_SHUTDOWN, {}, sock_path=sock_path)
                t.join(timeout=3.0)

    def test_priority_queue_places_rpc_between_focused_and_background(self) -> None:
        q = mux_bridge.TunnelPriorityQueue()
        q.set_focus(2)
        q.put_stream(1, b'bg1')
        q.put_rpc(b'rpc1')
        q.put_stream(2, b'foc1')
        q.put_control(b'ctl1')
        got = [q._pop_nowait() for _ in range(4)]
        self.assertEqual(got, [b'ctl1', b'foc1', b'rpc1', b'bg1'])

    def test_control_plane_rpc_routing_and_passive_fallback(self) -> None:
        """Milestone 2: control-plane ops ride active mux tunnel with zero SSH spawns and stay passive when offline."""
        with tempfile.TemporaryDirectory(prefix='km-', dir='/tmp') as td:
            sock_path = os.path.join(td, 'rpc.sock')
            relay_py = os.path.join(td, 'mock_relay.py')
            with open(relay_py, 'w', encoding='utf-8') as f:
                f.write(_MOCK_RELAY_SCRIPT)

            bridge = mux_bridge.MuxBridge(
                sock_path,
                ping_interval=5.0,
                ping_timeout=2.0,
                host_idle_secs=10.0,
                bridge_idle_secs=30.0,
                relay_cmd_override=[manifest.PYTHON_BIN, relay_py, 'echo'],
            )
            t = threading.Thread(target=lambda: asyncio.run(bridge.serve()), daemon=True)
            t.start()
            deadline = time.monotonic() + 3.0
            while not os.path.exists(sock_path) and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(os.path.exists(sock_path))

            c1 = None
            try:
                with mock.patch.dict(os.environ, {'KMUX_BRIDGE_SOCK': sock_path}):
                    mux_bridge.invalidate_tunnel_status_cache()

                    # 1. Strictly passive before any pane attaches: must NOT spawn a tunnel
                    ok0, _res0, err0 = mux_bridge.rpc_call('devbox', 'metrics', {}, sock_path=sock_path)
                    self.assertFalse(ok0)
                    self.assertEqual(err0, 'tunnel_not_connected')
                    st0 = mux_bridge.query_bridge_status(sock_path)
                    self.assertEqual(st0['tunnels'], [])

                    # 2. Attach one pane so the 'devbox' tunnel connects
                    c1 = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    c1.connect(sock_path)
                    c1.sendall(mux_proto.encode_json_frame(1, mux_proto.MSG_ATTACH, {
                        'host': 'devbox', 'session': 'kmux_w1_p1', 'cols': 80, 'rows': 24,
                    }))
                    b1 = bytearray()
                    _recv_until(c1, b1, lambda fs: any(f[1] == mux_proto.MSG_ATTACH_OK for f in fs))
                    mux_bridge.invalidate_tunnel_status_cache()

                    # 3. All control-plane helpers must succeed with ZERO subprocess.run (SSH) spawns!
                    with mock.patch.object(subprocess, 'run', side_effect=AssertionError('SSH subprocess should not be spawned!')):
                        self.assertTrue(ssh_util.is_host_connected('devbox'))

                        r_exec = ssh_util.run_remote_cmd('devbox', 'echo hi', input_text='IN')
                        self.assertTrue(r_exec.ok)
                        self.assertEqual(r_exec.transport, 'mux')
                        self.assertEqual(r_exec.stdout, 'RPC_EXEC:echo hi|STDIN:IN')

                        metrics = telemetry._fetch_host_metrics('devbox')
                        self.assertIsNotNone(metrics)
                        assert metrics is not None
                        self.assertEqual(metrics['ram_pct'], 42)
                        self.assertEqual(metrics['disk_pct'], 33)
                        self.assertEqual(metrics['os_id'], 'debian')
                        self.assertEqual(metrics['session_cwds'], {'kmux_w1_p1': '/home/user/proj'})
                        self.assertTrue(metrics['ctl_sock_ok'])

                        cwds = kmux_tree.probe_remote_session_cwds_passive('devbox')
                        self.assertEqual(cwds, {'kmux_w1_p1': '/home/user/proj'})

                        zlist = shpool_state.list_remote_sessions('devbox')
                        self.assertEqual(zlist, [('kmux_w1_p1', 'attached')])

                        kill_ok, kill_err = shpool_state.kill_remote_sessions('devbox', ['kmux_w1_p1'])
                        self.assertTrue(kill_ok, kill_err)

                        ws_ok, ws_data, ws_err = shpool_mux._run_remote_mux('devbox', ['list'])
                        self.assertTrue(ws_ok, ws_err)
                        self.assertEqual(ws_data['workspaces'][0]['id'], 'w1')

                        self.assertTrue(telemetry.persist_pane_vars('devbox', 'kmux_w1_p1', {'pin_icon': 'X'}, background=False))
                        if _actions_nav is not None:
                            _actions_nav._write_remote_pane_vars_batch('devbox', {'kmux_w1_p1': {'pin_badge': '2'}})

                    st1 = mux_bridge.query_bridge_status(sock_path)
                    self.assertIsNotNone(st1)
                    assert st1 is not None
                    self.assertGreaterEqual(st1['tunnels'][0]['rpc_count'], 7)
                    self.assertIn('rpc', st1['tunnels'][0]['caps'])
            finally:
                if c1 is not None:
                    c1.close()
                mux_bridge.invalidate_tunnel_status_cache()
                mux_bridge.notify_bridge_control(mux_proto.MSG_SHUTDOWN, {}, sock_path=sock_path)
                t.join(timeout=3.0)

    def test_rpc_unsupported_relay_falls_back_to_ssh(self) -> None:
        """Older kmux-relay without 'rpc' cap returns rpc_unsupported and run_remote_cmd falls back cleanly."""
        with tempfile.TemporaryDirectory(prefix='km-', dir='/tmp') as td:
            sock_path = os.path.join(td, 'norpc.sock')
            relay_py = os.path.join(td, 'mock_relay.py')
            with open(relay_py, 'w', encoding='utf-8') as f:
                f.write(_MOCK_RELAY_SCRIPT)

            bridge = mux_bridge.MuxBridge(
                sock_path,
                ping_interval=5.0,
                ping_timeout=2.0,
                host_idle_secs=10.0,
                bridge_idle_secs=30.0,
                relay_cmd_override=[manifest.PYTHON_BIN, relay_py, 'no_rpc'],
            )
            t = threading.Thread(target=lambda: asyncio.run(bridge.serve()), daemon=True)
            t.start()
            deadline = time.monotonic() + 3.0
            while not os.path.exists(sock_path) and time.monotonic() < deadline:
                time.sleep(0.02)
            c1 = None
            try:
                with mock.patch.dict(os.environ, {'KMUX_BRIDGE_SOCK': sock_path}):
                    mux_bridge.invalidate_tunnel_status_cache()
                    c1 = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    c1.connect(sock_path)
                    c1.sendall(mux_proto.encode_json_frame(1, mux_proto.MSG_ATTACH, {
                        'host': 'devbox', 'session': 'kmux_w1_p1', 'cols': 80, 'rows': 24,
                    }))
                    b1 = bytearray()
                    _recv_until(c1, b1, lambda fs: any(f[1] == mux_proto.MSG_ATTACH_OK for f in fs))
                    mux_bridge.invalidate_tunnel_status_cache()

                    self.assertTrue(mux_bridge.is_host_tunnel_connected('devbox'))
                    self.assertFalse(mux_bridge.has_host_rpc_tunnel('devbox'))
                    ok, _res, err = mux_bridge.rpc_call('devbox', 'exec', {'cmd': 'echo hi'})
                    self.assertFalse(ok)
                    self.assertEqual(err, 'rpc_unsupported')

                    fake_ssh_res = mock.Mock(returncode=0, stdout='FROM_SSH', stderr='')
                    with mock.patch.object(ssh_util, 'is_control_master_alive', return_value=True), \
                         mock.patch.object(subprocess, 'run', return_value=fake_ssh_res) as m_run:
                        r = ssh_util.run_remote_cmd('devbox', 'echo hi')
                        self.assertTrue(r.ok)
                        self.assertEqual(r.transport, 'ssh')
                        self.assertEqual(r.stdout, 'FROM_SSH')
                        self.assertEqual(m_run.call_count, 1)
            finally:
                if c1 is not None:
                    c1.close()
                mux_bridge.invalidate_tunnel_status_cache()
                mux_bridge.notify_bridge_control(mux_proto.MSG_SHUTDOWN, {}, sock_path=sock_path)
                t.join(timeout=3.0)

    def test_mux_tunnel_config_resolution_and_argv_respects_ssh_config(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = os.path.join(td, 'kitty_mux.toml')
            with open(cfg_path, 'w', encoding='utf-8') as f:
                f.write(
                    '[statusbar.host_aliases]\n'
                    '"work.example.com" = "workbox"\n'
                    '[transport]\n'
                    'default = "mux"\n'
                    '[transport.mux]\n'
                    'ping_interval = 10.0\n'
                    'auto_reconnect_max_secs = 240.0\n'
                    '[transport.mux."*.example.com"]\n'
                    'ping_kill = false\n'
                    'ping_interval = 15.0\n'
                    '[transport.mux.directbox]\n'
                    'server_alive_interval = 30\n'
                    'server_alive_count_max = 4\n'
                )
            with mock.patch.dict(os.environ, {'KITTY_MUX_CONFIG': cfg_path}):
                mux_config.reload_config()
                opts_work = mux_config.resolve_mux_tunnel_options('work.example.com')
                self.assertEqual(opts_work['ping_interval'], 15.0)
                self.assertEqual(opts_work['ping_kill'], False)
                self.assertEqual(opts_work['auto_reconnect_max_secs'], 240.0)
                self.assertNotIn('server_alive_interval', opts_work)

                opts_direct = mux_config.resolve_mux_tunnel_options('directbox')
                self.assertEqual(opts_direct['ping_interval'], 10.0)
                self.assertEqual(opts_direct['server_alive_interval'], 30)
                self.assertEqual(opts_direct['server_alive_count_max'], 4)

                bridge = mux_bridge.MuxBridge(os.path.join(td, 'b.sock'))

                async def _build_argvs() -> tuple[list[str], list[str]]:
                    # Default / roaming host: must NOT override ~/.ssh/config ServerAliveInterval
                    t_work = mux_bridge.HostTunnel(bridge, 'work.example.com')
                    a_work, _, _ = t_work._build_tunnel_argv(force_no_cm=False)
                    # Host with explicit server_alive_interval in [transport.mux] passes it through
                    t_direct = mux_bridge.HostTunnel(bridge, 'directbox')
                    a_direct, _, _ = t_direct._build_tunnel_argv(force_no_cm=False)
                    return a_work, a_direct

                argv_work, argv_direct = asyncio.run(_build_argvs())
                self.assertNotIn('ServerAliveInterval=15', ' '.join(argv_work))
                self.assertIn('BatchMode=yes', ' '.join(argv_work))

                joined_direct = ' '.join(argv_direct)
                self.assertIn('ServerAliveInterval=30', joined_direct)
                self.assertIn('ServerAliveCountMax=4', joined_direct)

    def test_ping_kill_false_preserves_roaming_tunnel_across_missed_pings(self) -> None:
        with tempfile.TemporaryDirectory(prefix='km-', dir='/tmp') as td:
            sock_path = os.path.join(td, 'roam.sock')
            relay_py = os.path.join(td, 'mock_relay.py')
            with open(relay_py, 'w', encoding='utf-8') as f:
                f.write(_MOCK_RELAY_SCRIPT)
            bridge = mux_bridge.MuxBridge(
                sock_path,
                ping_interval=0.1,
                ping_timeout=0.1,
                ping_max_misses=1,
                ping_kill=False,
                host_idle_secs=10.0,
                bridge_idle_secs=30.0,
                relay_cmd_override=[manifest.PYTHON_BIN, relay_py, 'hang_ping'],
            )
            t = threading.Thread(target=lambda: asyncio.run(bridge.serve()), daemon=True)
            t.start()
            deadline = time.monotonic() + 3.0
            while not os.path.exists(sock_path) and time.monotonic() < deadline:
                time.sleep(0.02)
            c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                c.connect(sock_path)
                c.sendall(mux_proto.encode_json_frame(1, mux_proto.MSG_ATTACH, {
                    'host': 'devbox', 'session': 's1', 'cols': 80, 'rows': 24,
                }))
                buf = bytearray()
                _recv_until(c, buf, lambda fs: any(m == mux_proto.MSG_ATTACH_OK for _, m, _, _ in fs))
                st0 = mux_bridge.query_bridge_status(sock_path)
                assert st0 is not None
                pid0 = st0['tunnels'][0]['remote_pid']
                # Wait across several missed pings; roaming tunnel must NOT be killed!
                time.sleep(0.55)
                st1 = mux_bridge.query_bridge_status(sock_path)
                assert st1 is not None
                self.assertEqual(st1['tunnels'][0]['state'], 'connected')
                self.assertEqual(st1['tunnels'][0]['reconnect_count'], 0)
                self.assertEqual(st1['tunnels'][0]['remote_pid'], pid0)
            finally:
                c.close()
                mux_bridge.notify_bridge_control(mux_proto.MSG_SHUTDOWN, {}, sock_path=sock_path)
                t.join(timeout=3.0)

    def test_auth_failure_fast_pauses_and_wakes_on_retry_now(self) -> None:
        self.assertTrue(mux_bridge.is_auth_failure('Permission denied (publickey)'))
        self.assertTrue(mux_bridge.is_auth_failure('Certificate invalid: expired'))
        self.assertTrue(mux_bridge.is_auth_failure('Unknown error: 65535'))
        self.assertTrue(mux_bridge.is_auth_failure('sk_sign failed with code -1'))
        self.assertFalse(mux_bridge.is_auth_failure('Connection timed out'))
        self.assertFalse(mux_bridge.is_auth_failure('tunnel ping timeout'))

        with tempfile.TemporaryDirectory(prefix='km-', dir='/tmp') as td:
            sock_path = os.path.join(td, 'authpause.sock')
            relay_py = os.path.join(td, 'mock_relay.py')
            with open(relay_py, 'w', encoding='utf-8') as f:
                f.write(_MOCK_RELAY_SCRIPT)
            bridge = mux_bridge.MuxBridge(
                sock_path,
                ping_interval=5.0,
                ping_timeout=2.0,
                auth_fail_pause_after=1,
                auto_reconnect_max_secs=180.0,
                host_idle_secs=10.0,
                bridge_idle_secs=30.0,
                relay_cmd_override=[manifest.PYTHON_BIN, relay_py, 'auth_fail'],
            )
            t = threading.Thread(target=lambda: asyncio.run(bridge.serve()), daemon=True)
            t.start()
            deadline = time.monotonic() + 3.0
            while not os.path.exists(sock_path) and time.monotonic() < deadline:
                time.sleep(0.02)
            c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                c.connect(sock_path)
                c.sendall(mux_proto.encode_json_frame(1, mux_proto.MSG_ATTACH, {
                    'host': 'devbox', 'session': 's1', 'cols': 80, 'rows': 24,
                }))
                buf = bytearray()
                got = _recv_until(
                    c, buf,
                    lambda fs: any(
                        m == mux_proto.MSG_TUNNEL_STATE and mux_proto.decode_json_payload(p).get('state') == 'paused'
                        for _, m, _, p in fs
                    ),
                    timeout=4.0,
                )
                paused_frames = [
                    mux_proto.decode_json_payload(p)
                    for _, m, _, p in got
                    if m == mux_proto.MSG_TUNNEL_STATE and mux_proto.decode_json_payload(p).get('state') == 'paused'
                ]
                self.assertTrue(paused_frames)
                self.assertTrue(paused_frames[-1].get('auth_failed'))
                st_paused = mux_bridge.query_bridge_status(sock_path)
                assert st_paused is not None
                self.assertEqual(st_paused['tunnels'][0]['state'], 'paused')
                rc_before = st_paused['tunnels'][0]['reconnect_count']

                # Must remain idle/paused (no retry storm)
                time.sleep(0.4)
                st_still = mux_bridge.query_bridge_status(sock_path)
                assert st_still is not None
                self.assertEqual(st_still['tunnels'][0]['state'], 'paused')
                self.assertEqual(st_still['tunnels'][0]['reconnect_count'], rc_before)

                # Explicit MSG_RETRY_NOW immediately wakes the paused tunnel
                bridge.relay_cmd_override = [manifest.PYTHON_BIN, relay_py, 'echo']
                c.sendall(mux_proto.encode_json_frame(0, mux_proto.MSG_RETRY_NOW, {'host': 'devbox', 'reset': False}))
                got_ok = _recv_until(c, buf, lambda fs: any(m == mux_proto.MSG_ATTACH_OK for _, m, _, _ in fs), timeout=4.0)
                self.assertTrue(any(m == mux_proto.MSG_ATTACH_OK for _, m, _, _ in got_ok))
            finally:
                c.close()
                mux_bridge.notify_bridge_control(mux_proto.MSG_SHUTDOWN, {}, sock_path=sock_path)
                t.join(timeout=3.0)

    def test_auto_reconnect_pauses_after_max_secs_on_transient_failure(self) -> None:
        with tempfile.TemporaryDirectory(prefix='km-', dir='/tmp') as td:
            sock_path = os.path.join(td, 'maxpause.sock')
            relay_py = os.path.join(td, 'mock_relay.py')
            with open(relay_py, 'w', encoding='utf-8') as f:
                f.write(_MOCK_RELAY_SCRIPT)
            bridge = mux_bridge.MuxBridge(
                sock_path,
                ping_interval=5.0,
                ping_timeout=2.0,
                auto_reconnect_max_secs=0.25,
                host_idle_secs=10.0,
                bridge_idle_secs=30.0,
                relay_cmd_override=[manifest.PYTHON_BIN, relay_py, 'net_fail'],
            )
            t = threading.Thread(target=lambda: asyncio.run(bridge.serve()), daemon=True)
            t.start()
            deadline = time.monotonic() + 3.0
            while not os.path.exists(sock_path) and time.monotonic() < deadline:
                time.sleep(0.02)
            c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                c.connect(sock_path)
                c.sendall(mux_proto.encode_json_frame(1, mux_proto.MSG_ATTACH, {
                    'host': 'devbox', 'session': 's1', 'cols': 80, 'rows': 24,
                }))
                buf = bytearray()
                _recv_until(
                    c, buf,
                    lambda fs: any(
                        m == mux_proto.MSG_TUNNEL_STATE and mux_proto.decode_json_payload(p).get('state') == 'paused'
                        for _, m, _, p in fs
                    ),
                    timeout=4.0,
                )
                st = mux_bridge.query_bridge_status(sock_path)
                assert st is not None
                self.assertEqual(st['tunnels'][0]['state'], 'paused')
            finally:
                c.close()
                mux_bridge.notify_bridge_control(mux_proto.MSG_SHUTDOWN, {}, sock_path=sock_path)
                t.join(timeout=3.0)

    def test_mux_attach_in_place_banner_updates_and_no_flood(self) -> None:
        import importlib.util
        import re as _re
        spec = importlib.util.spec_from_file_location('mux_attach_mod', manifest.MUX_ATTACH_SCRIPT)
        assert spec is not None and spec.loader is not None
        ma = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(ma)

        # 1. Unit check: first banner cleans up stale modes & enters alt-screen once;
        #    subsequent updates repaint in-place via synchronized home+clear without scrolling.
        b1 = ma._format_banner_bytes(
            'devbox', 'kmux_w1_p1', 'disconnected', 'line1\nline2 ' + ('x' * 200), 60,
            rows=20, in_place=False, include_cleanup=True,
        )
        self.assertTrue(b1.startswith(mux_proto.TTY_CLEANUP_SEQ + b'\x1b[?1049h\x1b[?25l'))
        self.assertIn(b'\x1b[?2026h\x1b[H\x1b[J', b1)
        self.assertTrue(b1.endswith(b'\x1b[?2026l'))

        b2 = ma._format_banner_bytes(
            'devbox', 'kmux_w1_p1', 'paused', 'Permission denied — auth required', 60,
            rows=20, in_place=True, include_cleanup=False,
        )
        self.assertNotIn(mux_proto.TTY_CLEANUP_SEQ, b2)
        self.assertNotIn(b'\x1b[?1049h', b2)
        self.assertTrue(b2.startswith(b'\x1b[?2026h\x1b[H\x1b[J'))
        self.assertIn('⏸'.encode('utf-8'), b2)
        # Verify visible lines fit strictly within cols (never wrap!) and rows (never scroll!)
        plain_body = _re.sub(r'\x1b\[[0-9;?]*[A-Za-z]', '', b1.decode('utf-8')).replace('\r', '')
        plain_lines = plain_body.split('\n')
        self.assertLessEqual(len(plain_lines), 20)
        for ln in plain_lines:
            self.assertLessEqual(len(ln), 60)

        # Compact narrow pane check (cols=28, rows=5)
        b_small = ma._format_banner_bytes(
            'devbox', 'kmux_w1_p1', 'disconnected', 'very long error message ' * 10, 28,
            rows=5, in_place=True, include_cleanup=False,
        )
        small_lines = _re.sub(r'\x1b\[[0-9;?]*[A-Za-z]', '', b_small.decode('utf-8')).replace('\r', '').split('\n')
        self.assertLessEqual(len(small_lines), 5)
        for ln in small_lines:
            self.assertLessEqual(len(ln), 27)

        # 2. End-to-end PTY test: multiple retries + pause stay inside one alt-screen session
        #    and exit alt-screen cleanly on 'q'
        import pty
        import select as _sel
        with tempfile.TemporaryDirectory(prefix='km-', dir='/tmp') as td:
            sock_path = os.path.join(td, 'nofld.sock')
            relay_py = os.path.join(td, 'mock_relay.py')
            with open(relay_py, 'w', encoding='utf-8') as f:
                f.write(_MOCK_RELAY_SCRIPT)
            bridge = mux_bridge.MuxBridge(
                sock_path,
                ping_interval=5.0,
                ping_timeout=2.0,
                auth_fail_pause_after=2,
                auto_reconnect_max_secs=180.0,
                host_idle_secs=10.0,
                bridge_idle_secs=30.0,
                relay_cmd_override=[manifest.PYTHON_BIN, relay_py, 'auth_fail'],
            )
            t = threading.Thread(target=lambda: asyncio.run(bridge.serve()), daemon=True)
            t.start()
            deadline = time.monotonic() + 3.0
            while not os.path.exists(sock_path) and time.monotonic() < deadline:
                time.sleep(0.02)
            mfd, sfd = pty.openpty()
            proc = None
            try:
                proc = subprocess.Popen(
                    [
                        manifest.PYTHON_BIN,
                        manifest.MUX_ATTACH_SCRIPT,
                        '--bridge-sock', sock_path,
                        '--no-autostart',
                        '--no-fallback',
                        '--session', 'kmux_w1_p1',
                        '--', 'devbox',
                    ],
                    stdin=sfd, stdout=sfd, stderr=sfd, close_fds=True,
                )
                os.close(sfd)
                sfd = -1
                out = bytearray()
                t_end = time.monotonic() + 6.0
                while time.monotonic() < t_end:
                    r, _, _ = _sel.select([mfd], [], [], 0.15)
                    if r:
                        ch = os.read(mfd, 4096)
                        if ch:
                            out.extend(ch)
                            if b'kmux [paused]' in out:
                                break
                raw_before_quit = bytes(out)
                self.assertIn(b'kmux [paused]', raw_before_quit)
                # Enters alt-screen exactly once and repaints in place via synchronized home+clear
                self.assertEqual(raw_before_quit.count(b'\x1b[?1049h'), 1)
                self.assertGreaterEqual(raw_before_quit.count(b'\x1b[?2026h\x1b[H\x1b[J'), 2)
                os.write(mfd, b'q')
                # Read PTY output BEFORE wait() so BSD/macOS PTY never drops trailing bytes on slave close
                tail_end = time.monotonic() + 3.0
                while time.monotonic() < tail_end:
                    r, _, _ = _sel.select([mfd], [], [], 0.1)
                    if not r:
                        if proc.poll() is not None:
                            break
                        continue
                    try:
                        ch = os.read(mfd, 4096)
                    except OSError:
                        break
                    if not ch:
                        break
                    out.extend(ch)
                    if b'\x1b[?25h\x1b[?1049l' in out:
                        break
                rc = proc.wait(timeout=3.0)
                self.assertEqual(rc, 0)
                self.assertIn(b'\x1b[?25h\x1b[?1049l', bytes(out))
            finally:
                if sfd >= 0:
                    os.close(sfd)
                os.close(mfd)
                if proc is not None and proc.poll() is None:
                    proc.terminate()
                    proc.wait(timeout=2.0)
                mux_bridge.notify_bridge_control(mux_proto.MSG_SHUTDOWN, {}, sock_path=sock_path)
                t.join(timeout=3.0)


if __name__ == '__main__':
    unittest.main()
