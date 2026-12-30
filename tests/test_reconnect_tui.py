"""Tests for alternate-screen reconnect TUI and anti-flooding in ssh.py, mux_attach.py, and mux_bridge.py."""

from __future__ import annotations

import asyncio
from contextlib import suppress
import fcntl
import json
import os
import pty
import re
import select
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
import types
import unittest
from unittest import mock

_TESTS_DIR = os.path.dirname(os.path.realpath(__file__))
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)
import _bootstrap  # noqa: E402,F401

from kitty_mux import ctl_server
from kitty_mux import manifest
from kitty_mux import mux_bridge
from kitty_mux import mux_proto
from kitty_mux import paths
from kitty_mux import plugins as mux_plugins
from kitty_mux import reconnect_ui
from kitty_mux import ssh as mux_ssh

_PY_BIN = (
    '/usr/bin/python3'
    if (sys.platform == 'darwin' and os.path.exists('/usr/bin/python3'))
    else (shutil.which('python3') or sys.executable)
)
_ANSI_RE = re.compile(r'\x1b(?:\[[0-9;?]*[A-Za-z]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[()][A-Za-z0-9])')


def _set_pty_winsize(fd: int, rows: int, cols: int) -> None:
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack('HHHH', rows, cols, 0, 0))


def _read_pty_until(mfd: int, needle: bytes, timeout: float = 6.0) -> bytes:
    buf = bytearray()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        rem = max(0.02, deadline - time.monotonic())
        r, _, _ = select.select([mfd], [], [], min(0.15, rem))
        if not r:
            continue
        try:
            chunk = os.read(mfd, 4096)
        except OSError:
            break
        if not chunk:
            break
        buf.extend(chunk)
        if needle in buf:
            break
    return bytes(buf)


class TestReconnectUIRendering(unittest.TestCase):
    def test_full_and_compact_frames_never_exceed_cols_or_rows(self) -> None:
        long_err = (
            'Proxy error: \x1b[31mSSO session expired\x1b[0m; '
            + 'token_with_no_spaces_' + ('a' * 90)
            + ' 中文宽字符测试 '
            + ('extra detail text ' * 12)
        )
        actions = [
            ('Enter', 'now'),
            ('a', 'all panes'),
            ('w', 'wake'),
            ('r', 'reset SSH'),
            ('q', 'close'),
        ]
        sizes = [
            (120, 40),
            (80, 24),
            (60, 12),
            (46, 9),
            (43, 12),
            (32, 6),
            (22, 4),
            (18, 3),
        ]
        for cols, rows in sizes:
            frame = reconnect_ui.render_reconnect_screen(
                'devbox.example.com',
                'kmux_w1_p1',
                'reconnecting',
                cols,
                rows,
                headline='Reconnecting in 5s… (attempt #4)',
                detail=long_err,
                meta='disconnected 09:18:02 · attempt #4',
                actions=actions,
            )
            self.assertTrue(frame.startswith('\033[?2026h\033[H\033[J'))
            self.assertTrue(frame.endswith('\033[?2026l'))
            plain = _ANSI_RE.sub('', frame).replace('\r', '')
            lines = plain.split('\n')
            self.assertLessEqual(len(lines), rows, f'too many lines for {cols}x{rows}: {len(lines)}')
            for ln in lines:
                w = reconnect_ui.display_width(ln)
                self.assertLessEqual(w, cols, f'line wrapped for {cols}x{rows} (w={w}): {ln!r}')
            # Full card mode verifies uniform left/right border alignment
            if cols >= 44 and rows >= 9:
                card_lines = [ln.lstrip(' ') for ln in lines if ln.strip()]
                widths = {reconnect_ui.display_width(cl) for cl in card_lines}
                self.assertEqual(len(widths), 1, f'misaligned card widths for {cols}x{rows}: {widths}')

    def test_alt_screen_ui_lifecycle_dedup_and_disabled_noop(self) -> None:
        rfd, wfd = os.pipe()
        try:
            # Disabled mode writes nothing
            ui_off = reconnect_ui.AltScreenUI(wfd, enabled=False)
            ui_off.render('devbox', 'main', 'disconnected', headline='Lost')
            ui_off.leave()
            self.assertFalse(ui_off.active)
            rdy, _, _ = select.select([rfd], [], [], 0.05)
            self.assertEqual(rdy, [])

            # Enabled mode enters once, deduplicates identical redraws, and leaves cleanly once
            ui = reconnect_ui.AltScreenUI(wfd, enabled=True)
            ui.render('devbox', 'main', 'disconnected', headline='Lost', detail='timeout')
            self.assertTrue(ui.active)
            first = os.read(rfd, 16384)
            self.assertIn(b'\x1b[?1049h\x1b[?25l', first)

            # Identical render is deduplicated (zero extra writes)
            ui.render('devbox', 'main', 'disconnected', headline='Lost', detail='timeout')
            rdy2, _, _ = select.select([rfd], [], [], 0.05)
            self.assertEqual(rdy2, [])

            # Updated render stays in alt-screen without re-entering
            ui.render('devbox', 'main', 'reconnecting', headline='Reconnecting in 2s…', detail='timeout')
            second = os.read(rfd, 16384)
            self.assertNotIn(b'\x1b[?1049h', second)
            self.assertIn(b'\x1b[?2026h\x1b[H\x1b[J', second)

            # Leave emits alt-screen exit once
            ui.leave()
            self.assertFalse(ui.active)
            third = os.read(rfd, 4096)
            self.assertEqual(third, b'\x1b[?25h\x1b[?1049l')
            ui.leave()
            rdy3, _, _ = select.select([rfd], [], [], 0.05)
            self.assertEqual(rdy3, [])
        finally:
            os.close(rfd)
            os.close(wfd)


