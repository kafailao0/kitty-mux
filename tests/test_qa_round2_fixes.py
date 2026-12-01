"""Regression tests for Round 2 live QA findings (R2 #1-#3)."""

from __future__ import annotations

import importlib
import os
import sys
import tempfile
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
from kitty_mux import kmux_ctl
from kitty_mux import mainthread
from kitty_mux import mux as shpool_mux
from kitty_mux import registry
from kitty_mux import state as shpool_state
from kitty_mux import ws_sync


def _make_kitty_stub_modules() -> dict[str, types.ModuleType]:
    """Build minimal `kitty.*` stubs so `session_prefill` tests also run under System Python 3.9."""
    fake_kitty = types.ModuleType('kitty')
    fake_kitty.__path__ = []
    fake_boss = types.ModuleType('kitty.boss')
    fake_boss.Boss = object
    fake_fdt = types.ModuleType('kitty.fast_data_types')
    fake_fdt.add_timer = lambda _cb, _intv, _rep: 1
    fake_fdt.remove_timer = lambda _tid: None
    fake_fdt.get_options = lambda: types.SimpleNamespace()
    fake_fdt.focus_os_window = lambda _ow: None
    fake_notif = types.ModuleType('kitty.notifications')
    fake_notif.OnlyWhen = types.SimpleNamespace(always='always')
    fake_utils = types.ModuleType('kitty.utils')
    fake_utils.log_error = lambda _m: None
    fake_utils.resolved_shell = lambda _o: ['/bin/sh']
    fake_win = types.ModuleType('kitty.window')
    fake_win.Window = object
    fake_kitty.boss = fake_boss
    fake_kitty.fast_data_types = fake_fdt
    fake_kitty.notifications = fake_notif
    fake_kitty.utils = fake_utils
    fake_kitty.window = fake_win
    return {
        'kitty': fake_kitty,
        'kitty.boss': fake_boss,
        'kitty.fast_data_types': fake_fdt,
        'kitty.notifications': fake_notif,
        'kitty.utils': fake_utils,
        'kitty.window': fake_win,
    }


