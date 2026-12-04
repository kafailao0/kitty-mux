"""Unit tests for parent-Kitty exit watchdog and orphaned quick-access panel reaping."""

from __future__ import annotations

import json
import os
import signal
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
import _bootstrap  # noqa: E402,F401

from kitty_mux import hotkeys_panel
from kitty_mux import kmux
from kitty_mux import panel_proto
from kitty_mux import paths


def _start_mock_rc_server(sock_path: str) -> tuple[socket.socket, list[dict[str, Any]], threading.Event, threading.Thread]:
    """Bind a tiny Unix socket server that records Kitty RC frames and replies ok."""
    received: list[dict[str, Any]] = []
    stop_ev = threading.Event()
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(sock_path)
    srv.listen(8)
    srv.settimeout(0.05)

    def _serve() -> None:
        while not stop_ev.is_set():
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with conn:
                conn.settimeout(0.2)
                data = b''
                try:
                    while b'\x1b\\' not in data:
                        chunk = conn.recv(4096)
                        if not chunk:
                            break
                        data += chunk
                except OSError:
                    pass
                start = data.find(b'@kitty-cmd')
                end = data.find(b'\x1b\\', start) if start != -1 else -1
                if start != -1 and end != -1:
                    try:
                        req = json.loads(data[start + len(b'@kitty-cmd') : end].decode('utf-8'))
                        received.append(req)
                        if not req.get('no_response'):
                            resp = b'\x1bP@kitty-cmd{"ok":true}\x1b\\'
                            conn.sendall(resp)
                    except Exception:
                        pass

    t = threading.Thread(target=_serve, name='test-mock-rc-srv', daemon=True)
    t.start()
    return srv, received, stop_ev, t


