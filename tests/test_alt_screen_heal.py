"""Tests for automatic alt-screen recovery after kernel TTY injections (e.g. NFS tprintf) and system wake."""

from __future__ import annotations

import fcntl
import os
import pty
import select
import shutil
import struct
import subprocess
import sys
import tempfile
import termios
import time
import types
import unittest
from typing import Any
from unittest import mock

_TESTS_DIR = os.path.dirname(os.path.realpath(__file__))
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)
import _bootstrap  # noqa: E402,F401


from kitty_mux import manifest


def _make_kitty_stub_modules() -> dict[str, types.ModuleType]:
    fake_kitty = types.ModuleType('kitty')
    fake_kitty.__path__ = []  # type: ignore[attr-defined]
    fake_boss = types.ModuleType('kitty.boss')
    fake_boss.Boss = object  # type: ignore[attr-defined]
    fake_constants = types.ModuleType('kitty.constants')
    fake_constants.config_dir = '/tmp'  # type: ignore[attr-defined]
    fake_fdt = types.ModuleType('kitty.fast_data_types')
    fake_fdt.add_timer = lambda _cb, _intv, _rep: 1  # type: ignore[attr-defined]
    fake_fdt.remove_timer = lambda _tid: None  # type: ignore[attr-defined]
    fake_fdt.get_options = lambda: types.SimpleNamespace()  # type: ignore[attr-defined]
    fake_fdt.focus_os_window = lambda _ow: None  # type: ignore[attr-defined]
    fake_notif = types.ModuleType('kitty.notifications')
    fake_notif.OnlyWhen = types.SimpleNamespace(always='always')  # type: ignore[attr-defined]
    fake_utils = types.ModuleType('kitty.utils')
    fake_utils.log_error = lambda _m: None  # type: ignore[attr-defined]
    fake_utils.resolved_shell = lambda _o: ['/bin/sh']  # type: ignore[attr-defined]
    fake_win = types.ModuleType('kitty.window')
    fake_win.Window = object  # type: ignore[attr-defined]
    fake_kitty.boss = fake_boss  # type: ignore[attr-defined]
    fake_kitty.constants = fake_constants  # type: ignore[attr-defined]
    fake_kitty.fast_data_types = fake_fdt  # type: ignore[attr-defined]
    fake_kitty.notifications = fake_notif  # type: ignore[attr-defined]
    fake_kitty.utils = fake_utils  # type: ignore[attr-defined]
    fake_kitty.window = fake_win  # type: ignore[attr-defined]
    return {
        'kitty': fake_kitty,
        'kitty.boss': fake_boss,
        'kitty.constants': fake_constants,
        'kitty.fast_data_types': fake_fdt,
        'kitty.notifications': fake_notif,
        'kitty.utils': fake_utils,
        'kitty.window': fake_win,
    }


def _import_watcher() -> Any:
    extra = {k: v for k, v in _make_kitty_stub_modules().items() if k not in sys.modules}
    with mock.patch.dict(sys.modules, extra):
        from kitty_mux import watcher
        return watcher


class _FakeScreen:
    def __init__(self, *, alt: bool = True, lines: int = 40, columns: int = 120) -> None:
        self._alt = alt
        self.lines = lines
        self.columns = columns

    def is_using_alternate_linebuf(self) -> bool:
        return self._alt

    def is_main_linebuf(self) -> bool:
        return not self._alt


class _FakeAltWindow:
    def __init__(
        self,
        wid: int,
        *,
        alt: bool = True,
        text: str = '',
        is_focused: bool = False,
        cmdline: list[str] | None = None,
        rows: int = 40,
        cols: int = 120,
    ) -> None:
        self.id = wid
        self.destroyed = False
        self.child_is_launched = True
        self.is_focused = is_focused
        self.user_vars: dict[str, str] = {}
        self.screen = _FakeScreen(alt=alt, lines=rows, columns=cols)
        self.last_reported_pty_size = (rows, cols, cols * 10, rows * 20)
        self.child = types.SimpleNamespace(
            argv=list(cmdline or ['/usr/bin/python3', manifest.SHPOOL_SSH_SCRIPT, '--session=kmux_w1_p1', '--', 'local']),
            foreground_processes=[],
            cwd='/tmp',
            foreground_cwd='/tmp',
        )
        self._text = text
        self.resize_calls: list[tuple[int, int, int, int]] = []
        self.refresh_calls = 0

    def as_text(self, *, as_ansi: bool = False, add_history: bool = False) -> str:
        return self._text

    def resize_child(self, sz: tuple[int, int, int, int]) -> bool:
        self.resize_calls.append(tuple(sz))
        self.last_reported_pty_size = tuple(sz)
        return True

    def refresh(self) -> None:
        self.refresh_calls += 1