class TestSshPyAltScreenReconnectE2E(unittest.TestCase):
    def _write_fake_ssh(self, td: str, *, succeed_after: int, emit_prompt: bool = False) -> tuple[str, str]:
        fake_ssh = os.path.join(td, 'fake-ssh')
        count_file = os.path.join(td, 'attempts.txt')
        alive_file = os.path.join(td, 'cm.alive')
        script = f"""#!{_PY_BIN}
import os, sys, time
args = sys.argv[1:]
if '-G' in args:
    print('controlmaster auto')
    print('controlpath {os.path.join(td, "cm-sock")}')
    print('controlpersist 600')
    sys.exit(0)
if '-O' in args and 'check' in args:
    sys.exit(0 if os.path.exists({alive_file!r}) else 255)
if '-O' in args and 'exit' in args:
    sys.exit(0)
if args and args[-1] == 'true':
    n = 0
    if os.path.exists({count_file!r}):
        with open({count_file!r}, encoding='utf-8') as f:
            n = int((f.read() or '0').strip())
    n += 1
    with open({count_file!r}, 'w', encoding='utf-8') as f:
        f.write(str(n))
    if {emit_prompt!r} and n == 1:
        sys.stderr.write('Confirm user presence for key ED25519-SK SHA256:test\\n')
        sys.stderr.flush()
        time.sleep(0.25)
    if n >= {succeed_after!r}:
        with open({alive_file!r}, 'w', encoding='utf-8') as f:
            f.write('1')
        sys.exit(0)
    sys.stderr.write('E0102 12:34:56.789012 1 proxy.go:42] Proxy error: SSO session expired\\n')
    sys.stderr.write('kex_exchange_identification: Connection closed by remote host\\n')
    sys.stderr.write('Connection closed by UNKNOWN port 65535\\n')
    sys.exit(255)
# Attach invocation once ControlMaster is live
sys.stdout.write('RECONNECTED_OK\\n')
sys.stdout.flush()
sys.exit(0)
"""
        with open(fake_ssh, 'w', encoding='utf-8') as f:
            f.write(script)
        os.chmod(fake_ssh, stat.S_IRWXU)
        return (fake_ssh, count_file)

    def test_ssh_py_retries_in_alt_screen_without_flooding_and_leaves_cleanly_on_reconnect(self) -> None:
        with tempfile.TemporaryDirectory(prefix='km-ssh-tui-', dir='/tmp') as td:
            fake_ssh, _ = self._write_fake_ssh(td, succeed_after=3, emit_prompt=True)
            env = dict(os.environ)
            env['KITTY_MUX_STATE_DIR'] = td
            env['KITTY_MUX_SSH_BIN'] = fake_ssh
            env.pop('KITTY_WINDOW_ID', None)
            mfd, sfd = pty.openpty()
            _set_pty_winsize(mfd, 24, 80)
            proc = None
            try:
                proc = subprocess.Popen(
                    [_PY_BIN, manifest.SHPOOL_SSH_SCRIPT, '--no-auto-wake', '--session', 'main', 'devbox'],
                    stdin=sfd, stdout=sfd, stderr=sfd, env=env, close_fds=True,
                )
                os.close(sfd)
                sfd = -1
                out = bytearray()
                # Wait for first reconnect screen + prompt, then press Enter twice to trigger attempts 2 & 3
                out.extend(_read_pty_until(mfd, b'Reconnecting in', timeout=6.0))
                self.assertIn(b'Confirm user presence for key', bytes(out))
                self.assertIn(b'Proxy error: SSO session expired', bytes(out))
                self.assertNotIn(b'UNKNOWN port 65535', bytes(out))
                self.assertNotIn(b'SSH disconnected', bytes(out))

                # Trigger retry #2 (fails) -> stays in alt-screen without leaving/re-entering
                os.write(mfd, b'\r')
                out.extend(_read_pty_until(mfd, b'attempt #2', timeout=6.0))
                raw_mid = bytes(out)
                self.assertEqual(raw_mid.count(b'\x1b[?1049h'), 1)

                # Trigger retry #3 (succeeds) -> leaves alt-screen cleanly and attaches
                os.write(mfd, b'\r')
                out.extend(_read_pty_until(mfd, b'RECONNECTED_OK', timeout=6.0))
                rc = proc.wait(timeout=4.0)
                self.assertEqual(rc, 0)

                full_out = bytes(out)
                self.assertIn(b'RECONNECTED_OK', full_out)
                self.assertNotIn(b'UNKNOWN port 65535', full_out)
                # Alt-screen entered once and exited cleanly before RECONNECTED_OK
                self.assertEqual(full_out.count(b'\x1b[?1049h'), 1)
                idx_leave = full_out.find(b'\x1b[?25h\x1b[?1049l')
                idx_ok = full_out.find(b'RECONNECTED_OK')
                self.assertGreater(idx_leave, 0)
                self.assertLess(idx_leave, idx_ok)
            finally:
                if sfd >= 0:
                    os.close(sfd)
                os.close(mfd)
                if proc is not None and proc.poll() is None:
                    proc.terminate()
                    proc.wait(timeout=2.0)

    def test_ssh_py_quit_key_leaves_alt_screen_cleanly(self) -> None:
        with tempfile.TemporaryDirectory(prefix='km-ssh-quit-', dir='/tmp') as td:
            fake_ssh, _ = self._write_fake_ssh(td, succeed_after=99)
            env = dict(os.environ)
            env['KITTY_MUX_STATE_DIR'] = td
            env['KITTY_MUX_SSH_BIN'] = fake_ssh
            env.pop('KITTY_WINDOW_ID', None)
            mfd, sfd = pty.openpty()
            _set_pty_winsize(mfd, 20, 70)
            proc = None
            try:
                proc = subprocess.Popen(
                    [_PY_BIN, manifest.SHPOOL_SSH_SCRIPT, '--no-auto-wake', '--session', 'p1', 'devbox'],
                    stdin=sfd, stdout=sfd, stderr=sfd, env=env, close_fds=True,
                )
                os.close(sfd)
                sfd = -1
                out = bytearray(_read_pty_until(mfd, b'Reconnecting in', timeout=6.0))
                self.assertIn(b'\x1b[?1049h', bytes(out))
                self.assertIn(b'Proxy error: SSO session expired', bytes(out))
                os.write(mfd, b'q')
                out.extend(_read_pty_until(mfd, b'\x1b[?25h\x1b[?1049l', timeout=3.0))
                rc = proc.wait(timeout=4.0)
                self.assertEqual(rc, 0)
                self.assertIn(b'\x1b[?25h\x1b[?1049l', bytes(out))
            finally:
                if sfd >= 0:
                    os.close(sfd)
                os.close(mfd)
                if proc is not None and proc.poll() is None:
                    proc.terminate()
                    proc.wait(timeout=2.0)

    def test_run_child_wait_capture_keeps_disconnect_stderr_out_of_stdout_ring(self) -> None:
        cmd = [
            _PY_BIN, '-c',
            (
                'import sys; '
                'sys.stderr.write("client_loop: send disconnect: Broken pipe\\n"); '
                'sys.stderr.write("Connection closed by UNKNOWN port 65535\\n"); '
                'sys.exit(255)'
            ),
        ]
        rc, err = mux_ssh._run_child_wait_capture(cmd, [None], passthrough_prompts=False)
        self.assertEqual(rc, 255)
        self.assertIn('Broken pipe', err)
        self.assertNotIn('UNKNOWN port 65535', err)