class TestPanelOrphanReap(unittest.TestCase):
    def test_infer_parent_kitty_pid(self) -> None:
        self.assertEqual(panel_proto.infer_parent_kitty_pid(4242, '/tmp/sp-panel-999.pid', ''), 4242)
        self.assertEqual(panel_proto.infer_parent_kitty_pid(0, '/tmp/sp-panel-12345.pid', ''), 12345)
        self.assertEqual(panel_proto.infer_parent_kitty_pid(0, '', '/tmp/hotkeys-panel-rc-67890.sock'), 67890)
        self.assertEqual(panel_proto.infer_parent_kitty_pid(0, '/tmp/no-pid.txt', ''), 0)

    def test_parent_exit_watchdog_fires_promptly_on_process_exit(self) -> None:
        proc = subprocess.Popen(['/bin/sleep', '0.15'])
        fired = threading.Event()
        t0 = time.monotonic()
        wd = panel_proto.start_parent_exit_watchdog(proc.pid, fired.set, poll_interval=0.05)
        try:
            self.assertTrue(wd.active)
            self.assertTrue(fired.wait(timeout=2.0), 'watchdog did not fire after child exited')
            self.assertLess(time.monotonic() - t0, 1.8)
        finally:
            wd.stop()
            proc.wait(timeout=2.0)

    def test_parent_exit_watchdog_already_dead_pid_fires_immediately(self) -> None:
        fired = threading.Event()
        wd = panel_proto.start_parent_exit_watchdog(99999999, fired.set, poll_interval=0.05)
        try:
            self.assertTrue(fired.wait(timeout=1.0))
        finally:
            wd.stop()

    def test_parent_exit_watchdog_stop_prevents_callback(self) -> None:
        proc = subprocess.Popen(['/bin/sleep', '2'])
        fired = threading.Event()
        wd = panel_proto.start_parent_exit_watchdog(proc.pid, fired.set, poll_interval=0.05)
        try:
            time.sleep(0.05)
            wd.stop()
            proc.terminate()
            proc.wait(timeout=2.0)
            time.sleep(0.08)
            self.assertFalse(fired.is_set())
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=2.0)

    def test_parent_exit_watchdog_polling_fallback_and_kitty_sock_guard(self) -> None:
        proc = subprocess.Popen(['/bin/sleep', '3'])
        fired = threading.Event()
        with tempfile.TemporaryDirectory(prefix='kp-', dir='/tmp') as td:
            fake_sock = os.path.join(td, f'kitty-{proc.pid}')
            with open(fake_sock, 'w', encoding='utf-8') as f:
                f.write('')
            with mock.patch.object(panel_proto.ParentExitWatchdog, '_run_kqueue', return_value=False):
                wd = panel_proto.start_parent_exit_watchdog(
                    proc.pid,
                    fired.set,
                    kitty_sock=f'unix:{fake_sock}',
                    poll_interval=0.05,
                )
                try:
                    time.sleep(0.08)
                    self.assertFalse(fired.is_set())
                    # Removing the Kitty listen socket triggers exit even if PID were recycled
                    os.unlink(fake_sock)
                    self.assertTrue(fired.wait(timeout=1.0))
                finally:
                    wd.stop()
                    proc.terminate()
                    proc.wait(timeout=2.0)

    def test_reap_orphaned_panels_state_dir_respects_live_and_reaps_dead(self) -> None:
        live_proc = subprocess.Popen(['/bin/sleep', '5'])
        dead_kpid = 99999998
        live_kpid = live_proc.pid
        with tempfile.TemporaryDirectory(prefix='kp-', dir='/tmp') as td:
            with mock.patch.dict(os.environ, {'KITTY_MUX_STATE_DIR': td}), \
                 mock.patch.object(panel_proto.sys, 'platform', 'darwin'):
                dead_paths = paths.panel_paths('sp', dead_kpid)
                live_paths = paths.panel_paths('sp', live_kpid)
                hk_dead_paths = paths.panel_paths('hotkeys', dead_kpid)

                # Create a live mock RC socket for dead_kpid (no pid_file needed to prove RC-only reap!)
                srv_dead, dead_reqs, stop_dead, th_dead = _start_mock_rc_server(dead_paths['rc_sock'])
                srv_live, live_reqs, stop_live, th_live = _start_mock_rc_server(live_paths['rc_sock'])
                try:
                    for p in (dead_paths['visible'], dead_paths['host'], dead_paths['tabs'], hk_dead_paths['host']):
                        with open(p, 'w', encoding='utf-8') as f:
                            f.write('stale')
                    with open(live_paths['pid'], 'w', encoding='utf-8') as f:
                        f.write('55555')
                    with open(live_paths['host'], 'w', encoding='utf-8') as f:
                        f.write('__TABS__')

                    with mock.patch.object(panel_proto.os, 'kill', wraps=os.kill) as m_kill:
                        summary = panel_proto.reap_orphaned_panels(
                            current_kitty_pid=os.getpid(),
                            scan_processes=False,
                        )
                        # Must NEVER blindly send SIGTERM/SIGKILL when only rc_sock was present
                        self.assertEqual([c for c in m_kill.call_args_list if c.args[1] != 0], [])

                    self.assertGreaterEqual(summary['reaped_panels'], 1)
                    self.assertGreaterEqual(summary['removed_files'], 4)
                    self.assertTrue(any(r.get('cmd') == 'close-window' for r in dead_reqs))
                    self.assertEqual(live_reqs, [])
                    for p in dead_paths.values():
                        self.assertFalse(os.path.exists(p), f'expected stale file removed: {p}')
                    self.assertFalse(os.path.exists(hk_dead_paths['host']))
                    self.assertTrue(os.path.exists(live_paths['pid']))
                    self.assertTrue(os.path.exists(live_paths['host']))
                    self.assertTrue(os.path.exists(live_paths['rc_sock']))
                finally:
                    stop_dead.set()
                    stop_live.set()
                    srv_dead.close()
                    srv_live.close()
                    th_dead.join(timeout=1.0)
                    th_live.join(timeout=1.0)
                    live_proc.terminate()
                    live_proc.wait(timeout=2.0)

    def test_reap_orphaned_panels_process_scan_safety(self) -> None:
        my_pid = os.getpid()
        dead_owner = 99999997
        orphan_panel_pid = 88888881
        live_panel_pid = 88888882
        unrelated_panel_pid = 88888883

        with tempfile.TemporaryDirectory(prefix='kp-', dir='/tmp') as td:
            orphan_sock = os.path.join(td, f'sp-panel-rc-{dead_owner}.sock')
            srv, reqs, stop_ev, th = _start_mock_rc_server(orphan_sock)
            try:
                fake_procs = [
                    (
                        orphan_panel_pid,
                        f'/Applications/kitty.app/Contents/kitty-quick-access.app/Contents/MacOS/kitty-quick-access '
                        f'+kitten panel --single-instance=true --instance-group=kitty-sp-panel-{dead_owner} '
                        f'--listen-on=unix:{orphan_sock} /usr/bin/python3 kmux.py',
                    ),
                    (
                        live_panel_pid,
                        f'/Applications/kitty.app/Contents/kitty-quick-access.app/Contents/MacOS/kitty-quick-access '
                        f'+kitten panel --single-instance=true --instance-group=kitty-sp-panel-{my_pid} '
                        f'/usr/bin/python3 kmux.py',
                    ),
                    (
                        unrelated_panel_pid,
                        f'/Applications/kitty.app/Contents/kitty-quick-access.app/Contents/MacOS/kitty-quick-access '
                        f'+kitten panel --single-instance=true --instance-group=third-party-panel-{dead_owner} '
                        f'/usr/bin/python3 other.py',
                    ),
                ]
                killed: list[tuple[int, int]] = []
                dead_pids: set[int] = {dead_owner}

                def _fake_pid_is_dead(pid: int) -> bool:
                    return pid in dead_pids

                def _fake_kill(pid: int, sig: int) -> None:
                    killed.append((pid, int(sig)))
                    if sig == signal.SIGTERM:
                        dead_pids.add(pid)

                with mock.patch.dict(os.environ, {'KITTY_MUX_STATE_DIR': os.path.join(td, 'empty-state')}), \
                     mock.patch.object(panel_proto, '_list_user_processes', return_value=fake_procs), \
                     mock.patch.object(panel_proto.paths, '_pid_is_dead', side_effect=_fake_pid_is_dead), \
                     mock.patch.object(panel_proto.os, 'kill', side_effect=_fake_kill):
                    summary = panel_proto.reap_orphaned_panels(
                        current_kitty_pid=my_pid,
                        scan_processes=True,
                    )

                self.assertEqual(summary['reaped_panels'], 1)
                self.assertTrue(any(r.get('cmd') == 'close-window' for r in reqs))
                self.assertEqual(killed, [(orphan_panel_pid, int(signal.SIGTERM))])
                self.assertFalse(os.path.exists(orphan_sock))
            finally:
                stop_ev.set()
                srv.close()
                th.join(timeout=1.0)

    def test_kmux_controller_exits_and_closes_self_rc_when_parent_dies(self) -> None:
        with tempfile.TemporaryDirectory(prefix='kp-', dir='/tmp') as td:
            pid_f = os.path.join(td, 'sp-panel-99999996.pid')
            vis_f = os.path.join(td, 'sp-panel-visible-99999996')
            host_f = os.path.join(td, 'sp-panel-host-99999996')
            tabs_f = os.path.join(td, 'sp-panel-tabs-99999996.json')
            rc_s = os.path.join(td, 'sp-panel-rc-99999996.sock')
            for p, txt in ((vis_f, '1:tabs'), (host_f, '__TABS__'), (tabs_f, '[]')):
                with open(p, 'w', encoding='utf-8') as f:
                    f.write(txt)

            ctrl = kmux._TuiController(
                parent_kitty_pid=0,  # verify inferred from pid_file
                pid_file=pid_f,
                visible_flag=vis_f,
                rc_sock=rc_s,
                host_file=host_f,
                tabs_file=tabs_f,
            )
            self.assertEqual(ctrl.parent_kitty_pid, 99999996)

            class _NoopRawTerminal:
                def __init__(self, **_kw: Any) -> None:
                    pass

                def __enter__(self) -> '_NoopRawTerminal':
                    return self

                def __exit__(self, *_a: Any) -> None:
                    pass

            with mock.patch.object(kmux.tui_term, 'RawTerminal', _NoopRawTerminal), \
                 mock.patch.object(kmux.tui_term, 'install_panel_signals', return_value={}), \
                 mock.patch.object(kmux.tui_term, 'restore_panel_signals'), \
                 mock.patch.object(kmux.sys.stdin, 'isatty', return_value=True), \
                 mock.patch.object(kmux.sys.stdout, 'isatty', return_value=True), \
                 mock.patch.object(kmux.sys.stdin, 'fileno', return_value=0), \
                 mock.patch.object(kmux.os, 'write'), \
                 mock.patch.object(kmux, '_activate_macos_pid') as m_act, \
                 mock.patch.object(kmux.panel_proto, 'close_self_panel_rc') as m_close_rc:
                # Parent 99999996 is already dead -> watchdog wakes & terminates run() immediately!
                ctrl.run()

            self.assertTrue(ctrl.parent_dead)
            m_act.assert_not_called()
            m_close_rc.assert_called_once()
            self.assertEqual(m_close_rc.call_args[0][0], rc_s)
            self.assertFalse(os.path.exists(pid_f))

    def test_hotkeys_panel_exits_and_closes_self_rc_when_parent_dies(self) -> None:
        with tempfile.TemporaryDirectory(prefix='kp-', dir='/tmp') as td:
            pid_f = os.path.join(td, 'hotkeys-panel-99999995.pid')
            vis_f = os.path.join(td, 'hotkeys-panel-visible-99999995')
            rc_s = os.path.join(td, 'hotkeys-panel-rc-99999995.sock')
            with open(vis_f, 'w', encoding='utf-8') as f:
                f.write('1')

            class _NoopRawTerminal:
                def __init__(self, **_kw: Any) -> None:
                    pass

                def __enter__(self) -> '_NoopRawTerminal':
                    return self

                def __exit__(self, *_a: Any) -> None:
                    pass

            with mock.patch.object(hotkeys_panel.tui_term, 'RawTerminal', _NoopRawTerminal), \
                 mock.patch.object(hotkeys_panel.tui_term, 'install_panel_signals', return_value={}), \
                 mock.patch.object(hotkeys_panel.tui_term, 'restore_panel_signals'), \
                 mock.patch.object(hotkeys_panel.sys.stdin, 'fileno', return_value=0), \
                 mock.patch.object(hotkeys_panel.os, 'write'), \
                 mock.patch.object(hotkeys_panel, 'parse_kitty_hotkeys', return_value={}), \
                 mock.patch.object(hotkeys_panel.panel_proto, 'close_self_panel_rc') as m_close_rc:
                rc = hotkeys_panel.run_panel(
                    conf_path=os.path.join(td, 'empty.conf'),
                    pid_file=pid_f,
                    rc_sock=rc_s,
                    visible_flag=vis_f,
                    parent_pid=0,  # inferred from pid_file
                )

            self.assertEqual(rc, 0)
            m_close_rc.assert_called_once_with(rc_s, extra_files=[vis_f])
            self.assertFalse(os.path.exists(pid_f))

    def test_popup_conf_enables_close_on_child_death_and_macos_quit(self) -> None:
        conf_p = os.path.join(os.path.dirname(_TESTS_DIR), 'popup.conf')
        with open(conf_p, encoding='utf-8') as f:
            txt = f.read()
        self.assertIn('close_on_child_death yes', txt)
        self.assertIn('macos_quit_when_last_window_closed yes', txt)


if __name__ == '__main__':
    unittest.main()