class _FakeBoss:
    def __init__(self, windows: list[_FakeAltWindow]) -> None:
        self.all_windows = list(windows)
        self.window_id_map = {w.id: w for w in windows}
        self.is_quitting = False


class TestAltScreenKernelNoiseRecovery(unittest.TestCase):
    def setUp(self) -> None:
        self._had_watcher = 'kitty_mux.watcher' in sys.modules
        self._had_kitty = 'kitty' in sys.modules
        self.watcher = _import_watcher()
        self.watcher._reset_alt_screen_heal_for_tests()

    def tearDown(self) -> None:
        self.watcher._reset_alt_screen_heal_for_tests()
        if not self._had_watcher and not self._had_kitty:
            sys.modules.pop('kitty_mux.watcher', None)
            pkg = sys.modules.get('kitty_mux')
            if pkg is not None and hasattr(pkg, 'watcher'):
                delattr(pkg, 'watcher')

    def test_bounce_triggers_on_nfs_tprintf_dedups_static_and_retriggers_after_clear_or_new_line(self) -> None:
        timers: list[tuple[Any, float]] = []

        def _fake_add_timer(cb: Any, delay: float, _rep: bool) -> int:
            timers.append((cb, delay))
            return len(timers)

        win = _FakeAltWindow(
            2,
            alt=True,
            text='ui header\nnfs server 127.0.0.1:/: not responding\nui footer',
            is_focused=True,
        )
        boss = _FakeBoss([win])

        with mock.patch.object(self.watcher, 'add_timer', side_effect=_fake_add_timer):
            # First detection bounces (rows-1, cols-1) and schedules restore
            healed = self.watcher._heal_window_alt_screen(boss, win, mono_now=100.0)
            self.assertTrue(healed)
            self.assertEqual(win.resize_calls, [(39, 119, 1200, 800)])
            self.assertEqual(len(timers), 1)
            # Fire restore timer -> restores exact original size
            timers.pop(0)[0](1)
            self.assertEqual(win.resize_calls, [(39, 119, 1200, 800), (40, 120, 1200, 800)])
            self.assertEqual(win.refresh_calls, 1)

            # Static unchanged text (e.g. real chat/editor content) must NOT loop!
            self.assertFalse(self.watcher._heal_window_alt_screen(boss, win, mono_now=110.0))
            self.assertEqual(len(win.resize_calls), 2)

            # Once app redraw clears the noise, state resets cleanly
            win._text = 'ui header\nclean content\nui footer'
            self.assertFalse(self.watcher._heal_window_alt_screen(boss, win, mono_now=112.0))

            # Subsequent "is alive again" kernel message triggers a fresh heal
            win._text = 'ui header\nnfs server 127.0.0.1:/: is alive again\nui footer'
            self.assertTrue(self.watcher._heal_window_alt_screen(boss, win, mono_now=115.0))
            timers.pop(0)[0](2)
            self.assertEqual(len(win.resize_calls), 4)

    def test_unfocused_bounce_retries_once_on_focus_if_noise_persisted(self) -> None:
        timers: list[tuple[Any, float]] = []

        def _fake_add_timer(cb: Any, delay: float, _rep: bool) -> int:
            timers.append((cb, delay))
            return len(timers)

        # Simulate process blocked in NFS syscall during unfocused bounce, then unblocked on focus
        win = _FakeAltWindow(
            5,
            alt=True,
            text='nfs server nas.example.local:/export: not responding',
            is_focused=False,
        )
        boss = _FakeBoss([win])

        with mock.patch.object(self.watcher, 'add_timer', side_effect=_fake_add_timer):
            self.assertTrue(self.watcher._heal_window_alt_screen(boss, win, from_focus=False, mono_now=200.0))
            timers.pop(0)[0](1)
            # Periodic tick while still unfocused must not loop
            self.assertFalse(self.watcher._heal_window_alt_screen(boss, win, from_focus=False, mono_now=204.0))

            # Focusing the tab allows ONE fresh retry bounce
            win.is_focused = True
            self.assertTrue(self.watcher._heal_window_alt_screen(boss, win, from_focus=True, mono_now=205.0))
            timers.pop(0)[0](2)
            # Focusing again without signature change must NOT bounce a third time
            self.assertFalse(self.watcher._heal_window_alt_screen(boss, win, from_focus=True, mono_now=210.0))
            self.assertEqual(len(win.resize_calls), 4)

    def test_main_screen_never_bounces_and_concurrent_real_resize_is_not_clobbered(self) -> None:
        timers: list[tuple[Any, float]] = []

        def _fake_add_timer(cb: Any, delay: float, _rep: bool) -> int:
            timers.append((cb, delay))
            return len(timers)

        main_win = _FakeAltWindow(7, alt=False, text='nfs server 127.0.0.1:/: not responding')
        alt_win = _FakeAltWindow(8, alt=True, text='nfs server 127.0.0.1:/: not responding')
        boss = _FakeBoss([main_win, alt_win])

        with mock.patch.object(self.watcher, 'add_timer', side_effect=_fake_add_timer):
            self.assertFalse(self.watcher._heal_window_alt_screen(boss, main_win, mono_now=300.0))
            self.assertEqual(main_win.resize_calls, [])

            self.assertTrue(self.watcher._heal_window_alt_screen(boss, alt_win, mono_now=300.0))
            self.assertEqual(alt_win.resize_calls, [(39, 119, 1200, 800)])
            # User genuinely resizes window during the 80ms bounce window
            alt_win.last_reported_pty_size = (50, 140, 1400, 1000)
            timers.pop(0)[0](1)
            # Restore timer MUST NOT overwrite the user's real (50, 140) size!
            self.assertEqual(alt_win.last_reported_pty_size, (50, 140, 1400, 1000))
            self.assertEqual(len(alt_win.resize_calls), 1)

    def test_system_sleep_wake_schedules_post_wake_redraw_for_local_alt_screens_only(self) -> None:
        timers: list[tuple[Any, float]] = []

        def _fake_add_timer(cb: Any, delay: float, _rep: bool) -> int:
            timers.append((cb, delay))
            return len(timers)

        local_alt = _FakeAltWindow(
            10, alt=True, text='clean local tui',
            cmdline=['/usr/bin/python3', manifest.SHPOOL_SSH_SCRIPT, '--session=kmux_w1_p1', '--', 'local'],
        )
        local_main = _FakeAltWindow(
            11, alt=False, text='$ ',
            cmdline=['/bin/zsh'],
        )
        remote_alt = _FakeAltWindow(
            12, alt=True, text='clean remote tui',
            cmdline=['/usr/bin/python3', manifest.MUX_ATTACH_SCRIPT, '--session=kmux_r1_p1', '--', 'devbox'],
        )
        boss = _FakeBoss([local_alt, local_main, remote_alt])

        with mock.patch.object(self.watcher, 'add_timer', side_effect=_fake_add_timer):
            # Baseline tick (no wake)
            self.watcher._detect_system_wake_and_heal_alt_screens(boss, wall_now=1000.0, mono_now=500.0)
            self.assertEqual(timers, [])
            # Normal 2s tick (no wake)
            self.watcher._detect_system_wake_and_heal_alt_screens(boss, wall_now=1002.0, mono_now=502.0)
            self.assertEqual(timers, [])
            # Laptop slept for 600s: wall jumped +602s while monotonic only advanced +2s
            self.watcher._detect_system_wake_and_heal_alt_screens(boss, wall_now=1604.0, mono_now=504.0)
            self.assertEqual(len(timers), 1)
            self.assertAlmostEqual(timers[0][1], self.watcher._POST_WAKE_REDRAW_DELAY_SECONDS)

            # Fire post-wake redraw callback -> bounces ONLY local_alt
            cb, _ = timers.pop(0)
            cb(1)
            self.assertEqual(local_alt.resize_calls, [(39, 119, 1200, 800)])
            self.assertEqual(local_main.resize_calls, [])
            self.assertEqual(remote_alt.resize_calls, [])
            # Fire restore timer
            self.assertEqual(len(timers), 1)
            timers.pop(0)[0](2)
            self.assertEqual(local_alt.resize_calls, [(39, 119, 1200, 800), (40, 120, 1200, 800)])

    def test_zmx_alt_screen_heals_after_simulated_kernel_tprintf_and_pty_bounce(self) -> None:
        zmx_bin = shutil.which('zmx') or ('/opt/homebrew/bin/zmx' if os.path.exists('/opt/homebrew/bin/zmx') else None)
        if not zmx_bin:
            self.skipTest('zmx not installed')

        tui_code = (
            'import fcntl, os, signal, struct, sys, termios, time\n'
            'def sz():\n'
            '    r, c, _, _ = struct.unpack("HHHH", fcntl.ioctl(1, termios.TIOCGWINSZ, b"\\x00"*8))\n'
            '    return (r, c)\n'
            'def draw(tag):\n'
            '    r, c = sz()\n'
            '    sys.stdout.write(f"\\x1b[H\\x1b[2JCLEAN_{tag}_{r}x{c}")\n'
            '    sys.stdout.flush()\n'
            'sys.stdout.write("\\x1b[?1049h")\n'
            'draw("INIT")\n'
            'with open(sys.argv[1] + ".tmp", "w", encoding="utf-8") as _f:\n'
            '    _f.write(os.ttyname(1))\n'
            'os.replace(sys.argv[1] + ".tmp", sys.argv[1])\n'
            'signal.signal(signal.SIGWINCH, lambda _s, _f: draw("HEALED"))\n'
            'for _ in range(120):\n'
            '    time.sleep(0.05)\n'
        )
        with tempfile.TemporaryDirectory(prefix='km-alt-heal-', dir='/tmp') as td:
            tty_file = os.path.join(td, 'slave_tty')
            sess = f'kmux_test_heal_{os.getpid()}'
            mfd, sfd = pty.openpty()
            fcntl.ioctl(mfd, termios.TIOCSWINSZ, struct.pack('HHHH', 24, 80, 0, 0))
            env = {k: v for k, v in os.environ.items() if not k.startswith('ZMX_')}

            def _preexec() -> None:
                os.setsid()
                fcntl.ioctl(sfd, termios.TIOCSCTTY, 0)

            proc = subprocess.Popen(
                [zmx_bin, 'attach', sess, sys.executable, '-c', tui_code, tty_file],
                stdin=sfd, stdout=sfd, stderr=sfd, preexec_fn=_preexec, env=env, close_fds=True,
            )
            os.close(sfd)
            try:
                deadline = time.monotonic() + 3.0
                while not os.path.exists(tty_file) and time.monotonic() < deadline:
                    if select.select([mfd], [], [], 0.05)[0]:
                        os.read(mfd, 4096)
                self.assertTrue(os.path.exists(tty_file), 'zmx inner TUI failed to start')
                with open(tty_file, encoding='utf-8') as f:
                    slave_tty = f.read().strip()
                time.sleep(0.15)
                while select.select([mfd], [], [], 0.05)[0]:
                    os.read(mfd, 4096)

                # Simulate kernel tprintf writing directly to zmx inner slave PTY
                with open(slave_tty, 'wb', buffering=0) as tf:
                    tf.write(b'nfs server 127.0.0.1:/: not responding\r\n')
                time.sleep(0.15)
                injected = b''
                while select.select([mfd], [], [], 0.05)[0]:
                    injected += os.read(mfd, 4096)
                self.assertIn(b'nfs server 127.0.0.1:/: not responding', injected)

                # Bounce 1-row/1-col on outer PTY -> forces zmx + inner TUI full alt-screen redraw
                fcntl.ioctl(mfd, termios.TIOCSWINSZ, struct.pack('HHHH', 23, 79, 0, 0))
                time.sleep(0.08)
                fcntl.ioctl(mfd, termios.TIOCSWINSZ, struct.pack('HHHH', 24, 80, 0, 0))
                time.sleep(0.2)
                healed = b''
                while select.select([mfd], [], [], 0.05)[0]:
                    healed += os.read(mfd, 4096)
                self.assertIn(b'CLEAN_HEALED_24x80', healed)
            finally:
                proc.terminate()
                proc.wait(timeout=2.0)
                os.close(mfd)
                subprocess.run([zmx_bin, 'kill', sess], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)


if __name__ == '__main__':
    unittest.main()
