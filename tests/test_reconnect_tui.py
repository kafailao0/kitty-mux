"""Tests for alternate-screen reconnect TUI and anti-flooding in ssh.py, mux_attach.py, and mux_bridge.py."""

from __future__ import annotations

import asyncio
import fcntl
import os
import pty
import re
import select
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import termios
import time
import unittest

_TESTS_DIR = os.path.dirname(os.path.realpath(__file__))
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)
import _bootstrap  # noqa: E402,F401

from kitty_mux import manifest
from kitty_mux import mux_bridge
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


if __name__ == '__main__':
    unittest.main()