class TestMuxBridgeConciseErrors(unittest.TestCase):
    def test_is_auth_failure_and_single_connection_extracts_actionable_error(self) -> None:
        self.assertTrue(mux_bridge.is_auth_failure('Proxy error: SSO session expired'))
        self.assertTrue(mux_bridge.is_auth_failure('401 Unauthorized'))

        with tempfile.TemporaryDirectory(prefix='km-mb-err-', dir='/tmp') as td:
            fake_relay = os.path.join(td, 'fake-relay')
            with open(fake_relay, 'w', encoding='utf-8') as f:
                f.write(
                    f'#!{_PY_BIN}\n'
                    'import sys\n'
                    'sys.stderr.write("E0102 12:34:56.789012 1 proxy.go:42] Proxy error: SSO session expired\\n")\n'
                    'sys.stderr.write("kex_exchange_identification: Connection closed by remote host\\n")\n'
                    'sys.stderr.write("Connection closed by UNKNOWN port 65535\\n")\n'
                    'sys.exit(255)\n'
                )
            os.chmod(fake_relay, stat.S_IRWXU)
            sock_path = os.path.join(td, 'b.sock')
            bridge = mux_bridge.MuxBridge(sock_path, relay_cmd_override=[fake_relay])
            tunnel = mux_bridge.HostTunnel(bridge, 'devbox')
            err_msg, fatal_code = asyncio.run(tunnel._run_single_connection(force_no_cm=False))
            self.assertEqual(fatal_code, '')
            self.assertIn('Proxy error: SSO session expired', err_msg)
            self.assertNotIn('UNKNOWN port 65535', err_msg)

    def test_host_tunnel_and_client_conn_work_without_current_event_loop(self) -> None:
        # On Python 3.9, asyncio.run() clears the thread's default event loop;
        # constructing HostTunnel/ClientConn afterwards must not call get_event_loop().
        async def _noop() -> None:
            return None

        asyncio.run(_noop())

        bridge = mux_bridge.MuxBridge('/tmp/km-lazy-ev-test.sock')
        tunnel = mux_bridge.HostTunnel(bridge, 'devbox')
        client = mux_bridge.ClientConn(1, 'devbox', {'session': 'kmux_w1_p1'}, types.SimpleNamespace())  # type: ignore[arg-type]

        # Pre-loop set/clear/enqueue must succeed and preserve state across loops.
        tunnel.request_retry(reset=True)
        self.assertTrue(tunnel._retry_ev.is_set())
        client.enqueue(b'frame')
        self.assertTrue(client._send_wake.is_set())

        async def _verify_loop() -> None:
            # Already-set event returns immediately
            self.assertTrue(await asyncio.wait_for(tunnel._retry_ev.wait(), timeout=0.5))
            tunnel._retry_ev.clear()
            self.assertFalse(tunnel._retry_ev.is_set())
            loop = asyncio.get_running_loop()
            loop.call_soon(tunnel._retry_ev.set)
            self.assertTrue(await asyncio.wait_for(tunnel._retry_ev.wait(), timeout=0.5))

            self.assertTrue(await asyncio.wait_for(client._send_wake.wait(), timeout=0.5))

        asyncio.run(_verify_loop())
        # Reusing the same tunnel across a second event loop must rebind cleanly.
        tunnel._retry_ev.set()
        asyncio.run(_verify_loop())


