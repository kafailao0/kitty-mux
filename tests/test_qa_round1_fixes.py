"""Regression tests for Round 1 live QA findings (#1-#7)."""

from __future__ import annotations

import argparse
import io
import json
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
from kitty_mux import manifest
from kitty_mux import mux as shpool_mux
from kitty_mux import registry
from kitty_mux import remote_helper
from kitty_mux import state as shpool_state
from kitty_mux import telemetry
from kitty_mux import ws_sync


class TestQARound1Fixes(unittest.TestCase):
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

    # --- Issue #1: --wait non-zero exit code via child_death_callback + watcher ordering ---

    def test_1_wait_child_death_callback_delivers_nonzero_exit_despite_early_pty_hangup(self) -> None:
        registry.register_pane(10, host='local', session='kmux_w1_p1', ws_id='w1')
        w10 = types.SimpleNamespace(id=10, os_window_id=1, destroyed=False, user_vars={})
        tab = types.SimpleNamespace(
            id=1,
            windows=[w10],
            active_window=w10,
            created_in_session_name='local:w1',
            goto_layout=lambda _n: None,
            set_active_window=lambda _w: None,
            layout_action=lambda _n, _a: None,
        )
        tm = types.SimpleNamespace(
            os_window_id=1,
            tabs=[tab],
            active_tab=tab,
            set_active_tab=lambda _t: None,
            mark_tab_bar_dirty=lambda: None,
        )
        boss = types.SimpleNamespace(
            all_tab_managers=[tm],
            os_window_map={1: tm},
            window_id_map={10: w10},
            active_window=w10,
        )

        captured_cb: list[object] = []
        w_new = types.SimpleNamespace(
            id=501,
            os_window_id=1,
            destroyed=False,
            child_died=False,
            child_exit_code=0,
            user_vars={'kmux_wait_token': 'wt-exit7'},
            child=types.SimpleNamespace(pid=4242),
        )

        def fake_kitty_launch(_boss, _opts, _args, **kw):
            captured_cb.append(kw.get('child_death_callback'))
            return w_new

        fake_launch_mod = types.ModuleType('kitty.launch')
        fake_launch_mod.launch = fake_kitty_launch
        fake_launch_mod.parse_launch_args = lambda a: types.SimpleNamespace(opts=None, args=a)
        fake_kitty = sys.modules.get('kitty')
        extra_mods: dict[str, object] = {'kitty.launch': fake_launch_mod}
        if fake_kitty is None:
            fake_kitty = types.ModuleType('kitty')
            fake_kitty.__path__ = []
            extra_mods['kitty'] = fake_kitty

        waiter = ctl_server._Waiter('wt-exit7')
        ctl_server._STORE.waiters['wt-exit7'] = waiter

        with mock.patch.dict(sys.modules, extra_mods), \
             mock.patch.object(ctl_server, '_can_use_os_panel', return_value=False):
            res = ctl_server._handle_request_on_main(
                boss,
                'local',
                {'op': 'overlay', 'caller_session': 'kmux_w1_p1', 'cmd': ['sh', '-c', 'exit 7']},
                wait_token='wt-exit7',
            )

        self.assertTrue(res['ok'])
        self.assertEqual(res['window_id'], 501)
        self.assertEqual(len(captured_cb), 1)
        self.assertTrue(callable(captured_cb[0]))
        self.assertTrue(waiter.has_pid_monitor)
        self.assertEqual(waiter.window_id, 501)

        # Simulate Kitty 0.51 PTY hangup BEFORE waitpid(): child_died=False, child_exit_code=0.
        # Must NOT prematurely wake the waiter with exit_code=0!
        fallback_timers: list[object] = []
        with mock.patch.object(
            mainthread,
            '_get_kitty_loop_hooks',
            return_value=(lambda cb, _intv, _rep: (fallback_timers.append(cb), 99)[1], lambda _t: None, lambda: None),
        ):
            ctl_server.notify_window_closed(w_new)
        self.assertFalse(waiter.event.is_set())
        self.assertEqual(len(fallback_timers), 1)

        # Real waitpid status arrives from ChildMonitor via child_death_callback
        captured_cb[0](7 << 8, None)
        self.assertTrue(waiter.event.is_set())
        self.assertEqual(waiter.exit_code, 7)

        # Late fallback timer MUST NOT clobber real exit code
        fallback_timers[0](99)
        self.assertEqual(waiter.exit_code, 7)

    def test_1_wait_manual_close_fallback_completes_when_pid_monitor_never_fires(self) -> None:
        waiter = ctl_server._Waiter('wt-force')
        waiter.window_id = 601
        waiter.has_pid_monitor = True
        ctl_server._STORE.waiters['wt-force'] = waiter

        closed_win = types.SimpleNamespace(
            id=601, destroyed=True, child_died=False, child_exit_code=0, user_vars={'kmux_wait_token': 'wt-force'}
        )
        boss = types.SimpleNamespace(window_id_map={601: closed_win})

        fallback_cbs: list[object] = []
        with mock.patch.object(
            mainthread,
            '_get_kitty_loop_hooks',
            return_value=(lambda cb, _intv, _rep: (fallback_cbs.append(cb), 1)[1], lambda _t: None, lambda: None),
        ):
            ctl_server.notify_window_closed(closed_win)

        self.assertFalse(waiter.event.is_set())
        # Immediately after close, reap_closed_waiters still respects grace window
        self.assertEqual(ctl_server.reap_closed_waiters(boss), 0)
        self.assertFalse(waiter.event.is_set())

        # Once grace window passes (or fallback timer fires), waiter completes cleanly
        waiter.closed_at -= ctl_server._PID_MONITOR_FALLBACK_GRACE_SECS + 0.1
        self.assertEqual(ctl_server.reap_closed_waiters(boss), 1)
        self.assertTrue(waiter.event.is_set())
        self.assertEqual(waiter.exit_code, 0)

    def test_1_watcher_on_close_notifies_ctl_before_unregistering_pane(self) -> None:
        watcher_path = os.path.join(os.path.dirname(_TESTS_DIR), 'watcher.py')
        with open(watcher_path, encoding='utf-8') as f:
            src = f.read()
        idx_fn = src.index('def on_close(')
        body = src[idx_fn:]
        pos_notify = body.index('ctl_server.notify_window_closed(window)')
        pos_unreg = body.index('registry.unregister_pane(')
        self.assertLess(pos_notify, pos_unreg)

    # --- Issue #2: GIL yield in mainthread._timer_callback + telemetry remote isolation ---

    def test_2_mainthread_timer_callback_yields_gil_and_rebinds_cleanly(self) -> None:
        timers: dict[int, object] = {}
        next_tid = [1]

        def fake_add(cb, _intv, _rep):
            tid = next_tid[0]
            next_tid[0] += 1
            timers[tid] = cb
            return tid

        def fake_rem(tid):
            timers.pop(tid, None)

        ran: list[str] = []
        sleep_calls: list[float] = []

        def fake_sleep(secs: float) -> None:
            sleep_calls.append(secs)
            # Simulate a background RPC thread acquiring the GIL during the yield and enqueueing work
            if len(sleep_calls) == 1:
                with mainthread._LOCK:
                    mainthread._STORE.queue.append((lambda _r, _e: ran.append('from-bg'), None, None))

        with mock.patch.object(mainthread, '_get_kitty_loop_hooks', return_value=(fake_add, fake_rem, lambda: None)):
            mainthread.set_keepalive('ctl_server', True)
            tid1 = mainthread.active_timer_id()
            self.assertEqual(len(timers), 1)

            with mock.patch.object(mainthread.time, 'sleep', side_effect=fake_sleep):
                mainthread._timer_callback(tid1)

            self.assertEqual(ran, ['from-bg'])
            self.assertGreaterEqual(len(sleep_calls), 2)
            self.assertAlmostEqual(sleep_calls[0], mainthread._GIL_YIELD_SECS)

            # rebind_timer_on_main replaces the single timer without leaking extra timers
            mainthread.rebind_timer_on_main()
            self.assertEqual(len(timers), 1)
            self.assertNotEqual(mainthread.active_timer_id(), tid1)

            mainthread.set_keepalive('ctl_server', False)
            self.assertEqual(timers, {})

    def test_2_telemetry_hung_remote_never_starves_local_metrics(self) -> None:
        gate = threading.Event()
        hung_started = threading.Event()
        hung_calls = [0]
        local_tick = [0]

        def fake_local():
            local_tick[0] += 1
            return {
                'cpu_pct': local_tick[0],
                'ram_pct': 40,
                'disk_pct': 50,
                'session_cwds': {'kmux_l1_p1': f'/tmp/dir{local_tick[0]}'},
                'session_cmds': {},
                'session_cmd_argvs': {},
                'updated_at': time.monotonic(),
                'ok': True,
            }

        def fake_remote(host: str):
            if host == 'hungbox':
                hung_calls[0] += 1
                hung_started.set()
                gate.wait(timeout=3.0)
                return None
            return {
                'cpu_pct': 10,
                'ram_pct': 20,
                'disk_pct': 30,
                'os_id': 'linux',
                'session_cwds': {'kmux_r1_p1': '/work'},
                'session_cmds': {},
                'session_cmd_argvs': {},
                'ws_owners': {},
                'updated_at': time.monotonic(),
                'ok': True,
            }

        with telemetry._LOCK:
            telemetry._TELEMETRY.clear()
            telemetry._POLL_HOSTS.clear()
            telemetry._POLL_HOSTS.update({'fastbox', 'hungbox'})
            telemetry._REMOTE_INFLIGHT.clear()

        try:
            with mock.patch.object(telemetry, '_fetch_local_metrics', side_effect=fake_local), \
                 mock.patch.object(telemetry, '_fetch_host_metrics', side_effect=fake_remote):
                t0 = time.monotonic()
                telemetry._telemetry_poll_once(remote_timeout=0.12)
                elapsed1 = time.monotonic() - t0
                self.assertLess(elapsed1, 1.0)
                self.assertTrue(hung_started.wait(timeout=1.0))

                loc1 = telemetry.get_host_telemetry('local')
                fast1 = telemetry.get_host_telemetry('fastbox')
                self.assertIsNotNone(loc1)
                self.assertEqual(loc1['session_cwds'], {'kmux_l1_p1': '/tmp/dir1'})
                self.assertIsNotNone(fast1)
                self.assertEqual(fast1['session_cwds'], {'kmux_r1_p1': '/work'})

                # Second poll while hungbox is still hung updates local immediately without duplicating hungbox thread
                t1 = time.monotonic()
                telemetry._telemetry_poll_once(remote_timeout=0.12)
                elapsed2 = time.monotonic() - t1
                self.assertLess(elapsed2, 1.0)
                self.assertEqual(hung_calls[0], 1)
                loc2 = telemetry.get_host_telemetry('local')
                self.assertIsNotNone(loc2)
                self.assertEqual(loc2['session_cwds'], {'kmux_l1_p1': '/tmp/dir2'})
        finally:
            gate.set()
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                with telemetry._LOCK:
                    if 'hungbox' not in telemetry._REMOTE_INFLIGHT:
                        break
                time.sleep(0.02)
            with telemetry._LOCK:
                telemetry._POLL_HOSTS.clear()
                telemetry._TELEMETRY.clear()

        with telemetry._LOCK:
            self.assertNotIn('hungbox', telemetry._REMOTE_INFLIGHT)

    # --- Issue #3: Missing import sys broke proportional os-panel overlay sizing ---

    def test_3_compute_overlay_panel_size_proportional_macos_and_linux(self) -> None:
        # macOS Retina: width/height are in logical points, cell_width/height in backing pixels (2x)
        mac_sz = {'width': 1930, 'height': 980, 'cell_width': 20, 'cell_height': 40, 'xscale': 2.0, 'yscale': 2.0}
        # Linux: width/height and cell_width/height in matching pixel units
        linux_sz = {'width': 1930, 'height': 980, 'cell_width': 10, 'cell_height': 20, 'xscale': 1.0, 'yscale': 1.0}

        fake_fdt = types.ModuleType('kitty.fast_data_types')
        fake_fdt.get_os_window_size = lambda _wid: mac_sz
        extra: dict[str, object] = {'kitty.fast_data_types': fake_fdt}
        if 'kitty' not in sys.modules:
            fk = types.ModuleType('kitty')
            fk.__path__ = []
            extra['kitty'] = fk

        with mock.patch.dict(sys.modules, extra):
            with mock.patch.object(ctl_server.sys, 'platform', 'darwin'):
                # 193 cols * 0.80 = 154.4 -> 154; 49 rows * 0.75 = 36.75 -> 37
                self.assertEqual(ctl_server._compute_overlay_panel_size(1, {}), (154, 37))
            fake_fdt.get_os_window_size = lambda _wid: linux_sz
            with mock.patch.object(ctl_server.sys, 'platform', 'linux'):
                self.assertEqual(ctl_server._compute_overlay_panel_size(1, {}), (154, 37))
            # Explicit overrides still honored
            self.assertEqual(ctl_server._compute_overlay_panel_size(1, {'columns': 100, 'lines': 25}), (100, 25))

    # --- Issue #4: kmux-ctl close kills managed zmx sessions (workspace & standalone) ---

    def test_4_ctl_close_workspace_pane_kills_zmx_before_closing_and_retries_unsaved(self) -> None:
        sn = shpool_state.make_kitty_session_name('local', 'ws4')
        registry.register_os_window_workspace(
            1, host='local', ws_id='ws4', ws_name='four',
            client_id='cid-4', owner_host='mac', session_name=sn, rev=1,
        )
        registry.register_pane(41, host='local', session='kmux_ws4_p3', ws_id='ws4', ws_name='four')
        w41 = types.SimpleNamespace(
            id=41, os_window_id=1, created_in_session_name=sn, destroyed=False, user_vars={},
        )
        tab = types.SimpleNamespace(id=1, windows=[w41], active_window=w41, created_in_session_name=sn)
        tm = types.SimpleNamespace(os_window_id=1, tabs=[tab], active_tab=tab)
        events: list[str] = []
        boss = types.SimpleNamespace(
            all_tab_managers=[tm],
            os_window_map={1: tm},
            window_id_map={41: w41},
            active_window=w41,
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

        with tempfile.TemporaryDirectory(dir='/tmp', prefix='kmux_c4_') as td:
            with mock.patch.dict(os.environ, {'KITTY_MUX_STATE_DIR': td}), \
                 mock.patch.object(shpool_mux, 'kill_workspace_panes', side_effect=fake_kill_ws), \
                 mock.patch.object(ctl_server, '_flush_workspace_save_from_bg', side_effect=fake_flush):
                sock_p = ctl_server.ensure_host_server(boss, 'local')
                self.assertTrue(os.path.exists(sock_p))
                dt = threading.Thread(target=drainer, daemon=True)
                dt.start()
                try:
                    resp = kmux_ctl._rpc_call({'op': 'close', 'target': 'kmux_ws4_p3'}, timeout=5.0, sock_path=sock_p)
                finally:
                    stop_drain.set()
                    dt.join(timeout=2.0)

        self.assertTrue(resp['ok'])
        self.assertEqual(resp['closed_window_id'], 41)
        self.assertEqual(resp.get('killed_session'), 'kmux_ws4_p3')
        self.assertEqual(
            events,
            [
                'kill:local:ws4:kmux_ws4_p3:cid-4',
                f'flush:1:{sn}',
                'kill:local:ws4:kmux_ws4_p3:cid-4',
                'close:41',
            ],
        )

    def test_4_ctl_close_standalone_vs_ephemeral_and_detached_panes(self) -> None:
        # Standalone managed pane -> standalone zmx kill; ephemeral & detached -> no zmx kill
        sn_det = shpool_state.make_kitty_session_name('local', 'wsdet')
        registry.register_os_window_workspace(
            2, host='local', ws_id='wsdet', ws_name='det',
            client_id='cid-d', owner_host='mac', detached=True, session_name=sn_det,
        )
        registry.register_pane(51, host='local', session='standalone_s1', ws_id='')
        registry.register_pane(52, host='local', session='', pane_token='ephem-52')
        registry.register_pane(53, host='local', session='kmux_wsdet_p1', ws_id='wsdet', is_placeholder=True)

        w51 = types.SimpleNamespace(id=51, os_window_id=1, destroyed=False, user_vars={})
        w52 = types.SimpleNamespace(id=52, os_window_id=1, destroyed=False, user_vars={})
        w53 = types.SimpleNamespace(id=53, os_window_id=2, created_in_session_name=sn_det, destroyed=False, user_vars={})
        t1 = types.SimpleNamespace(id=1, windows=[w51, w52], active_window=w51)
        t2 = types.SimpleNamespace(id=2, windows=[w53], active_window=w53, created_in_session_name=sn_det)
        tm1 = types.SimpleNamespace(os_window_id=1, tabs=[t1], active_tab=t1)
        tm2 = types.SimpleNamespace(os_window_id=2, tabs=[t2], active_tab=t2)
        boss = types.SimpleNamespace(
            all_tab_managers=[tm1, tm2],
            os_window_map={1: tm1, 2: tm2},
            window_id_map={51: w51, 52: w52, 53: w53},
            active_window=w51,
            close_windows_no_confirm=lambda _ws: None,
        )

        p51 = ctl_server._extract_close_kill_plan(boss, 'local', w51)
        self.assertEqual(p51, {'kind': 'standalone', 'host': 'local', 'session': 'standalone_s1'})
        self.assertIsNone(ctl_server._extract_close_kill_plan(boss, 'local', w52))
        self.assertIsNone(ctl_server._extract_close_kill_plan(boss, 'local', w53))

        with mock.patch.object(ctl_server, '_kill_standalone_zmx_session', return_value=(True, '')) as m_sk:
            ok_k, err_k = ctl_server._execute_close_kill_plan(boss, p51)
        self.assertTrue(ok_k)
        self.assertEqual(err_k, '')
        m_sk.assert_called_once_with('local', 'standalone_s1')

    # --- Issue #5: kmux-ctl ls on macOS returns live cwd, fg_cmd, fg_pid ---

    def test_5_kmux_ctl_ls_macos_live_cwd_fg_cmd_and_fg_pid(self) -> None:
        zmx_out = (
            '→ name=kmux_w1_p1\tpid=101\tclients=1\tcwd=file://mac.local/Users/alice/start\tmanaged_by=kmux\n'
            'name=kmux_w1_p2\tpid=202\tclients=1\tcwd=file://mac.local/Users/alice/my%20fallback\tmanaged_by=kmux\n'
        )
        ps_out = (
            '  101   100   101   150 -zsh\n'
            '  150   101   150   150 /usr/bin/python3 app.py\n'
            '  202   200   202   202 -zsh\n'
        )
        lsof_out = 'p101\nfcwd\nn/Users/alice/start\np150\nfcwd\nn/Users/alice/live_proj\n'

        def fake_run(argv: list[str], **_kw):
            if 'zmx' in argv[0]:
                return mock.Mock(returncode=0, stdout=zmx_out)
            if 'ps' in argv[0]:
                return mock.Mock(returncode=0, stdout=ps_out)
            if 'lsof' in argv[0]:
                return mock.Mock(returncode=1, stdout=lsof_out)
            return mock.Mock(returncode=1, stdout='')

        with tempfile.TemporaryDirectory() as td:
            ws_file = os.path.join(td, 'w1.json')
            with open(ws_file, 'w', encoding='utf-8') as f:
                json.dump({
                    'id': 'w1',
                    'name': 'dev',
                    'active_tab_idx': 0,
                    'tabs': [{
                        'title': 'main',
                        'active_pane_id': 1,
                        'panes': [
                            {'id': 1, 'shpool_session': 'kmux_w1_p1', 'cwd': '/tmp'},
                            {'id': 2, 'shpool_session': 'kmux_w1_p2', 'cwd': '/tmp'},
                        ],
                    }],
                }, f)

            real_isdir = os.path.isdir
            buf = io.StringIO()
            with mock.patch.dict(os.environ, {'KITTY_MUX_WORKSPACES_DIR': td, 'ZMX_SESSION': 'kmux_w1_p1'}), \
                 mock.patch.object(kmux_ctl.os.path, 'isdir', side_effect=lambda p: False if p == '/proc' else real_isdir(p)), \
                 mock.patch.object(kmux_ctl, '_find_zmx', return_value='/opt/homebrew/bin/zmx'), \
                 mock.patch.object(kmux_ctl.subprocess, 'run', side_effect=fake_run), \
                 mock.patch.object(sys, 'stdout', buf):
                rc = kmux_ctl.cmd_ls(argparse.Namespace(all=True, json=True))

        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        self.assertTrue(data['ok'])
        panes = {p['session']: p for p in data['panes']}
        self.assertEqual(panes['kmux_w1_p1']['cwd'], '/Users/alice/live_proj')
        self.assertEqual(panes['kmux_w1_p1']['fg_cmd'], 'python3')
        self.assertEqual(panes['kmux_w1_p1']['fg_pid'], 150)
        self.assertEqual(panes['kmux_w1_p1']['shell_pid'], 101)
        self.assertEqual(panes['kmux_w1_p2']['cwd'], '/Users/alice/my fallback')
        self.assertEqual(panes['kmux_w1_p2']['fg_cmd'], 'zsh')
        self.assertEqual(panes['kmux_w1_p2']['fg_pid'], 202)

    # --- Issue #6: remote_helper pane-vars cleanup across kill/kill_panes/delete_if_owner/prune ---

    def test_6_remote_helper_cleans_up_pane_vars_and_honors_env_dir(self) -> None:
        with tempfile.TemporaryDirectory() as ws_td, tempfile.TemporaryDirectory() as pv_td:
            def _write_ws(ws_id: str, sessions: list[str], cid: str = 'cid-1') -> None:
                ws = manifest.make_initial_workspace(ws_id, cid, 'mac', ws_id=ws_id)
                ws['tabs'][0]['panes'] = [
                    {'id': idx + 1, 'shpool_session': s, 'cwd': '/tmp'}
                    for idx, s in enumerate(sessions)
                ]
                with open(os.path.join(ws_td, f'{ws_id}.json'), 'w', encoding='utf-8') as f:
                    json.dump(ws, f)

            def _touch_pv(sess: str) -> str:
                p = os.path.join(pv_td, f'{sess}.json')
                with open(p, 'w', encoding='utf-8') as f:
                    json.dump({'tab_badge': 'QA'}, f)
                return p

            env = {'KITTY_MUX_WORKSPACES_DIR': ws_td, 'KITTY_MUX_PANE_VARS_DIR': pv_td}
            with mock.patch.dict(os.environ, env), \
                 mock.patch.object(remote_helper, '_zmx_kill', return_value=(True, '')):
                # 1. kill_panes unlinks only killed session's pane-vars file
                _write_ws('wsA', ['kmux_wsA_p1', 'kmux_wsA_p2'])
                pv_a1 = _touch_pv('kmux_wsA_p1')
                pv_a2 = _touch_pv('kmux_wsA_p2')
                r1 = remote_helper.dispatch(
                    ['remote_helper.py', 'kill_panes'],
                    json.dumps({'ws_id': 'wsA', 'client_id': 'cid-1', 'sessions': ['kmux_wsA_p1']}),
                )
                self.assertTrue(r1['ok'])
                self.assertFalse(os.path.exists(pv_a1))
                self.assertTrue(os.path.exists(pv_a2))

                # 2. kill unlinks all sessions in workspace, leaves unrelated workspace intact
                _write_ws('wsKeep', ['kmux_wsKeep_p1'])
                pv_keep = _touch_pv('kmux_wsKeep_p1')
                r2 = remote_helper.dispatch(['remote_helper.py', 'kill', 'wsA'])
                self.assertTrue(r2['ok'])
                self.assertFalse(os.path.exists(pv_a2))
                self.assertTrue(os.path.exists(pv_keep))

                # 3. delete_if_owner preserves pane-vars when live_sessions blocks deletion, unlinks on delete
                _write_ws('wsDel', ['kmux_wsDel_p1'])
                pv_del = _touch_pv('kmux_wsDel_p1')
                with mock.patch.object(remote_helper, 'zmx_list_tristate', return_value=(True, {'kmux_wsDel_p1': 'attached'})):
                    r3a = remote_helper.dispatch(['remote_helper.py', 'delete_if_owner', 'wsDel', 'cid-1'])
                self.assertTrue(r3a['ok'])
                self.assertFalse(r3a['deleted'])
                self.assertTrue(os.path.exists(pv_del))

                with mock.patch.object(remote_helper, 'zmx_list_tristate', return_value=(True, {})):
                    r3b = remote_helper.dispatch(['remote_helper.py', 'delete_if_owner', 'wsDel', 'cid-1'])
                self.assertTrue(r3b['ok'])
                self.assertTrue(r3b['deleted'])
                self.assertFalse(os.path.exists(pv_del))

                # 4. prune honors KITTY_MUX_PANE_VARS_DIR
                pv_dead = _touch_pv('kmux_dead_p9')
                with mock.patch.object(remote_helper, 'zmx_list_tristate', return_value=(True, {'kmux_wsKeep_p1': 'attached'})):
                    r4 = remote_helper.dispatch(['remote_helper.py', 'prune'])
                self.assertTrue(r4['ok'])
                self.assertFalse(os.path.exists(pv_dead))
                self.assertTrue(os.path.exists(pv_keep))

    # --- Issue #7: ctl_server._op_set_var schedules workspace save for manifest-persisted vars ---

    def test_7_ctl_set_var_schedules_workspace_save_for_manifest_persisted_vars(self) -> None:
        sn = shpool_state.make_kitty_session_name('local', 'ws7')
        registry.register_os_window_workspace(
            7, host='local', ws_id='ws7', ws_name='seven',
            client_id='cid-7', owner_host='mac', session_name=sn,
        )
        registry.register_pane(71, host='local', session='kmux_ws7_p1', ws_id='ws7', ws_name='seven')
        w71 = types.SimpleNamespace(
            id=71, os_window_id=7, created_in_session_name=sn, destroyed=False, user_vars={},
        )
        tab = types.SimpleNamespace(id=70, windows=[w71], active_window=w71, created_in_session_name=sn)
        tm = types.SimpleNamespace(os_window_id=7, tabs=[tab], active_tab=tab, mark_tab_bar_dirty=lambda: None)
        boss = types.SimpleNamespace(all_tab_managers=[tm], os_window_map={7: tm}, window_id_map={71: w71})

        # Non-manifest var does NOT schedule workspace save
        res_badge = ctl_server._handle_request_on_main(
            boss, 'local', {'op': 'set_var', 'key': 'tab_badge', 'value': '3', 'target': 'kmux_ws7_p1'}
        )
        self.assertTrue(res_badge['ok'])
        self.assertNotIn(('local', 'ws7'), ws_sync._STORE.slots)

        # Manifest-persisted vars DO schedule workspace save
        for key, val in (('pin_icon', '★'), ('remote_cwd', '/tmp'), ('tab_name', 'work')):
            ws_sync.reset_for_tests()
            res = ctl_server._handle_request_on_main(
                boss, 'local', {'op': 'set_var', 'key': key, 'value': val, 'target': 'kmux_ws7_p1'}
            )
            self.assertTrue(res['ok'])
            self.assertEqual(w71.user_vars.get(key), val)
            slot = ws_sync._STORE.slots.get(('local', 'ws7'))
            self.assertIsNotNone(slot, f'expected ws_sync save scheduled for {key}')
            self.assertTrue(slot.dirty, f'expected dirty slot for {key}')


if __name__ == '__main__':
    unittest.main()
