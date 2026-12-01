"""Tests for zmx parser, json_store atomicity, mainthread dispatcher, and plugins reconnect (P0-8)."""

from __future__ import annotations

import os
import stat
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

_REPO_PARENT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
if _REPO_PARENT not in sys.path:
    sys.path.insert(0, _REPO_PARENT)

from kitty_mux import json_store
from kitty_mux import mainthread
from kitty_mux import plugins
from kitty_mux import zmx


class TestZmxHelpers(unittest.TestCase):
    def test_parse_zmx_list_kv_and_short(self) -> None:
        out = (
            'name=kmux_abc123_p1 clients=1 pid=4242\n'
            'name=s2 clients=0 pid=5555\n'
            'no sessions found\n'
        )
        self.assertEqual(
            zmx.parse_zmx_list(out),
            [('kmux_abc123_p1', 'attached'), ('s2', 'detached')],
        )
        det = zmx.parse_zmx_list_detailed(out)
        self.assertEqual(det['kmux_abc123_p1']['pid'], 4242)
        self.assertEqual(det['s2']['clients'], 0)

        short = 's1\ns2\n'
        self.assertEqual(zmx.parse_zmx_list(short), [('s1', 'detached'), ('s2', 'detached')])

    def test_pty_name_roundtrip_and_validation(self) -> None:
        name = zmx.make_pty_name('ab12cd', 7)
        self.assertEqual(name, 'kmux_ab12cd_p7')
        self.assertEqual(zmx.parse_pty_name(name), ('ab12cd', 7))
        self.assertIsNone(zmx.parse_pty_name('s1'))
        with self.assertRaises(ValueError):
            zmx.validate_session_name('-bad')
        with self.assertRaises(ValueError):
            zmx.validate_session_name('has space')


class TestJsonStore(unittest.TestCase):
    def test_atomic_write_and_read(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, 'sub', 'state.json')
            ok = json_store.atomic_write_json(path, {'k': [1, 2, 3]}, indent=2)
            self.assertTrue(ok)
            self.assertEqual(json_store.read_json(path), {'k': [1, 2, 3]})
            mode = stat.S_IMODE(os.stat(path).st_mode)
            self.assertEqual(mode, 0o600)
            # No leftover temp files
            self.assertEqual(os.listdir(os.path.dirname(path)), ['state.json'])

    def test_read_corrupt_or_missing_returns_default(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            missing = os.path.join(td, 'nope.json')
            self.assertEqual(json_store.read_json(missing, default=[]), [])
            corrupt = os.path.join(td, 'corrupt.json')
            with open(corrupt, 'w', encoding='utf-8') as f:
                f.write('{broken')
            self.assertEqual(json_store.read_json(corrupt, default={'a': 1}), {'a': 1})


class TestMainthreadAndPlugins(unittest.TestCase):
    def setUp(self) -> None:
        mainthread.reset_for_tests()

    def tearDown(self) -> None:
        mainthread.reset_for_tests()

    def test_run_async_executes_worker_off_main_and_callback_on_drain(self) -> None:
        worker_threads: list[threading.Thread] = []
        callback_threads: list[threading.Thread] = []
        results: list[tuple] = []
        finished = threading.Event()

        def worker() -> str:
            worker_threads.append(threading.current_thread())
            return 'ok-val'

        def on_done(res, err) -> None:
            callback_threads.append(threading.current_thread())
            results.append((res, err))
            finished.set()

        t = mainthread.run_async(worker, on_done, name='test-async')
        t.join(timeout=2.0)
        self.assertFalse(finished.is_set())
        drained = mainthread.drain()
        self.assertEqual(drained, 1)
        self.assertTrue(finished.is_set())
        self.assertIsNot(worker_threads[0], threading.main_thread())
        self.assertIs(callback_threads[0], threading.main_thread())
        self.assertEqual(results, [('ok-val', None)])
        self.assertEqual(mainthread.pending_count(), 0)

    def test_p0_8_trigger_reconnect_host_wakes_on_main_thread_even_after_reset_error(self) -> None:
        wake_threads: list[threading.Thread] = []
        reset_threads: list[threading.Thread] = []
        done_ev = threading.Event()

        def fake_reset(hosts, **kwargs):
            reset_threads.append(threading.current_thread())
            raise RuntimeError('simulated ssh failure')

        def fake_wake(boss, host):
            wake_threads.append(threading.current_thread())
            done_ev.set()
            return 1

        fake_boss = mock.Mock()
        with mock.patch.object(plugins, 'dispatch_lifecycle', return_value=False):
            with mock.patch('kitty_mux.telemetry.reset_ssh_control_masters', side_effect=fake_reset):
                with mock.patch.object(plugins, 'wake_host_panes', side_effect=fake_wake):
                    plugins.trigger_reconnect_host(fake_boss, 'devbox')
                    # Wait for background worker to enqueue callback
                    deadline = time.monotonic() + 2.0
                    while time.monotonic() < deadline and not wake_threads:
                        mainthread.drain()
                        time.sleep(0.01)

        self.assertTrue(done_ev.is_set())
        self.assertEqual(len(reset_threads), 1)
        self.assertIsNot(reset_threads[0], threading.main_thread())
        self.assertEqual(len(wake_threads), 1)
        self.assertIs(wake_threads[0], threading.main_thread())


if __name__ == '__main__':
    unittest.main()
