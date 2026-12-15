"""Tests for `kmux screenshot` (ctl_server GPU readback RPC, silent inactive-tab switch/restore, and kmux_ctl CLI)."""

from __future__ import annotations

import importlib
import io
import json
import os
import stat
import struct
import sys
import tempfile
import threading
import types
import unittest
from unittest import mock

_TESTS_DIR = os.path.dirname(os.path.realpath(__file__))
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)
import _bootstrap  # noqa: E402,F401

from kitty_mux import ctl_server
from kitty_mux import kmux_ctl
from kitty_mux import mainthread
from kitty_mux import registry


def _import_watcher() -> types.ModuleType:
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
    stubs = {
        'kitty': fake_kitty,
        'kitty.boss': fake_boss,
        'kitty.constants': fake_constants,
        'kitty.fast_data_types': fake_fdt,
        'kitty.notifications': fake_notif,
        'kitty.utils': fake_utils,
        'kitty.window': fake_win,
    }
    extra = {k: v for k, v in stubs.items() if k not in sys.modules}
    had_watcher = 'kitty_mux.watcher' in sys.modules
    with mock.patch.dict(sys.modules, extra):
        from kitty_mux import watcher as mux_watcher
    if extra and not had_watcher:
        sys.modules.pop('kitty_mux.watcher', None)
        pkg = sys.modules.get('kitty_mux')
        if pkg is not None and hasattr(pkg, 'watcher'):
            delattr(pkg, 'watcher')
    return mux_watcher


class _FakeTab:
    def __init__(self, tid: int, wins: list[object], *, os_window_id: int = 1) -> None:
        self.id = tid
        self.os_window_id = os_window_id
        self.windows = list(wins)
        self.active_window = wins[0] if wins else None
        self.relayout_calls = 0
        self.set_active_window_calls: list[tuple[int, object]] = []
        for w in self.windows:
            w.tabref = lambda _t=self: _t

    def relayout_borders(self) -> None:
        self.relayout_calls += 1

    def set_active_window(self, w: object, for_keep_focus: object = None) -> None:
        self.active_window = w
        self.set_active_window_calls.append((getattr(w, 'id', -1), for_keep_focus))


class _FakeTabManager:
    def __init__(self, os_window_id: int, tabs: list[_FakeTab], active_idx: int = 0) -> None:
        self.os_window_id = os_window_id
        self.tabs = list(tabs)
        self._active_tab_idx = active_idx
        self.active_tab_history: list[int] = []
        self.tab_bar_hidden = False
        self.tab_bar_should_be_visible = True
        self.silent_switches: list[tuple[int, bool]] = []
        self.normal_switches: list[int] = []
        self.update_tab_bar_calls = 0
        self.mark_dirty_calls = 0

    @property
    def active_tab(self) -> _FakeTab | None:
        if 0 <= self._active_tab_idx < len(self.tabs):
            return self.tabs[self._active_tab_idx]
        return None

    def _set_active_tab(self, idx: int, store_in_history: bool = True) -> None:
        self.silent_switches.append((idx, store_in_history))
        if store_in_history and self.active_tab is not None:
            self.active_tab_history.append(self.active_tab.id)
        self._active_tab_idx = idx

    def set_active_tab(self, tab: _FakeTab) -> bool:
        idx = self.tabs.index(tab)
        self.normal_switches.append(idx)
        if self.active_tab is not None and self.active_tab is not tab:
            self.active_tab_history.append(self.active_tab.id)
        self._active_tab_idx = idx
        return True

    def update_tab_bar_data(self) -> None:
        self.update_tab_bar_calls += 1

    def mark_tab_bar_dirty(self) -> None:
        self.mark_dirty_calls += 1


def _make_win(wid: int, *, os_window_id: int = 1, visible: bool = True) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        id=wid,
        os_window_id=os_window_id,
        destroyed=False,
        is_visible_in_layout=visible,
        user_vars={},
        created_in_session_name='',
    )


def _rgba_solid(width: int, height: int, rgba: tuple[int, int, int, int] = (20, 40, 60, 255)) -> bytes:
    return bytes(rgba) * (width * height)