class TestBeforeReconnectHook(unittest.TestCase):
    def _start_fake_ctl_server(self, sock_path: str, handler: object) -> tuple[socket.socket, threading.Event, threading.Thread]:
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(sock_path)
        srv.listen(8)
        srv.settimeout(0.1)
        stop = threading.Event()

        def _loop() -> None:
            while not stop.is_set():
                try:
                    conn, _ = srv.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                try:
                    conn.settimeout(1.0)
                    buf = bytearray()
                    while b'\n' not in buf and len(buf) < 8192:
                        ch = conn.recv(4096)
                        if not ch:
                            break
                        buf.extend(ch)
                    if buf:
                        req = json.loads(buf.split(b'\n', 1)[0].decode('utf-8'))
                        resp = handler(req)  # type: ignore[operator]
                        conn.sendall((json.dumps(resp) + '\n').encode('utf-8'))
                except Exception:
                    pass
                finally:
                    conn.close()

        thr = threading.Thread(target=_loop, daemon=True)
        thr.start()
        return (srv, stop, thr)

    def test_plugins_prepare_and_trigger_before_reconnect_wake_and_pause(self) -> None:
        captured: list[tuple[str, object, dict[str, object]]] = []

        def _hook(_boss: object, host: str, on_ready: object, ctx: dict[str, object]) -> bool:
            if host != 'authbox.example.com':
                return False
            captured.append((host, on_ready, dict(ctx)))
            return True

        fake_mod = types.SimpleNamespace(__name__='fake_auth_plugin', on_before_reconnect=_hook)
        boss = types.SimpleNamespace(all_windows=[])

        with mock.patch.object(mux_plugins, 'get_plugins', return_value=[fake_mod]), \
             mock.patch.object(mux_plugins, 'wake_host_panes') as m_wake, \
             mock.patch.object(mux_plugins, 'pause_host_panes') as m_pause:
            # Unhandled host returns False with only_if_handled=True (no side effects)
            handled_plain = mux_plugins.trigger_reconnect_host(
                boss, 'plainbox', only_if_handled=True
            )
            self.assertFalse(handled_plain)
            m_wake.assert_not_called()
            m_pause.assert_not_called()

            # Handled host captures ctx and delegates wake/pause via on_ready
            handled_auth = mux_plugins.trigger_reconnect_host(
                boss,
                'authbox.example.com',
                reset=True,
                auth_failed=True,
                auto=False,
                reason='SSO session expired',
                only_if_handled=True,
            )
            self.assertTrue(handled_auth)
            self.assertEqual(len(captured), 1)
            h, on_ready, ctx = captured[0]
            self.assertEqual(h, 'authbox.example.com')
            self.assertTrue(ctx['reset'])
            self.assertTrue(ctx['auth_failed'])
            self.assertFalse(ctx['auto'])
            self.assertEqual(ctx['reason'], 'SSO session expired')

            on_ready(True, wake_reset=False)  # type: ignore[operator]
            m_wake.assert_called_once_with(boss, 'authbox.example.com')

            m_wake.reset_mock()
            on_ready(True)  # type: ignore[operator]  # inherits reset=True from trigger_reconnect_host
            m_wake.assert_called_once_with(boss, 'authbox.example.com', reset=True, skip_hook=True)

            on_ready(False, 'Auth cancelled')  # type: ignore[operator]
            m_pause.assert_called_once_with(
                boss, 'authbox.example.com', detail='Auth cancelled', auth_failed=True
            )

    def test_ctl_server_before_reconnect_signal_window_and_bridge_fallback(self) -> None:
        fake_win = types.SimpleNamespace(
            id=7,
            destroyed=False,
            user_vars={},
            child=types.SimpleNamespace(cmdline=['python3', 'mux_attach.py', 'authbox.example.com']),
        )
        boss = types.SimpleNamespace(window_id_map={7: fake_win})

        with mock.patch.object(mux_plugins, 'trigger_reconnect_host', return_value=True) as m_trig:
            # Window-based signal resolves host from window identity/context
            r1 = ctl_server._op_signal(
                boss,
                'local',
                {
                    'window_id': 7,
                    'kind': 'before_reconnect',
                    'payload': json.dumps({'reset': True, 'auth_failed': True, 'auto': False, 'reason': 'expired'}),
                },
            )
            self.assertEqual(r1, {'ok': True, 'host': 'authbox.example.com', 'handled': True})
            m_trig.assert_called_once_with(
                boss,
                'authbox.example.com',
                fake_win,
                reset=True,
                auth_failed=True,
                auto=False,
                reason='expired',
                only_if_handled=True,
            )

        with mock.patch.object(mux_plugins, 'trigger_reconnect_host', return_value=False) as m_trig2:
            # Bridge fallback (window_id=0) resolves host from JSON payload
            r2 = ctl_server._op_signal(
                boss,
                'local',
                {
                    'window_id': 0,
                    'kind': 'before_reconnect',
                    'payload': json.dumps({'host': 'plainbox.example.com', 'auto': True}),
                },
            )
            self.assertEqual(r2, {'ok': True, 'host': 'plainbox.example.com', 'handled': False})
            m_trig2.assert_called_once_with(
                boss,
                'plainbox.example.com',
                None,
                reset=False,
                auth_failed=False,
                auto=True,
                reason='',
                only_if_handled=True,
            )

        # Local or invalid host is rejected cleanly
        r_bad = ctl_server._op_signal(
            boss,
            'local',
            {'window_id': 0, 'kind': 'before_reconnect', 'payload': json.dumps({'host': 'local'})},
        )
        self.assertFalse(r_bad['ok'])

    def test_mux_bridge_calls_before_reconnect_hook_proceed_and_pause(self) -> None:
        with tempfile.TemporaryDirectory(prefix='km-mb-hook-', dir='/tmp') as td:
            auth_flag = os.path.join(td, 'auth.ok')
            relay_py = os.path.join(td, 'fake_relay.py')
            with open(relay_py, 'w', encoding='utf-8') as f:
                f.write(
                    f'#!{_PY_BIN}\n'
                    'import os, sys\n'
                    f'sys.path.insert(0, {os.path.dirname(mux_proto.__file__)!r})\n'
                    'import mux_proto\n'
                    f'if not os.path.exists({auth_flag!r}):\n'
                    '    sys.stderr.write("Proxy error: SSO session expired\\n")\n'
                    '    sys.stderr.flush()\n'
                    '    sys.exit(255)\n'
                    'buf = bytearray()\n'
                    'while True:\n'
                    '    chunk = os.read(0, 4096)\n'
                    '    if not chunk:\n'
                    '        break\n'
                    '    buf.extend(chunk)\n'
                    '    for sid, mtype, _fl, payload in mux_proto.drain_frames(buf):\n'
                    '        if mtype == mux_proto.MSG_HELLO:\n'
                    '            os.write(1, mux_proto.encode_json_frame(0, mux_proto.MSG_HELLO_ACK, {"version": 1, "server_pid": os.getpid(), "caps": []}))\n'
                    '        elif mtype == mux_proto.MSG_ATTACH:\n'
                    '            os.write(1, mux_proto.encode_json_frame(sid, mux_proto.MSG_ATTACH_OK, {"session": "p1", "reconnected": False}))\n'
                    '        elif mtype == mux_proto.MSG_SHUTDOWN:\n'
                    '            sys.exit(0)\n'
                )
            os.chmod(relay_py, stat.S_IRWXU)

            bridge_sock = os.path.join(td, 'kmux-bridge.sock')
            ctl_sock = os.path.join(td, f'kmux-ctl-{os.getpid()}-local.sock')
            hook_reqs: list[dict[str, object]] = []
            mode = ['proceed']

            def _ctl_handler(req: dict[str, object]) -> dict[str, object]:
                if req.get('kind') == 'before_reconnect':
                    payload = json.loads(str(req.get('payload') or '{}'))
                    hook_reqs.append(payload)

                    def _complete() -> None:
                        time.sleep(0.05)
                        if mode[0] == 'proceed':
                            with open(auth_flag, 'w', encoding='utf-8') as af:
                                af.write('ok')
                            mux_bridge.notify_bridge_control(
                                mux_proto.MSG_RETRY_NOW,
                                {'host': 'authbox.example.com', 'reset': False, 'skip_hook': True},
                                sock_path=bridge_sock,
                            )
                        else:
                            mux_bridge.notify_bridge_control(
                                mux_proto.MSG_RETRY_NOW,
                                {
                                    'host': 'authbox.example.com',
                                    'pause': True,
                                    'detail': 'Auth cancelled',
                                    'auth_failed': True,
                                },
                                sock_path=bridge_sock,
                            )

                    threading.Thread(target=_complete, daemon=True).start()
                    return {'ok': True, 'host': 'authbox.example.com', 'handled': True}
                return {'ok': True}

            srv, srv_stop, srv_thr = self._start_fake_ctl_server(ctl_sock, _ctl_handler)

            async def _run() -> None:
                bridge = mux_bridge.MuxBridge(
                    bridge_sock,
                    auth_fail_pause_after=1,
                    auto_reconnect_max_secs=180.0,
                    hook_wait_timeout=5.0,
                    relay_cmd_override=[_PY_BIN, relay_py],
                )
                serve_task = asyncio.create_task(bridge.serve())
                for _ in range(100):
                    if os.path.exists(bridge_sock):
                        break
                    await asyncio.sleep(0.02)

                try:
                    # Part 1: auth failure triggers before_reconnect -> plugin creates auth.ok & wakes -> attaches!
                    r, w = await asyncio.open_unix_connection(bridge_sock)
                    w.write(mux_proto.encode_json_frame(1, mux_proto.MSG_ATTACH, {
                        'host': 'authbox.example.com', 'session': 'p1', 'cols': 80, 'rows': 24,
                        'kitty_window_id': '42',
                    }))
                    await w.drain()

                    saw_preparing = False
                    saw_attach_ok = False
                    deadline = time.monotonic() + 5.0
                    while time.monotonic() < deadline:
                        frame = await asyncio.wait_for(mux_bridge._read_frame_async(r), timeout=2.0)
                        if frame is None:
                            break
                        _sid, mtype, _fl, payload = frame
                        if mtype == mux_proto.MSG_TUNNEL_STATE:
                            ts = mux_proto.decode_json_payload(payload)
                            if ts.get('preparing'):
                                saw_preparing = True
                        elif mtype == mux_proto.MSG_ATTACH_OK:
                            saw_attach_ok = True
                            break
                    self.assertTrue(saw_preparing)
                    self.assertTrue(saw_attach_ok)
                    self.assertEqual(len(hook_reqs), 1)
                    self.assertTrue(hook_reqs[0].get('auth_failed'))
                    self.assertTrue(hook_reqs[0].get('auto'))
                    w.close()
                    await w.wait_closed()

                    # Part 2: auth cancel sends pause=True -> bridge transitions immediately to paused
                    os.unlink(auth_flag)
                    mode[0] = 'pause'
                    tunnel = bridge.tunnels['authbox.example.com']
                    await tunnel.shutdown()
                    bridge.tunnels.pop('authbox.example.com', None)

                    r2, w2 = await asyncio.open_unix_connection(bridge_sock)
                    w2.write(mux_proto.encode_json_frame(1, mux_proto.MSG_ATTACH, {
                        'host': 'authbox.example.com', 'session': 'p1', 'cols': 80, 'rows': 24,
                        'kitty_window_id': '42',
                    }))
                    await w2.drain()
                    paused_msg = None
                    deadline2 = time.monotonic() + 5.0
                    while time.monotonic() < deadline2:
                        frame = await asyncio.wait_for(mux_bridge._read_frame_async(r2), timeout=2.0)
                        if frame is None:
                            break
                        _sid, mtype, _fl, payload = frame
                        if mtype == mux_proto.MSG_TUNNEL_STATE:
                            ts = mux_proto.decode_json_payload(payload)
                            if ts.get('state') == 'paused':
                                paused_msg = ts
                                break
                    self.assertIsNotNone(paused_msg)
                    assert paused_msg is not None
                    self.assertTrue(paused_msg.get('auth_failed'))
                    self.assertIn('Auth cancelled', str(paused_msg.get('detail') or ''))
                    w2.close()
                    await w2.wait_closed()
                finally:
                    if bridge._stop_ev is not None:
                        bridge._stop_ev.set()
                    await asyncio.wait_for(serve_task, timeout=4.0)

            try:
                with mock.patch.dict(os.environ, {'KITTY_MUX_STATE_DIR': td}):
                    asyncio.run(_run())
            finally:
                srv_stop.set()
                srv.close()
                srv_thr.join(timeout=2.0)

    def test_mux_attach_enter_and_reset_invoke_before_reconnect_hook(self) -> None:
        with tempfile.TemporaryDirectory(prefix='km-ma-hook-', dir='/tmp') as td:
            bridge_sock = os.path.join(td, 'bridge.sock')
            ctl_sock = os.path.join(td, f'kmux-ctl-{os.getpid()}-local.sock')
            ctl_calls: list[dict[str, object]] = []
            bridge_retries: list[dict[str, object]] = []
            ctl_handled = [True]

            def _ctl_handler(req: dict[str, object]) -> dict[str, object]:
                if req.get('kind') == 'before_reconnect':
                    ctl_calls.append(json.loads(str(req.get('payload') or '{}')))
                    return {'ok': True, 'host': 'authbox.example.com', 'handled': ctl_handled[0]}
                return {'ok': True}

            ctl_srv, ctl_stop, ctl_thr = self._start_fake_ctl_server(ctl_sock, _ctl_handler)

            bsrv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            bsrv.bind(bridge_sock)
            bsrv.listen(4)
            bsrv.settimeout(0.1)
            bstop = threading.Event()

            def _bridge_loop() -> None:
                while not bstop.is_set():
                    try:
                        conn, _ = bsrv.accept()
                    except socket.timeout:
                        continue
                    except OSError:
                        break
                    conn.settimeout(0.2)
                    buf = bytearray()
                    sent_paused = False
                    try:
                        while not bstop.is_set():
                            try:
                                chunk = conn.recv(4096)
                            except socket.timeout:
                                continue
                            if not chunk:
                                break
                            buf.extend(chunk)
                            for _sid, mtype, _fl, payload in mux_proto.drain_frames(buf):
                                if mtype == mux_proto.MSG_ATTACH and not sent_paused:
                                    sent_paused = True
                                    conn.sendall(mux_proto.encode_json_frame(0, mux_proto.MSG_TUNNEL_STATE, {
                                        'host': 'authbox.example.com',
                                        'state': 'paused',
                                        'detail': 'SSO session expired',
                                        'paused': True,
                                        'auth_failed': True,
                                    }))
                                elif mtype == mux_proto.MSG_RETRY_NOW:
                                    bridge_retries.append(mux_proto.decode_json_payload(payload))
                                elif mtype == mux_proto.MSG_DETACH:
                                    return
                    finally:
                        conn.close()

            bthr = threading.Thread(target=_bridge_loop, daemon=True)
            bthr.start()

            env = dict(os.environ)
            env['KITTY_MUX_STATE_DIR'] = td
            env['KITTY_WINDOW_ID'] = '99'
            env['KITTY_PID'] = str(os.getpid())
            mfd, sfd = pty.openpty()
            _set_pty_winsize(mfd, 24, 80)
            proc = None
            try:
                proc = subprocess.Popen(
                    [
                        _PY_BIN,
                        os.path.join(os.path.dirname(mux_proto.__file__), 'mux_attach.py'),
                        '--no-autostart', '--no-fallback', '--bridge-sock', bridge_sock,
                        '--session', 'p1', 'authbox.example.com',
                    ],
                    stdin=sfd, stdout=sfd, stderr=sfd, env=env, close_fds=True,
                )
                os.close(sfd)
                sfd = -1

                out = bytearray(_read_pty_until(mfd, b'Auth required', timeout=4.0))
                self.assertIn(b'Auth required', bytes(out))

                # 1. Enter when plugin handles -> invokes before_reconnect (reset=False), NO premature MSG_RETRY_NOW
                os.write(mfd, b'\r')
                out.extend(_read_pty_until(mfd, b'Preparing connection', timeout=3.0))
                self.assertEqual(len(ctl_calls), 1)
                self.assertFalse(ctl_calls[0]['reset'])
                self.assertTrue(ctl_calls[0]['auth_failed'])
                self.assertFalse(ctl_calls[0]['auto'])
                self.assertEqual(bridge_retries, [])

                # 2. 'r' when plugin handles -> invokes before_reconnect (reset=True), NO premature MSG_RETRY_NOW
                os.write(mfd, b'r')
                out.extend(_read_pty_until(mfd, b'resetting SSH', timeout=3.0))
                self.assertEqual(len(ctl_calls), 2)
                self.assertTrue(ctl_calls[1]['reset'])
                self.assertEqual(bridge_retries, [])

                # 3. Enter when plugin does NOT handle -> sends MSG_RETRY_NOW directly to bridge
                ctl_handled[0] = False
                os.write(mfd, b'\r')
                out.extend(_read_pty_until(mfd, b'Reconnecting', timeout=3.0))
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and not bridge_retries:
                    time.sleep(0.02)
                self.assertEqual(len(bridge_retries), 1)
                self.assertEqual(bridge_retries[0].get('host'), 'authbox.example.com')
                self.assertFalse(bridge_retries[0].get('reset'))

                os.write(mfd, b'q')
                rc = proc.wait(timeout=4.0)
                self.assertEqual(rc, 0)
            finally:
                if sfd >= 0:
                    os.close(sfd)
                os.close(mfd)
                if proc is not None and proc.poll() is None:
                    proc.terminate()
                    proc.wait(timeout=2.0)
                bstop.set()
                bsrv.close()
                bthr.join(timeout=2.0)
                ctl_stop.set()
                ctl_srv.close()
                ctl_thr.join(timeout=2.0)

    def test_ssh_py_enter_invokes_before_reconnect_hook_pause_and_wake(self) -> None:
        with tempfile.TemporaryDirectory(prefix='km-ssh-hook-', dir='/tmp') as td:
            fake_ssh = os.path.join(td, 'fake-ssh')
            alive_file = os.path.join(td, 'cm.alive')
            with open(fake_ssh, 'w', encoding='utf-8') as f:
                f.write(
                    f'#!{_PY_BIN}\n'
                    'import os, sys\n'
                    'args = sys.argv[1:]\n'
                    'if "-G" in args:\n'
                    '    print("controlmaster auto")\n'
                    f'    print("controlpath {os.path.join(td, "cm-sock")}")\n'
                    '    print("controlpersist 600")\n'
                    '    sys.exit(0)\n'
                    'if "-O" in args and "check" in args:\n'
                    f'    sys.exit(0 if os.path.exists({alive_file!r}) else 255)\n'
                    'if "-O" in args and "exit" in args:\n'
                    '    sys.exit(0)\n'
                    'if args and args[-1] == "true":\n'
                    f'    if os.path.exists({alive_file!r}):\n'
                    '        sys.exit(0)\n'
                    '    sys.stderr.write("Proxy error: SSO session expired\\n")\n'
                    '    sys.exit(255)\n'
                    'sys.stdout.write("SSH_HOOK_OK\\n")\n'
                    'sys.stdout.flush()\n'
                    'sys.exit(0)\n'
                )
            os.chmod(fake_ssh, stat.S_IRWXU)

            ctl_sock = os.path.join(td, f'kmux-ctl-{os.getpid()}-local.sock')
            hook_calls: list[dict[str, object]] = []
            proc_ref: list[subprocess.Popen[bytes] | None] = [None]

            def _ctl_handler(req: dict[str, object]) -> dict[str, object]:
                if req.get('kind') == 'before_reconnect':
                    payload = json.loads(str(req.get('payload') or '{}'))
                    hook_calls.append(payload)
                    call_num = len(hook_calls)

                    def _finish() -> None:
                        time.sleep(0.08)
                        p = proc_ref[0]
                        if p is None:
                            return
                        if call_num == 1:
                            # First call cancels -> writes pause marker so ssh.py returns cleanly to paused
                            pm = os.path.join(td, f'ssh-wait-{p.pid}.pause')
                            with open(pm, 'w', encoding='utf-8') as pf:
                                pf.write('1\nAuth cancelled by user\n')
                        else:
                            # Second call succeeds -> marks CM alive and wakes ssh.py via SIGUSR2
                            with open(alive_file, 'w', encoding='utf-8') as af:
                                af.write('1')
                            os.kill(p.pid, signal.SIGUSR2)

                    threading.Thread(target=_finish, daemon=True).start()
                    return {'ok': True, 'host': 'devbox', 'handled': True}
                return {'ok': True}

            ctl_srv, ctl_stop, ctl_thr = self._start_fake_ctl_server(ctl_sock, _ctl_handler)
            env = dict(os.environ)
            env['KITTY_MUX_STATE_DIR'] = td
            env['KITTY_MUX_SSH_BIN'] = fake_ssh
            env['KITTY_WINDOW_ID'] = '55'
            env['KITTY_PID'] = str(os.getpid())
            mfd, sfd = pty.openpty()
            _set_pty_winsize(mfd, 24, 80)
            proc = None
            try:
                proc = subprocess.Popen(
                    [_PY_BIN, manifest.SHPOOL_SSH_SCRIPT, '--no-auto-wake', '--session', 'main', 'devbox'],
                    stdin=sfd, stdout=sfd, stderr=sfd, env=env, close_fds=True,
                )
                proc_ref[0] = proc
                os.close(sfd)
                sfd = -1

                out = bytearray(_read_pty_until(mfd, b'Reconnecting in', timeout=6.0))
                self.assertIn(b'SSO session expired', bytes(out))

                # Press Enter -> hook runs and cancels -> ssh.py transitions to paused card
                os.write(mfd, b'\r')
                out.extend(_read_pty_until(mfd, b'Auth cancelled by user', timeout=4.0))
                self.assertIn(b'Auth required', bytes(out))
                self.assertEqual(len(hook_calls), 1)
                self.assertTrue(hook_calls[0]['auth_failed'])
                self.assertFalse(hook_calls[0]['auto'])

                # Press Enter again -> hook succeeds and sends SIGUSR2 -> ssh.py connects!
                os.write(mfd, b'\r')
                out.extend(_read_pty_until(mfd, b'SSH_HOOK_OK', timeout=5.0))
                rc = proc.wait(timeout=4.0)
                self.assertEqual(rc, 0)
                self.assertIn(b'SSH_HOOK_OK', bytes(out))
                self.assertEqual(len(hook_calls), 2)
            finally:
                if sfd >= 0:
                    os.close(sfd)
                os.close(mfd)
                if proc is not None and proc.poll() is None:
                    proc.terminate()
                    proc.wait(timeout=2.0)
                ctl_stop.set()
                ctl_srv.close()
                ctl_thr.join(timeout=2.0)