class TestQARound2Fixes(unittest.TestCase):
    def setUp(self) -> None:
        registry.reset_for_tests()
        mainthread.reset_for_tests()
        ctl_server.reset_for_tests()
        ws_sync.reset_for_tests()

    def tearDown(self) -> None:
        ctl_server.reset_for_tests()
        ws_sync.reset_for_tests()
        registry.reset_for_tests()
        mainthread.reset_for_tests()

    # --- R2 #1: session_prefill timer pool leak & reload state preservation ---

    def test_r2_1_session_prefill_single_debounce_timer_workspace_skip_and_reload(self) -> None:
        extra_mods = {} if 'kitty.fast_data_types' in sys.modules else _make_kitty_stub_modules()
        with mock.patch.dict(sys.modules, extra_mods):
            import kitty_mux.actions_admin as actions_admin
            import kitty_mux.session_prefill as sp

            self.assertIn('kitty_mux.session_prefill', actions_admin.RELOAD_MODULES)

            timers: dict[int, object] = {}
            next_tid = [100]
            peak_timers = [0]

            def fake_add(cb, _intv, _rep):
                tid = next_tid[0]
                next_tid[0] += 1
                timers[tid] = cb
                if len(timers) > peak_timers[0]:
                    peak_timers[0] = len(timers)
                return tid

            def fake_rem(tid):
                timers.pop(tid, None)

            autosave_runs = [0]
            fake_boss = types.SimpleNamespace(args=None, all_windows=[])

            sp._AUTOSAVE_DEBOUNCE_TIMER_ID = None
            sp._AUTOSAVE_DEBOUNCE_GEN = 0

            with mock.patch.object(sp, 'add_timer', side_effect=fake_add), \
                 mock.patch.object(sp, 'remove_timer', side_effect=fake_rem), \
                 mock.patch.object(sp, 'is_logout_in_progress', return_value=False), \
                 mock.patch.object(sp, '_run_autosave', side_effect=lambda _b: autosave_runs.__setitem__(0, autosave_runs[0] + 1)):
                # 500 rapid calls must NEVER accumulate more than 1 live GLFW timer!
                for _ in range(500):
                    sp._schedule_autosave(fake_boss)
                self.assertEqual(peak_timers[0], 1)
                self.assertEqual(len(timers), 1)
                active_tid = sp._AUTOSAVE_DEBOUNCE_TIMER_ID
                self.assertIn(active_tid, timers)

                # Firing the single timer clears _AUTOSAVE_DEBOUNCE_TIMER_ID and runs autosave once
                cb = timers.pop(active_tid)
                cb(active_tid)
                self.assertIsNone(sp._AUTOSAVE_DEBOUNCE_TIMER_ID)
                self.assertEqual(autosave_runs[0], 1)

                # Canceling removes the live debounce timer cleanly
                sp._schedule_autosave(fake_boss)
                self.assertEqual(len(timers), 1)
                sp._cancel_autosave_debounce()
                self.assertEqual(len(timers), 0)
                self.assertIsNone(sp._AUTOSAVE_DEBOUNCE_TIMER_ID)

                # Managed workspace and ephemeral panel windows do NOT churn autosave timers
                registry.register_pane(901, host='devbox', session='kmux_ws1_p1', ws_id='ws1')
                w_ws = types.SimpleNamespace(id=901, destroyed=False, user_vars={}, created_in_session_name='devbox:ws1')
                w_ephem = types.SimpleNamespace(id=902, destroyed=False, user_vars={'kmux_ephemeral_panel': '1'})
                w_local = types.SimpleNamespace(id=903, destroyed=False, user_vars={}, created_in_session_name='')
                sp.on_title_change(fake_boss, w_ws, {})
                sp.on_cmd_startstop(fake_boss, w_ws, {})
                sp.on_set_user_var(fake_boss, w_ws, {'key': 'remote_cwd', 'value': '/tmp'})
                sp.on_title_change(fake_boss, w_ephem, {})
                self.assertEqual(len(timers), 0)

                sp.on_title_change(fake_boss, w_local, {})
                self.assertEqual(len(timers), 1)
                tid_before_reload = sp._AUTOSAVE_DEBOUNCE_TIMER_ID

            # importlib.reload must preserve process-lifetime state (no duplicate periodic timer or lost timer id)
            sp._LOADED_AT = 12345.0
            sp._AUTOSAVE_PERIODIC_STARTED = True
            sp._RESTORE_MODE = 'session'
            sp._SCHEDULED_WINDOWS.add(903)
            sp = importlib.reload(sp)
            self.assertEqual(sp._LOADED_AT, 12345.0)
            self.assertTrue(sp._AUTOSAVE_PERIODIC_STARTED)
            self.assertEqual(sp._RESTORE_MODE, 'session')
            self.assertIn(903, sp._SCHEDULED_WINDOWS)
            self.assertEqual(sp._AUTOSAVE_DEBOUNCE_TIMER_ID, tid_before_reload)
            sp._AUTOSAVE_DEBOUNCE_TIMER_ID = None

    # --- R2 #2: _HostCtlServer rebinding on importlib.reload(ctl_server) ---

    def test_r2_2_ctl_server_rebinds_live_servers_across_reload_and_kills_presave_pane(self) -> None:
        sn = shpool_state.make_kitty_session_name('local', 'wsrel')
        registry.register_os_window_workspace(
            1, host='local', ws_id='wsrel', ws_name='reload-ws',
            client_id='cid-rel', owner_host='mac', session_name=sn, rev=1,
        )
        registry.register_pane(82, host='local', session='kmux_wsrel_p2', ws_id='wsrel', ws_name='reload-ws')
        w82 = types.SimpleNamespace(
            id=82, os_window_id=1, created_in_session_name=sn, destroyed=False, user_vars={},
        )
        tab = types.SimpleNamespace(id=1, windows=[w82], active_window=w82, created_in_session_name=sn)
        tm = types.SimpleNamespace(os_window_id=1, tabs=[tab], active_tab=tab)
        events: list[str] = []
        boss = types.SimpleNamespace(
            all_tab_managers=[tm],
            os_window_map={1: tm},
            window_id_map={82: w82},
            active_window=w82,
            close_windows_no_confirm=lambda ws: events.extend(f'close:{w.id}' for w in ws),
        )

        kill_attempts = [0]

        def fake_kill_ws(host: str, ws_id: str, sessions: list[str], cid: str, **_kw):
            kill_attempts[0] += 1
            events.append(f'kill:{host}:{ws_id}:{",".join(sessions)}:{cid}')
            if kill_attempts[0] == 1:
                return (False, {}, 'requested sessions do not belong to workspace')
            return (True, {'killed': sessions}, '')

        def fake_flush(_boss, os_wid: int, sname: str) -> bool:
            events.append(f'flush:{os_wid}:{sname}')
            return True

        stop_drain = threading.Event()

        def drainer() -> None:
            while not stop_drain.is_set():
                mainthread.drain()
                time.sleep(0.005)

        with tempfile.TemporaryDirectory(dir='/tmp', prefix='kmux_r2_') as td:
            with mock.patch.dict(os.environ, {'KITTY_MUX_STATE_DIR': td}):
                sock_p = ctl_server.ensure_host_server(boss, 'local')
                srv_before = ctl_server._STORE.servers['local']
                cls_before = type(srv_before)
                srv_id_before = id(srv_before)

                # Hot-reload ctl_server while server socket & accept thread are live!
                importlib.reload(ctl_server)

                srv_after = ctl_server._STORE.servers['local']
                self.assertEqual(id(srv_after), srv_id_before)
                self.assertIs(type(srv_after), ctl_server._HostCtlServer)
                self.assertIsNot(type(srv_after), cls_before)

                dt = threading.Thread(target=drainer, daemon=True)
                dt.start()
                try:
                    with mock.patch.object(shpool_mux, 'kill_workspace_panes', side_effect=fake_kill_ws), \
                         mock.patch.object(ctl_server, '_flush_workspace_save_from_bg', side_effect=fake_flush):
                        resp = kmux_ctl._rpc_call(
                            {'op': 'close', 'target': 'kmux_wsrel_p2'}, timeout=5.0, sock_path=sock_p
                        )
                finally:
                    stop_drain.set()
                    dt.join(timeout=2.0)

        self.assertTrue(resp['ok'])
        self.assertEqual(resp['closed_window_id'], 82)
        self.assertEqual(resp.get('killed_session'), 'kmux_wsrel_p2')
        self.assertEqual(
            events,
            [
                'kill:local:wsrel:kmux_wsrel_p2:cid-rel',
                f'flush:1:{sn}',
                'kill:local:wsrel:kmux_wsrel_p2:cid-rel',
                'close:82',
            ],
        )

    # --- R2 #3: Targeting ephemeral os-panel overlays via close/focus/set_var & self-close ---

    def test_r2_3_ephemeral_os_panel_targetable_by_close_focus_set_var_but_excluded_from_ping_and_launch(self) -> None:
        sn = shpool_state.make_kitty_session_name('local', 'w1')
        registry.register_os_window_workspace(
            1, host='local', ws_id='w1', ws_name='main',
            client_id='cid-1', owner_host='mac', session_name=sn,
        )
        registry.register_pane(10, host='local', session='kmux_w1_p1', ws_id='w1', ws_name='main', ctl_host='local')
        registry.register_pane(81, host='local', session='', ws_id='', ctl_host='local', pane_token='ov-tok-81')
        registry.register_pane(82, host='devbox', session='', ws_id='', ctl_host='devbox', pane_token='ov-tok-82')

        w10 = types.SimpleNamespace(id=10, os_window_id=1, created_in_session_name=sn, destroyed=False, user_vars={})
        w81 = types.SimpleNamespace(
            id=81, os_window_id=91, destroyed=False,
            user_vars={'kmux_ephemeral_panel': '1', 'kmux_return_os_wid': '1'},
        )
        w82 = types.SimpleNamespace(
            id=82, os_window_id=92, destroyed=False,
            user_vars={'kmux_ephemeral_panel': '1', 'kmux_return_os_wid': '2'},
        )

        focused_tabs: list[int] = []
        focused_wins: list[int] = []
        focused_os_wids: list[int] = []
        closed_wins: list[int] = []

        t1 = types.SimpleNamespace(
            id=100, windows=[w10], active_window=w10, created_in_session_name=sn,
            set_active_window=lambda w: focused_wins.append(w.id),
            goto_layout=lambda _n: None,
            layout_action=lambda _n, _a: None,
        )
        t_ov1 = types.SimpleNamespace(
            id=191, windows=[w81], active_window=w81,
            set_active_window=lambda w: focused_wins.append(w.id),
        )
        t_ov2 = types.SimpleNamespace(
            id=192, windows=[w82], active_window=w82,
            set_active_window=lambda w: focused_wins.append(w.id),
        )
        tm1 = types.SimpleNamespace(
            os_window_id=1, tabs=[t1], active_tab=t1,
            set_active_tab=lambda t: focused_tabs.append(t.id),
            mark_tab_bar_dirty=lambda: None,
        )
        tm_ov1 = types.SimpleNamespace(
            os_window_id=91, tabs=[t_ov1], active_tab=t_ov1,
            set_active_tab=lambda t: focused_tabs.append(t.id),
            mark_tab_bar_dirty=lambda: None,
        )
        tm_ov2 = types.SimpleNamespace(
            os_window_id=92, tabs=[t_ov2], active_tab=t_ov2,
            set_active_tab=lambda t: focused_tabs.append(t.id),
            mark_tab_bar_dirty=lambda: None,
        )
        boss = types.SimpleNamespace(
            all_tab_managers=[tm1, tm_ov1, tm_ov2],
            os_window_map={1: tm1, 91: tm_ov1, 92: tm_ov2},
            window_id_map={10: w10, 81: w81, 82: w82},
            active_window=w10,
            close_windows_no_confirm=lambda ws: closed_wins.extend(w.id for w in ws),
        )

        # 1. ping & default _find_host_windows STILL exclude ephemeral os-panels
        ping_res = ctl_server._handle_request_on_main(boss, 'local', {'op': 'ping'})
        self.assertTrue(ping_res['ok'])
        self.assertEqual(ping_res['windows'], 1)
        self.assertEqual([w.id for _tm, _t, w in ctl_server._find_host_windows(boss, 'local')], [10])

        # 2. Nested split launched from inside overlay STILL resolves caller to normal host window 10
        launch_ctx = ctl_server._find_caller_context(
            boss, 'local', caller_token='ov-tok-81', caller_wid=10, allow_fallback=True
        )
        self.assertIsNotNone(launch_ctx)
        self.assertEqual(launch_ctx[2].id, 10)

        # 3. focus <wid> works on ephemeral os-panel overlay on bound_host
        fake_fdt = types.ModuleType('kitty.fast_data_types')
        fake_fdt.focus_os_window = lambda ow: focused_os_wids.append(ow)
        extra: dict[str, object] = {'kitty.fast_data_types': fake_fdt}
        if 'kitty' not in sys.modules:
            fk = types.ModuleType('kitty')
            fk.__path__ = []
            extra['kitty'] = fk
        with mock.patch.dict(sys.modules, extra), \
             mock.patch.object(shpool_state, 'sync_tab_bar_filter'):
            res_foc = ctl_server._handle_request_on_main(boss, 'local', {'op': 'focus', 'target': '81'})
        self.assertTrue(res_foc['ok'])
        self.assertEqual(res_foc['window_id'], 81)
        self.assertEqual(focused_os_wids, [91])

        # 4. set_var works on explicit overlay wid
        res_sv = ctl_server._handle_request_on_main(
            boss, 'local', {'op': 'set_var', 'key': 'tab_badge', 'value': 'OV', 'target': '81'}
        )
        self.assertTrue(res_sv['ok'])
        self.assertEqual(w81.user_vars.get('tab_badge'), 'OV')

        # 5. Strict host scoping: local CANNOT close devbox's ephemeral overlay 82
        res_cross = ctl_server._op_close_prepare(boss, 'local', {'op': 'close', 'target': '82'})
        self.assertFalse(res_cross['ok'])
        self.assertEqual(closed_wins, [])

        # 6. Explicit `kmux-ctl close 81` closes ephemeral overlay without zmx kill plan
        res_close_id = ctl_server._op_close_prepare(boss, 'local', {'op': 'close', 'target': '81'})
        self.assertTrue(res_close_id['ok'])
        self.assertEqual(res_close_id['closed_window_id'], 81)
        self.assertNotIn('_close_kill_plan', res_close_id)
        self.assertEqual(closed_wins, [81])

        # 7. Self-close from inside overlay via caller_token and via caller_wid both succeed
        closed_wins.clear()
        res_self_tok = ctl_server._op_close_prepare(
            boss, 'local', {'op': 'close', 'caller_token': 'ov-tok-81'}
        )
        self.assertTrue(res_self_tok['ok'])
        self.assertEqual(res_self_tok['closed_window_id'], 81)
        self.assertEqual(closed_wins, [81])

        closed_wins.clear()
        res_self_wid = ctl_server._op_close_prepare(
            boss, 'local', {'op': 'close', 'caller_wid': 81}
        )
        self.assertTrue(res_self_wid['ok'])
        self.assertEqual(res_self_wid['closed_window_id'], 81)
        self.assertEqual(closed_wins, [81])


if __name__ == '__main__':
    unittest.main()