class TestKmuxScreenshot(unittest.TestCase):
    def setUp(self) -> None:
        registry.reset_for_tests()
        mainthread.reset_for_tests()
        ctl_server.reset_for_tests()

    def tearDown(self) -> None:
        ctl_server.reset_for_tests()
        registry.reset_for_tests()
        mainthread.reset_for_tests()

    def _run_on_main_inline(self, boss: object, fn: object, timeout: float = 8.0) -> tuple[bool, object]:
        return (True, fn(boss))

    def test_validation_rejects_bad_params_and_implies_tab_for_tab_bar(self) -> None:
        p, err = ctl_server._validate_screenshot_request({'include_tab_bar': True})
        self.assertEqual(err, '')
        self.assertEqual(p['scope'], 'tab')
        self.assertTrue(p['include_tab_bar'])

        for bad in (
            {'scope': 'os_window'},
            {'max_width': 4},
            {'max_width': True},
            {'scale': 0.01},
            {'scale': float('nan')},
            {'timeout': -1},
            {'timeout': True},
        ):
            parsed, berr = ctl_server._validate_screenshot_request(bad)
            self.assertIsNone(parsed, msg=f'Expected rejection for {bad}')
            self.assertTrue(berr)

    def test_active_pane_tab_and_tab_bar_scaling_args(self) -> None:
        w1 = _make_win(10)
        w2 = _make_win(11)
        tab1 = _FakeTab(100, [w1, w2])
        tm = _FakeTabManager(1, [tab1], active_idx=0)
        registry.register_pane(10, host='devbox', session='kmux_w1_p1', ws_id='w1', ws_name='dev')
        registry.register_pane(11, host='devbox', session='kmux_w1_p2', ws_id='w1', ws_name='dev')

        thumb_calls: list[dict[str, object]] = []

        def fake_req_thumb(os_wid: int, cb: object, **kwargs: object) -> None:
            thumb_calls.append({'os_wid': os_wid, **kwargs})
            cb(os_wid, kwargs.get('window_id', 0), _rgba_solid(40, 30), 40, 30)

        boss = types.SimpleNamespace(
            all_tab_managers=[tm],
            os_window_map={1: tm},
            window_id_map={10: w1, 11: w2},
            active_window=w1,
            request_thumbnail=fake_req_thumb,
        )

        with mock.patch.object(ctl_server, '_run_on_main_thread', side_effect=self._run_on_main_inline):
            # 1. Default caller pane, full-res (no_scaling=True)
            r1 = ctl_server._handle_screenshot_conn(boss, 'devbox', {'caller_session': 'kmux_w1_p1'})
            self.assertTrue(r1['ok'])
            self.assertEqual(r1['scope'], 'pane')
            self.assertFalse(r1['include_tab_bar'])
            self.assertFalse(r1['was_inactive'])
            self.assertEqual(r1['width'], 40)
            self.assertEqual(r1['height'], 30)
            self.assertEqual(thumb_calls[-1], {'os_wid': 1, 'window_id': 10, 'include_tab_bar': False, 'no_scaling': True})

            # 2. Tab + tab bar + max_width preserves aspect ratio while Kitty still captures no_scaling=True
            r2 = ctl_server._handle_screenshot_conn(
                boss,
                'devbox',
                {'target': 'kmux_w1_p2', 'include_tab_bar': True, 'max_width': 20},
            )
            self.assertTrue(r2['ok'])
            self.assertEqual(r2['scope'], 'tab')
            self.assertTrue(r2['include_tab_bar'])
            self.assertEqual((r2['width'], r2['height']), (20, 15))
            self.assertEqual(
                thumb_calls[-1],
                {'os_wid': 1, 'window_id': 0, 'include_tab_bar': True, 'no_scaling': True},
            )

            # 3. Scale factor 0.5 preserves exact 4:3 aspect ratio
            r3 = ctl_server._handle_screenshot_conn(
                boss,
                'devbox',
                {'target': 'kmux_w1_p1', 'scale': 0.5},
            )
            self.assertTrue(r3['ok'])
            self.assertEqual((r3['width'], r3['height']), (20, 15))
            self.assertEqual(
                thumb_calls[-1],
                {'os_wid': 1, 'window_id': 10, 'include_tab_bar': False, 'no_scaling': True},
            )

    def test_inactive_tab_silent_switch_suppresses_focus_watcher_and_restores(self) -> None:
        w_active = _make_win(10)
        w_inactive = _make_win(20)
        tab_active = _FakeTab(100, [w_active])
        tab_inactive = _FakeTab(200, [w_inactive])
        tm = _FakeTabManager(1, [tab_active, tab_inactive], active_idx=0)
        registry.register_pane(10, host='devbox', session='kmux_w1_p1', ws_id='w1', ws_name='dev')
        registry.register_pane(20, host='devbox', session='kmux_w1_p2', ws_id='w1', ws_name='dev')

        mux_watcher = _import_watcher()
        state_at_capture: dict[str, object] = {}

        def fake_req_thumb(os_wid: int, cb: object, **kwargs: object) -> None:
            state_at_capture['active_tab_id'] = tm.active_tab.id
            state_at_capture['is_switching'] = ctl_server.is_screenshot_switching()
            # Simulate Kitty firing watcher.on_focus_change during the transient switch
            with mock.patch.object(mux_watcher.telemetry, 'clear_tab_alerts') as clear_mock:
                mux_watcher.on_focus_change(boss, w_inactive, {'focused': True})
                state_at_capture['clear_alerts_called'] = clear_mock.called
            cb(os_wid, kwargs.get('window_id', 0), _rgba_solid(4, 4), 4, 4)

        boss = types.SimpleNamespace(
            all_tab_managers=[tm],
            os_window_map={1: tm},
            window_id_map={10: w_active, 20: w_inactive},
            active_window=w_active,
            request_thumbnail=fake_req_thumb,
        )

        with mock.patch.object(ctl_server, '_run_on_main_thread', side_effect=self._run_on_main_inline), \
             mock.patch.object(ctl_server.shpool_state, 'sync_tab_bar_filter') as sync_filter_mock:
            res = ctl_server._handle_screenshot_conn(
                boss,
                'devbox',
                {'target': 'kmux_w1_p2', 'include_tab_bar': True},
            )
        self.assertTrue(res['ok'])
        self.assertTrue(res['was_inactive'])
        self.assertEqual(state_at_capture['active_tab_id'], 200)
        self.assertTrue(state_at_capture['is_switching'])
        self.assertFalse(state_at_capture['clear_alerts_called'])
        # Restored back to original active tab silently without polluting active_tab_history
        self.assertEqual(tm.active_tab.id, 100)
        self.assertEqual(tm.active_tab_history, [])
        self.assertEqual(tm.normal_switches, [])
        self.assertEqual(tm.silent_switches, [(1, False), (0, False)])
        self.assertGreaterEqual(tm.update_tab_bar_calls, 2)
        self.assertGreaterEqual(sync_filter_mock.call_count, 2)
        self.assertFalse(ctl_server.is_screenshot_switching())

    def test_inactive_tab_with_focus_flag_keeps_target_focused(self) -> None:
        w1 = _make_win(10)
        w2 = _make_win(20)
        tab1 = _FakeTab(100, [w1])
        tab2 = _FakeTab(200, [w2])
        tm = _FakeTabManager(1, [tab1, tab2], active_idx=0)
        registry.register_pane(10, host='devbox', session='kmux_w1_p1', ws_id='w1', ws_name='dev')
        registry.register_pane(20, host='devbox', session='kmux_w1_p2', ws_id='w1', ws_name='dev')

        boss = types.SimpleNamespace(
            all_tab_managers=[tm],
            os_window_map={1: tm},
            window_id_map={10: w1, 20: w2},
            active_window=w1,
            request_thumbnail=lambda ow, cb, **kw: cb(ow, kw.get('window_id', 0), _rgba_solid(4, 4), 4, 4),
        )

        with mock.patch.object(ctl_server, '_run_on_main_thread', side_effect=self._run_on_main_inline), \
             mock.patch.object(ctl_server.shpool_state, 'sync_tab_bar_filter'):
            res = ctl_server._handle_screenshot_conn(
                boss,
                'devbox',
                {'target': 'kmux_w1_p2', 'focus': True},
            )
        self.assertTrue(res['ok'])
        self.assertTrue(res['was_inactive'])
        self.assertEqual(tm.active_tab.id, 200)
        self.assertEqual(tm.normal_switches, [1])
        self.assertFalse(ctl_server.is_screenshot_switching())

    def test_hidden_pane_in_stack_layout_switches_and_restores_active_window(self) -> None:
        w1 = _make_win(10, visible=True)
        w2 = _make_win(11, visible=False)
        tab1 = _FakeTab(100, [w1, w2])
        tm = _FakeTabManager(1, [tab1], active_idx=0)
        registry.register_pane(10, host='devbox', session='kmux_w1_p1', ws_id='w1', ws_name='dev')
        registry.register_pane(11, host='devbox', session='kmux_w1_p2', ws_id='w1', ws_name='dev')

        active_during_shot: list[int] = []

        def fake_req_thumb(os_wid: int, cb: object, **kwargs: object) -> None:
            active_during_shot.append(tab1.active_window.id)
            cb(os_wid, kwargs.get('window_id', 0), _rgba_solid(4, 4), 4, 4)

        boss = types.SimpleNamespace(
            all_tab_managers=[tm],
            os_window_map={1: tm},
            window_id_map={10: w1, 11: w2},
            active_window=w1,
            request_thumbnail=fake_req_thumb,
        )

        with mock.patch.object(ctl_server, '_run_on_main_thread', side_effect=self._run_on_main_inline):
            res = ctl_server._handle_screenshot_conn(boss, 'devbox', {'target': 'kmux_w1_p2'})
        self.assertTrue(res['ok'])
        self.assertTrue(res['was_inactive'])
        self.assertEqual(active_during_shot, [11])
        self.assertEqual(tab1.active_window.id, 10)
        self.assertFalse(ctl_server.is_screenshot_switching())

    def test_timeout_restores_previous_tab_and_clears_guard(self) -> None:
        w1 = _make_win(10)
        w2 = _make_win(20)
        tab1 = _FakeTab(100, [w1])
        tab2 = _FakeTab(200, [w2])
        tm = _FakeTabManager(1, [tab1, tab2], active_idx=0)
        registry.register_pane(10, host='devbox', session='kmux_w1_p1', ws_id='w1', ws_name='dev')
        registry.register_pane(20, host='devbox', session='kmux_w1_p2', ws_id='w1', ws_name='dev')

        # Never invoke callback -> forces timeout path
        boss = types.SimpleNamespace(
            all_tab_managers=[tm],
            os_window_map={1: tm},
            window_id_map={10: w1, 20: w2},
            active_window=w1,
            request_thumbnail=lambda ow, cb, **kw: None,
        )

        with mock.patch.object(ctl_server, '_run_on_main_thread', side_effect=self._run_on_main_inline), \
             mock.patch.object(ctl_server.shpool_state, 'sync_tab_bar_filter'), \
             mock.patch.object(ctl_server, '_validate_screenshot_request', return_value=({
                 'target': 'kmux_w1_p2',
                 'scope': 'pane',
                 'include_tab_bar': False,
                 'focus': False,
                 'max_width': None,
                 'scale': None,
                 'timeout': 0.05,
             }, '')):
            res = ctl_server._handle_screenshot_conn(boss, 'devbox', {'target': 'kmux_w1_p2'})

        self.assertFalse(res['ok'])
        self.assertIn('timed out', res['error'])
        self.assertEqual(tm.active_tab.id, 100)
        self.assertFalse(ctl_server.is_screenshot_switching())

    def test_host_scoping_blocks_other_host_and_mixed_host_tab(self) -> None:
        w_remote = _make_win(10)
        w_local = _make_win(11)
        w_other = _make_win(12)
        tab_mixed = _FakeTab(100, [w_remote, w_local])
        tab_other = _FakeTab(200, [w_other])
        tm = _FakeTabManager(1, [tab_mixed, tab_other], active_idx=0)
        registry.register_pane(10, host='devbox', session='kmux_w1_p1', ws_id='w1', ws_name='dev')
        registry.register_pane(12, host='otherbox', session='kmux_w2_p1', ws_id='w2', ws_name='other')

        boss = types.SimpleNamespace(
            all_tab_managers=[tm],
            os_window_map={1: tm},
            window_id_map={10: w_remote, 11: w_local, 12: w_other},
            active_window=w_remote,
            request_thumbnail=lambda ow, cb, **kw: cb(ow, kw.get('window_id', 0), _rgba_solid(4, 4), 4, 4),
        )

        with mock.patch.object(ctl_server, '_run_on_main_thread', side_effect=self._run_on_main_inline):
            # Targeting another host's pane fails
            r_other = ctl_server._handle_screenshot_conn(boss, 'devbox', {'target': 'kmux_w2_p1'})
            self.assertFalse(r_other['ok'])
            self.assertIn('not found on host devbox', r_other['error'])

            # Capturing a mixed-host tab from remote fails
            r_mixed_tab = ctl_server._handle_screenshot_conn(boss, 'devbox', {'target': 'kmux_w1_p1', 'scope': 'tab'})
            self.assertFalse(r_mixed_tab['ok'])
            self.assertIn('mixed-host tab', r_mixed_tab['error'])

            # Single pane on devbox inside mixed tab still works
            r_pane = ctl_server._handle_screenshot_conn(boss, 'devbox', {'target': 'kmux_w1_p1'})
            self.assertTrue(r_pane['ok'])

    def test_e2e_socket_cli_temp_file_out_stdout_json_and_large_png(self) -> None:
        w1 = _make_win(10)
        tab1 = _FakeTab(100, [w1])
        tm = _FakeTabManager(1, [tab1], active_idx=0)
        registry.register_pane(10, host='devbox', session='kmux_w1_p1', ws_id='w1', ws_name='dev')

        # Build a non-compressible random-ish RGBA image whose PNG exceeds 1 MB (> _DEFAULT_RPC_MAX_RESPONSE_BYTES)
        large_w, large_h = 640, 520
        large_rgba = os.urandom(large_w * large_h * 4)

        def fake_req_thumb(os_wid: int, cb: object, **kwargs: object) -> None:
            if kwargs.get('max_width') == 100:
                cb(os_wid, kwargs.get('window_id', 0), _rgba_solid(16, 12), 16, 12)
            else:
                cb(os_wid, kwargs.get('window_id', 0), large_rgba, large_w, large_h)

        boss = types.SimpleNamespace(
            all_tab_managers=[tm],
            os_window_map={1: tm},
            window_id_map={10: w1},
            active_window=w1,
            request_thumbnail=fake_req_thumb,
        )
        ctl_server._STORE.boss_ref[0] = boss

        with tempfile.TemporaryDirectory() as td:
            sock_path = os.path.join(td, 'kmux-ctl-test.sock')
            srv = ctl_server._HostCtlServer('devbox', sock_path)
            self.assertTrue(srv.start())
            try:
                with mock.patch.object(ctl_server, '_run_on_main_thread', side_effect=self._run_on_main_inline), \
                     mock.patch.dict(os.environ, {'KMUX_CTL_SOCK': sock_path, 'ZMX_SESSION': 'kmux_w1_p1'}):
                    # 1. Large (>1MB) screenshot saved to explicit -o path
                    out_file = os.path.join(td, 'nested', 'large.png')
                    buf_out = io.StringIO()
                    with mock.patch.object(sys, 'stdout', buf_out):
                        rc = kmux_ctl.main(['screenshot', '-o', out_file])
                    self.assertEqual(rc, 0)
                    self.assertEqual(buf_out.getvalue().strip(), os.path.abspath(out_file))
                    with open(out_file, 'rb') as f:
                        png = f.read()
                    self.assertGreater(len(png), 1048576)
                    self.assertTrue(png.startswith(b'\x89PNG\r\n\x1a\n'))
                    pw, ph = struct.unpack('>II', png[16:24])
                    self.assertEqual((pw, ph), (large_w, large_h))
                    self.assertEqual(stat.S_IMODE(os.stat(out_file).st_mode), 0o600)

                    # 2. Omitted -o with --json saves 0600 temp file and omits png_b64 from stdout JSON
                    buf_json = io.StringIO()
                    with mock.patch.object(sys, 'stdout', buf_json):
                        rc2 = kmux_ctl.main(['screenshot', '--tab-bar', '--max-width', '100', '--json'])
                    self.assertEqual(rc2, 0)
                    meta = json.loads(buf_json.getvalue())
                    self.assertTrue(meta['ok'])
                    self.assertEqual(meta['scope'], 'tab')
                    self.assertTrue(meta['include_tab_bar'])
                    self.assertNotIn('png_b64', meta)
                    self.assertTrue(os.path.isfile(meta['path']))
                    self.assertEqual(stat.S_IMODE(os.stat(meta['path']).st_mode), 0o600)
                    os.unlink(meta['path'])

                    # 3. -o - writes raw PNG to stdout.buffer
                    raw_buf = io.BytesIO()
                    fake_stdout = types.SimpleNamespace(buffer=raw_buf)
                    with mock.patch.object(sys, 'stdout', fake_stdout):
                        rc3 = kmux_ctl.main(['screenshot', '--max-width', '100', '-o', '-'])
                    self.assertEqual(rc3, 0)
                    self.assertTrue(raw_buf.getvalue().startswith(b'\x89PNG\r\n\x1a\n'))

                    # 4. -o - --json is rejected cleanly
                    err_buf = io.StringIO()
                    with mock.patch.object(sys, 'stderr', err_buf):
                        rc4 = kmux_ctl.main(['screenshot', '-o', '-', '--json'])
                    self.assertEqual(rc4, 2)
                    self.assertIn('--out -', err_buf.getvalue())
            finally:
                srv.stop()

    def test_store_migration_preserves_screenshot_fields_across_reload(self) -> None:
        old_store = types.SimpleNamespace(
            lock=threading.Lock(),
            servers={},
            waiters={},
            boss_ref=[None],
            conn_sem=threading.BoundedSemaphore(4),
        )
        migrated = ctl_server._migrate_store(old_store)
        self.assertTrue(hasattr(migrated, 'screenshot_lock'))
        self.assertEqual(migrated.screenshot_switch_depth, 0)

        prev_lock = ctl_server._STORE.screenshot_lock
        importlib.reload(ctl_server)
        self.assertIs(ctl_server._STORE.screenshot_lock, prev_lock)


if __name__ == '__main__':
    unittest.main()