class TestMuxWakeOnLan(unittest.TestCase):
    def test_wol_config_defaults_to_manual_only(self) -> None:
        from kitty_mux import ssh_util
        with tempfile.TemporaryDirectory(prefix='km-wol-cfg-', dir='/tmp') as td:
            cfg_path = os.path.join(td, 'config')
            with open(cfg_path, 'w', encoding='utf-8') as f:
                f.write(
                    'Host sleepbox\n'
                    '    HostName sleepbox.local\n'
                    '    # wol-mac 11:22:33:44:55:66\n'
                    '    # wol-ip 192.168.1.50\n'
                    'Host autobox\n'
                    '    HostName 192.168.1.51\n'
                    '    # wol-mac aa:bb:cc:dd:ee:ff\n'
                    '    # wol-auto yes\n'
                )
            cfg = ssh_util.load_wol_config('sleepbox', config_path=cfg_path)
            self.assertIsNotNone(cfg)
            assert cfg is not None
            self.assertFalse(cfg['auto_wake'])
            self.assertEqual(cfg['mac'], '11:22:33:44:55:66')
            self.assertEqual(cfg['ip'], '192.168.1.50')
            self.assertEqual(cfg['mdns'], 'sleepbox.local')
            self.assertEqual(cfg['broadcast'], '192.168.1.255')

            auto_cfg = ssh_util.load_wol_config('autobox', config_path=cfg_path)
            self.assertIsNotNone(auto_cfg)
            assert auto_cfg is not None
            self.assertTrue(auto_cfg['auto_wake'])

    def test_mux_attach_banner_includes_wake_action_only_when_can_wake(self) -> None:
        from kitty_mux import mux_attach
        b_wake = mux_attach._format_banner_bytes(
            'sleepbox', 'p1', 'disconnected', 'Could not resolve hostname', 80,
            in_place=False, include_cleanup=False, can_wake=True,
        )
        plain_wake = _ANSI_RE.sub('', b_wake.decode('utf-8'))
        self.assertIn('[w]', plain_wake)
        self.assertIn('wake', plain_wake)

        b_no_wake = mux_attach._format_banner_bytes(
            'devbox', 'p1', 'disconnected', 'Connection refused', 80,
            in_place=False, include_cleanup=False, can_wake=False,
        )
        plain_no_wake = _ANSI_RE.sub('', b_no_wake.decode('utf-8'))
        self.assertNotIn('[w]', plain_no_wake)

        b_reboot = mux_attach._format_banner_bytes(
            'sleepbox', 'p1', 'host_rebooted', 'Host rebooted', 80,
            in_place=False, include_cleanup=False, can_wake=True,
        )
        plain_reboot = _ANSI_RE.sub('', b_reboot.decode('utf-8'))
        self.assertNotIn('[w]', plain_reboot)

        b_waking = mux_attach._format_banner_bytes(
            'sleepbox', 'p1', 'waking', '', 80,
            in_place=True, include_cleanup=False, headline='Waking sleepbox via Wake-on-LAN (2s)…',
            can_wake=True,
        )
        plain_waking = _ANSI_RE.sub('', b_waking.decode('utf-8'))
        self.assertIn('[waking]', plain_waking)
        self.assertIn('Waking sleepbox via Wake-on-LAN (2s)', plain_waking)

    def test_mux_attach_manual_w_key_only_triggers_wol(self) -> None:
        with tempfile.TemporaryDirectory(prefix='km-ma-wol-', dir='/tmp') as td:
            bridge_sock = os.path.join(td, 'bridge.sock')
            retries: list[dict[str, object]] = []
            bstop = threading.Event()
            bsrv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            bsrv.bind(bridge_sock)
            bsrv.listen(4)
            bsrv.settimeout(0.1)

            def _serve_bridge() -> None:
                while not bstop.is_set():
                    try:
                        conn, _ = bsrv.accept()
                    except socket.timeout:
                        continue
                    except OSError:
                        break
                    conn.settimeout(0.1)
                    buf = bytearray()
                    try:
                        while not bstop.is_set():
                            try:
                                chunk = conn.recv(4096)
                            except socket.timeout:
                                continue
                            if not chunk:
                                break
                            buf.extend(chunk)
                            for _sid, mt, _fl, payload in mux_proto.drain_frames(buf):
                                if mt == mux_proto.MSG_ATTACH:
                                    conn.sendall(mux_proto.encode_json_frame(0, mux_proto.MSG_TUNNEL_STATE, {
                                        'host': 'sleepbox',
                                        'state': 'paused',
                                        'detail': 'Could not resolve hostname sleepbox.local',
                                        'paused': True,
                                        'can_wake': True,
                                    }))
                                elif mt == mux_proto.MSG_RETRY_NOW:
                                    retries.append(mux_proto.decode_json_payload(payload))
                                elif mt == mux_proto.MSG_DETACH:
                                    return
                    except OSError:
                        pass
                    finally:
                        conn.close()

            bthr = threading.Thread(target=_serve_bridge, daemon=True)
            bthr.start()

            env = dict(os.environ)
            env['KITTY_MUX_STATE_DIR'] = td
            env.pop('KITTY_WINDOW_ID', None)
            mfd, sfd = pty.openpty()
            _set_pty_winsize(mfd, 24, 90)
            proc = None
            try:
                proc = subprocess.Popen(
                    [
                        _PY_BIN,
                        os.path.join(os.path.dirname(mux_proto.__file__), 'mux_attach.py'),
                        '--no-autostart', '--no-fallback', '--bridge-sock', bridge_sock,
                        '--session', 'p1', '--no-auto-wake', 'sleepbox',
                    ],
                    stdin=sfd, stdout=sfd, stderr=sfd, env=env, close_fds=True,
                )
                os.close(sfd)
                sfd = -1

                out = bytearray(_read_pty_until(mfd, b'\x1b[?2026l', timeout=4.0))
                self.assertIn(b'[w]', bytes(out))

                # 1. Enter on paused WoL host must NOT set wake=True (manual WoL only)
                os.write(mfd, b'\r')
                out.extend(_read_pty_until(mfd, b'Reconnecting', timeout=3.0))
                out.extend(_read_pty_until(mfd, b'\x1b[?2026l', timeout=1.0))
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and len(retries) < 1:
                    time.sleep(0.02)
                self.assertEqual(len(retries), 1)
                self.assertFalse(retries[0].get('wake'))
                self.assertFalse(retries[0].get('reset'))

                # 2. 'r' reset must NOT set wake=True
                os.write(mfd, b'r')
                out.extend(_read_pty_until(mfd, b'Resetting SSH', timeout=3.0))
                out.extend(_read_pty_until(mfd, b'\x1b[?2026l', timeout=1.0))
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and len(retries) < 2:
                    time.sleep(0.02)
                self.assertEqual(len(retries), 2)
                self.assertTrue(retries[1].get('reset'))
                self.assertFalse(retries[1].get('wake'))

                # 3. 'w' explicitly triggers Wake-on-LAN
                os.write(mfd, b'w')
                out.extend(_read_pty_until(mfd, b'Wake-on-LAN', timeout=3.0))
                out.extend(_read_pty_until(mfd, b'\x1b[?2026l', timeout=1.0))
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and len(retries) < 3:
                    time.sleep(0.02)
                self.assertEqual(len(retries), 3)
                self.assertTrue(retries[2].get('wake'))
                self.assertTrue(retries[2].get('force_wake'))
                self.assertTrue(retries[2].get('reset'))
                self.assertIn(b'Wake-on-LAN', bytes(out))

                os.write(mfd, b'q')
                rc = proc.wait(timeout=4.0)
                self.assertEqual(rc, 0)
            finally:
                if sfd >= 0:
                    os.close(sfd)
                os.close(mfd)
                if proc is not None and proc.poll() is None:
                    proc.terminate()
                    proc.wait(timeout=2.0)
                bstop.set()
                bsrv.close()
                bthr.join(timeout=2.0)

    def test_mux_bridge_wol_strictly_manual_and_wakes_on_explicit_request(self) -> None:
        from kitty_mux import ssh_util
        with tempfile.TemporaryDirectory(prefix='km-mb-wol-', dir='/tmp') as td:
            sock_path = os.path.join(td, 'bridge.sock')
            awake_flag = os.path.join(td, 'awake.flag')
            relay_py = os.path.join(td, 'wol_relay.py')
            with open(relay_py, 'w', encoding='utf-8') as f:
                f.write(
                    'import json, os, struct, sys\n'
                    f'if not os.path.exists({awake_flag!r}):\n'
                    '    sys.stderr.write("ssh: Could not resolve hostname sleepbox.local: nodename nor servname provided\\n")\n'
                    '    sys.stderr.flush()\n'
                    '    sys.exit(255)\n'
                    'HDR = struct.Struct(">IBBI")\n'
                    'def wf(sid, mt, pl=b""):\n'
                    '    sys.stdout.buffer.write(HDR.pack(sid, mt, 0, len(pl)) + pl)\n'
                    '    sys.stdout.buffer.flush()\n'
                    'def rx(n):\n'
                    '    b = bytearray()\n'
                    '    while len(b) < n:\n'
                    '        c = sys.stdin.buffer.read(n - len(b))\n'
                    '        if not c: return None\n'
                    '        b.extend(c)\n'
                    '    return bytes(b)\n'
                    'while True:\n'
                    '    h = rx(10)\n'
                    '    if h is None: break\n'
                    '    sid, mt, _fl, plen = HDR.unpack(h)\n'
                    '    pl = rx(plen) if plen else b""\n'
                    '    if mt == 0x01:\n'
                    '        wf(0, 0x02, json.dumps({"version": 1, "server_pid": os.getpid(), "caps": ["rpc"]}).encode())\n'
                    '    elif mt == 0x10:\n'
                    '        req = json.loads(pl.decode())\n'
                    '        wf(sid, 0x11, json.dumps({"session": req.get("session") or "p1", "reconnected": False}).encode())\n'
                    '    elif mt == 0x0A:\n'
                    '        break\n'
                )

            wol_packets: list[tuple[str, str]] = []

            def _fake_send_wol(mac: str, broadcast: str) -> bool:
                wol_packets.append((mac, broadcast))
                with open(awake_flag, 'w', encoding='utf-8') as af:
                    af.write('1')
                return True

            async def _fake_tcp_open(_self: object, _target: str, _port: int, timeout: float = 0.5) -> bool:
                return os.path.exists(awake_flag)

            wol_cfg = {
                'mac': '11:22:33:44:55:66',
                'broadcast': '192.168.1.255',
                'ip': '192.168.1.50',
                'mdns': '',
                'port': 22,
                'wait_secs': 3.0,
                'auto_wake': True,  # Even if True, mux_bridge must NEVER auto-wake
            }

            async def _run() -> None:
                bridge = mux_bridge.MuxBridge(
                    sock_path,
                    ping_interval=60.0,
                    auto_reconnect_max_secs=0.0,
                    host_idle_secs=10.0,
                    bridge_idle_secs=30.0,
                    relay_cmd_override=[_PY_BIN, relay_py],
                )
                with mock.patch.object(ssh_util, 'load_wol_config', return_value=wol_cfg), \
                     mock.patch.object(ssh_util, 'send_wol_packet', side_effect=_fake_send_wol), \
                     mock.patch.object(ssh_util, 'unlink_dead_cm_sockets'), \
                     mock.patch.object(mux_bridge.HostTunnel, '_tcp_port_open_async', _fake_tcp_open):
                    srv_task = asyncio.create_task(bridge.serve())
                    for _ in range(100):
                        if os.path.exists(sock_path):
                            break
                        await asyncio.sleep(0.02)

                    reader, writer = await asyncio.open_unix_connection(sock_path)
                    try:
                        writer.write(mux_proto.encode_json_frame(1, mux_proto.MSG_ATTACH, {
                            'host': 'sleepbox',
                            'session': 'p1',
                            'auto_wake': True,
                            'cols': 80,
                            'rows': 24,
                        }))
                        await writer.drain()

                        # Wait for disconnected state — must advertise can_wake=True and NOT send WoL
                        saw_disconnected = False
                        for _ in range(10):
                            item = await asyncio.wait_for(mux_bridge._read_frame_async(reader), timeout=3.0)
                            self.assertIsNotNone(item)
                            assert item is not None
                            _sid, mt, _fl, pl = item
                            if mt == mux_proto.MSG_TUNNEL_STATE:
                                ts = mux_proto.decode_json_payload(pl)
                                self.assertTrue(ts.get('can_wake'))
                                if ts.get('state') == 'disconnected':
                                    saw_disconnected = True
                                    break
                        self.assertTrue(saw_disconnected)
                        self.assertEqual(wol_packets, [], 'initial connect/retry must never auto-send WoL')

                        # Plain manual retry (Enter) must also NOT send WoL
                        writer.write(mux_proto.encode_json_frame(0, mux_proto.MSG_RETRY_NOW, {
                            'host': 'sleepbox',
                            'reset': False,
                        }))
                        await writer.drain()
                        saw_retry_disc = False
                        for _ in range(10):
                            item = await asyncio.wait_for(mux_bridge._read_frame_async(reader), timeout=3.0)
                            assert item is not None
                            _sid, mt, _fl, pl = item
                            if mt == mux_proto.MSG_TUNNEL_STATE:
                                ts = mux_proto.decode_json_payload(pl)
                                if ts.get('state') == 'disconnected':
                                    saw_retry_disc = True
                                    break
                        self.assertTrue(saw_retry_disc)
                        self.assertEqual(wol_packets, [], 'plain retry must never send WoL')

                        # Explicit manual wake ([w]) sends WoL, broadcasts waking, and attaches!
                        writer.write(mux_proto.encode_json_frame(0, mux_proto.MSG_RETRY_NOW, {
                            'host': 'sleepbox',
                            'reset': True,
                            'wake': True,
                            'force_wake': True,
                        }))
                        await writer.drain()

                        saw_waking = False
                        saw_attach_ok = False
                        for _ in range(20):
                            item = await asyncio.wait_for(mux_bridge._read_frame_async(reader), timeout=4.0)
                            assert item is not None
                            _sid, mt, _fl, pl = item
                            if mt == mux_proto.MSG_TUNNEL_STATE:
                                ts = mux_proto.decode_json_payload(pl)
                                if ts.get('state') == 'waking':
                                    saw_waking = True
                            elif mt == mux_proto.MSG_ATTACH_OK:
                                saw_attach_ok = True
                                break
                        self.assertTrue(saw_waking)
                        self.assertTrue(saw_attach_ok)
                        self.assertEqual(wol_packets, [('11:22:33:44:55:66', '192.168.1.255')])
                    finally:
                        writer.close()
                        with suppress(Exception):
                            await writer.wait_closed()
                        if bridge._stop_ev is not None:
                            bridge._stop_ev.set()
                        await asyncio.wait_for(srv_task, timeout=4.0)

            asyncio.run(_run())


if __name__ == '__main__':
    unittest.main()
