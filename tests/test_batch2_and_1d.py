"""Comprehensive tests for Batch 1d (D-1..D-9) and Batch 2 (P0-4, P0-5, P0-6, P0-9)."""

from __future__ import annotations

import json
import os
import socket
import stat
import subprocess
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

from kitty_mux import config as mux_config
from kitty_mux import ctl_server
from kitty_mux import kmux
from kitty_mux import kmux_ctl
from kitty_mux import mainthread
from kitty_mux import manifest
from kitty_mux import mux
from kitty_mux import paths
from kitty_mux import registry
from kitty_mux import remote_context
from kitty_mux import remote_helper
from kitty_mux import ws_sync


def _make_fake_zmx(directory: str, *, mode: str = 'ok', sessions: list[str] | None = None) -> str:
    """Create a hermetic fake zmx executable in ``directory``."""
    script_path = os.path.join(directory, 'fake_zmx.sh')
    killed_log = os.path.join(directory, 'killed.log')
    lines = ['#!/bin/sh']
    if mode == 'fail':
        lines.append('if [ "$1" = "list" ]; then echo "zmx error" >&2; exit 1; fi')
    else:
        out_lines = [f'name={s} clients=1 pid=100' for s in (sessions or [])]
        body = '\\n'.join(out_lines)
        lines.append(f'if [ "$1" = "list" ]; then printf "{body}\\n"; exit 0; fi')
    lines.append(f'if [ "$1" = "kill" ]; then echo "$@" >> "{killed_log}"; exit 0; fi')
    lines.append('exit 0')
    with open(script_path, 'w', encoding='utf-8') as f:
        f.write('\n'.join(lines) + '\n')
    os.chmod(script_path, 0o700)
    return script_path


class TestBatch1dDeltas(unittest.TestCase):
    def setUp(self) -> None:
        registry.reset_for_tests(disable_snapshots=False)
        mainthread.reset_for_tests()
        ctl_server.reset_for_tests()
        ws_sync.reset_for_tests()

    def tearDown(self) -> None:
        ctl_server.reset_for_tests()
        ws_sync.reset_for_tests()
        registry.reset_for_tests(disable_snapshots=True)
        mainthread.reset_for_tests()

    def test_d1_hermetic_paths_never_touch_real_home(self) -> None:
        # paths.* MUST resolve under the test bootstrap's temp dir, NEVER real ~/.local/state/kitty
        real_state = os.path.expanduser('~/.local/state/kitty')
        self.assertNotEqual(os.path.realpath(paths.state_dir()), os.path.realpath(real_state))
        self.assertTrue(os.path.realpath(paths.state_dir()).startswith(os.path.realpath(_bootstrap.TEST_STATE_DIR)))

        real_colors = os.path.join(real_state, 'session-colors.json')
        before_mtime = os.stat(real_colors).st_mtime if os.path.exists(real_colors) else None

        col = registry.get_or_assign_session_color('test-hermetic:ws1')
        self.assertTrue(bool(col))
        self.assertTrue(os.path.exists(paths.session_colors_path()))
        self.assertTrue(registry.flush_registry_snapshot(force=True))
        ws_sync.save_desired_open_workspaces()

        after_mtime = os.stat(real_colors).st_mtime if os.path.exists(real_colors) else None
        self.assertEqual(before_mtime, after_mtime)

    def test_d2_real_writer_heartbeat_token_and_banner_render(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.dict(os.environ, {'KITTY_MUX_STATE_DIR': td}):
                registry.register_os_window_workspace(
                    7, host='devbox', ws_id='bbb222', ws_name='prod', client_id='c1', owner_host='mac'
                )
                registry.register_pane(501, host='devbox', session='kmux_aaa111_p1', ws_id='bbb222', ws_name='prod')
                self.assertTrue(registry.flush_registry_snapshot(force=True, kitty_pid=4242))
                snap_path = registry.get_registry_snapshot_path(kitty_pid=4242)
                tok = registry.get_session_token()

                # Age the snapshot file > 60s on disk AND backdate last_write -> heartbeat tick refreshes it!
                old_ts = time.time() - 75.0
                with open(snap_path, encoding='utf-8') as f:
                    raw = json.load(f)
                raw['updated_at'] = old_ts
                with open(snap_path, 'w', encoding='utf-8') as f:
                    json.dump(raw, f)
                self.assertIsNone(registry.read_registry_snapshot(kitty_pid=4242, path=snap_path, expected_token=tok))

                registry._STORE.snapshot_last_write = old_ts
                registry._STORE.snapshot_dirty = False
                self.assertTrue(registry.flush_registry_snapshot(kitty_pid=4242))
                fresh = registry.read_registry_snapshot(kitty_pid=4242, path=snap_path, expected_token=tok)
                self.assertIsNotNone(fresh)

                # Wrong session_token rejected
                self.assertIsNone(registry.read_registry_snapshot(kitty_pid=4242, path=snap_path, expected_token='wrong-tok'))

                # End-to-end real writer -> kmux.query_host_tree + _render_tui banner assertion
                ls_payload = [{
                    'id': 7,
                    'is_focused': True,
                    'tabs': [{
                        'id': 10,
                        'is_active': True,
                        'title': 'moved-tab',
                        'windows': [{
                            'id': 501,
                            'is_focused': True,
                            'cmdline': ['/usr/bin/python3', remote_context._SSH_SCRIPT_REALPATH, '--session=kmux_aaa111_p1', '--ws-id=aaa111', 'devbox'],
                            'user_vars': {'shpool_ws_name': 'prod'},
                        }],
                    }],
                }]
                fake_ls = mock.Mock(returncode=0, stdout=json.dumps(ls_payload), stderr='')
                with mock.patch.object(kmux.subprocess, 'run', return_value=fake_ls):
                    groups, hard_err, snap_warn = kmux.query_host_tree(
                        current_os_wid=7,
                        registry_file=snap_path,
                        registry_token=tok,
                        parent_kitty_pid=4242,
                    )
                self.assertIsNone(hard_err)
                self.assertIsNone(snap_warn)
                self.assertEqual(groups[0]['sessions'][0]['ws_id'], 'bbb222')
                self.assertTrue(groups[0]['sessions'][0]['snapshot_verified'])

                # Missing snapshot -> warning banner ABOVE visible tree (NOT hiding the tree in tree_error!)
                with mock.patch.object(kmux.subprocess, 'run', return_value=fake_ls):
                    groups2, hard_err2, snap_warn2 = kmux.query_host_tree(
                        current_os_wid=7,
                        registry_file=os.path.join(td, 'missing.json'),
                        registry_token=tok,
                        parent_kitty_pid=4242,
                    )
                self.assertIsNone(hard_err2)
                self.assertIsNotNone(snap_warn2)
                st = kmux._TuiState([], None, start_in_tree=True)
                st.host_groups = groups2
                st.tree_error = hard_err2
                st.snapshot_warning = snap_warn2
                frame = kmux._render_tui(st, 100, 24)
                self.assertIn('Registry snapshot', frame)
                self.assertIn('devbox', frame)
                self.assertNotIn('Failed to query Kitty windows', frame)

    def test_d3_ctl_caller_priority_and_ephemeral_pane_token(self) -> None:
        # Window 1 is an unrelated local shell with id=1; Window 2 is a reattached zmx pane whose env still has KITTY_WINDOW_ID=1
        registry.register_pane(1, host='local', session='kmux_other_p1', ws_id='other')
        registry.register_pane(2, host='local', session='kmux_mine_p1', ws_id='mine')
        registry.register_pane(3, host='local', session='', ctl_host='local', pane_token='ephem-tok-3')
        w1 = types.SimpleNamespace(id=1, destroyed=False, user_vars={})
        w2 = types.SimpleNamespace(id=2, destroyed=False, user_vars={})
        w3 = types.SimpleNamespace(id=3, destroyed=False, user_vars={})
        tab = types.SimpleNamespace(id=10, windows=[w1, w2, w3], active_window=w1)
        tm = types.SimpleNamespace(os_window_id=1, tabs=[tab], active_tab=tab)
        closed: list[int] = []
        boss = types.SimpleNamespace(
            all_tab_managers=[tm],
            window_id_map={1: w1, 2: w2, 3: w3},
            active_window=w1,
            close_windows_no_confirm=lambda ws: closed.extend(w.id for w in ws),
        )

        # caller_session MUST beat stale caller_wid=1!
        res = ctl_server._handle_request_on_main(
            boss, 'local', {'op': 'close', 'caller_wid': 1, 'caller_session': 'kmux_mine_p1'}
        )
        self.assertTrue(res['ok'])
        self.assertEqual(closed, [2])

        # Unmatched caller_session MUST NOT fall through to caller_wid=1!
        closed.clear()
        res2 = ctl_server._handle_request_on_main(
            boss, 'local', {'op': 'close', 'caller_wid': 1, 'caller_session': 'kmux_gone_p9'}
        )
        self.assertFalse(res2['ok'])
        self.assertEqual(closed, [])

        # caller_ws_id alone MUST be refused for close!
        res3 = ctl_server._handle_request_on_main(
            boss, 'local', {'op': 'close', 'caller_ws_id': 'other'}
        )
        self.assertFalse(res3['ok'])
        self.assertEqual(closed, [])

        # Ephemeral pane token resolves exact ephemeral pane 3 (not launcher 1)!
        res4 = ctl_server._handle_request_on_main(
            boss, 'local', {'op': 'close', 'caller_token': 'ephem-tok-3', 'caller_wid': 1}
        )
        self.assertTrue(res4['ok'])
        self.assertEqual(closed, [3])

    def test_d4_ctl_launch_next_to_focus_cwd_validation_and_kmux_ctl_no_cross_instance(self) -> None:
        # Invalid cwd rejected upfront (never silently dropped)
        v_bad, err_bad = ctl_server._validate_launch_request('split', {'cwd': 'relative/path'})
        self.assertIsNone(v_bad)
        self.assertIn('cwd', err_bad)

        # Launch overlay & split pass --next-to=id:<orig_win>, preserve active_window on dont_take_focus,
        # and activate background tab when focus-taking
        registry.register_pane(10, host='devbox', session='kmux_w1_p1', ws_id='w1')
        registry.register_pane(11, host='devbox', session='kmux_w1_p2', ws_id='w1')
        w10 = types.SimpleNamespace(id=10, destroyed=False, user_vars={})
        w11 = types.SimpleNamespace(id=11, destroyed=False, user_vars={})
        w_new = types.SimpleNamespace(id=12, destroyed=False, user_vars={})
        active_win_log: list[int] = []
        active_tab_log: list[int] = []

        class _Tab:
            def __init__(self, tid: int, wins: list, active_w) -> None:
                self.id = tid
                self.windows = wins
                self.active_window = active_w
                self.created_in_session_name = ''

            def set_active_window(self, w) -> None:
                self.active_window = w
                active_win_log.append(w.id)

            def goto_layout(self, _name: str) -> None:
                pass

            def layout_action(self, _name: str, _args) -> None:
                pass

        bg_tab = _Tab(1, [w10, w11], w11)
        fg_tab = _Tab(2, [], None)

        class _TM:
            def __init__(self) -> None:
                self.os_window_id = 1
                self.tabs = [bg_tab, fg_tab]
                self.active_tab = fg_tab

            def set_active_tab(self, t) -> None:
                self.active_tab = t
                active_tab_log.append(t.id)

            def mark_tab_bar_dirty(self) -> None:
                pass

        tm = _TM()
        boss = types.SimpleNamespace(
            all_tab_managers=[tm],
            os_window_map={1: tm},
            window_id_map={10: w10, 11: w11},
            active_window=w11,
        )

        captured_args: list[list[str]] = []

        def fake_launch(_boss, args, **_kw):
            captured_args.append(list(args))
            return w_new

        # 1. Split with dont_take_focus from w10 while w11 is active_window in bg_tab, and fg_tab is active_tab
        with mock.patch.object(ctl_server, '_invoke_kitty_launch', side_effect=fake_launch):
            res = ctl_server._handle_request_on_main(
                boss, 'devbox', {'op': 'split', 'caller_session': 'kmux_w1_p1', 'dont_take_focus': True}
            )
        self.assertTrue(res['ok'])
        self.assertIn('--next-to=id:10', captured_args[-1])
        self.assertEqual(bg_tab.active_window, w11)
        self.assertEqual(tm.active_tab, fg_tab)

        # 2. Focus-taking overlay from background tab activates bg_tab and passes --next-to=id:10
        with mock.patch.object(ctl_server, '_can_use_os_panel', return_value=False), \
             mock.patch.object(ctl_server, '_invoke_kitty_launch', side_effect=fake_launch):
            res2 = ctl_server._handle_request_on_main(
                boss, 'devbox', {'op': 'overlay', 'caller_session': 'kmux_w1_p1', 'cmd': ['true']}
            )
        self.assertTrue(res2['ok'])
        self.assertIn('--next-to=id:10', captured_args[-1])
        self.assertEqual(tm.active_tab, bg_tab)

        # 2b. Floating --type=os-panel overlay when layer-shell is supported:
        #     uses centered os-panel args, hides panel tab bar, skips panel in _find_host_windows,
        #     and restores focus to originating OS window on close.
        panel_tm_hidden: list[bool] = []
        panel_tm = types.SimpleNamespace(
            os_window_id=99,
            tab_bar_hidden=False,
            tabs=[],
            mark_tab_bar_dirty=lambda: None,
            resize=lambda: None,
        )
        w_panel = types.SimpleNamespace(
            id=21,
            os_window_id=99,
            destroyed=False,
            child_exit_code=0,
            user_vars={'kmux_ephemeral_panel': '1', 'kmux_return_os_wid': '1', 'hide_tab_bar': '1'},
        )
        panel_tab = types.SimpleNamespace(id=990, windows=[w_panel], active_window=w_panel)
        panel_tm.tabs = [panel_tab]
        boss.os_window_map[99] = panel_tm
        boss.all_tab_managers.append(panel_tm)

        panel_launch_kw: list[dict[str, object]] = []

        def fake_panel_launch(_boss, args, **kw):
            captured_args.append(list(args))
            panel_launch_kw.append(dict(kw))
            return w_panel

        with mock.patch.object(ctl_server, '_can_use_os_panel', return_value=True), \
             mock.patch.object(
                 ctl_server.panel_proto,
                 'compute_centered_panel_placement',
                 return_value=(1, {'edge': 'none', 'margin_left': 120, 'margin_top': 80, 'output_name': ''}),
             ), \
             mock.patch.object(ctl_server.telemetry, 'apply_tab_bar_visibility_for_tm', side_effect=lambda t, h: panel_tm_hidden.append(h)), \
             mock.patch.object(ctl_server.telemetry, 'sync_all_tab_bars'), \
             mock.patch.object(ctl_server, '_invoke_kitty_launch', side_effect=fake_panel_launch):
            res2b = ctl_server._handle_request_on_main(
                boss, 'devbox', {'op': 'overlay', 'caller_session': 'kmux_w1_p1', 'cmd': ['vcs_pane', '--popup']}
            )
        self.assertTrue(res2b['ok'])
        p_args = captured_args[-1]
        self.assertIn('--type=os-panel', p_args)
        self.assertIn('--var=kmux_overlay_bar=1', p_args)
        self.assertIn('--var=kmux_ephemeral_panel=1', p_args)
        self.assertIn('--var=kmux_return_os_wid=1', p_args)
        self.assertTrue(panel_launch_kw[-1].get('use_os_panel'))
        self.assertEqual(panel_tm_hidden, [False])
        self.assertFalse(hasattr(w_panel, 'created_in_session_name'))
        # Ephemeral panel is excluded from _find_host_windows so nested splits never split the popup
        found_wins = [w.id for _tm, _t, w in ctl_server._find_host_windows(boss, 'devbox')]
        self.assertNotIn(21, found_wins)
        # Closing the panel restores focus to originating OS window 1
        with mock.patch.object(ctl_server.panel_proto, 'restore_focus_os_window') as m_restore:
            ctl_server.notify_window_closed(w_panel)
        m_restore.assert_called_once_with(1)

        # 3. kmux_ctl: live KITTY_PID NEVER crosses over to another Kitty instance's socket (D-4),
        #    while a dead KITTY_PID (stale env after Kitty restart) falls back to newest socket (E-6c).
        with tempfile.TemporaryDirectory() as td:
            other_sock = os.path.join(td, 'kmux-ctl-99999-local.sock')
            with open(other_sock, 'w', encoding='utf-8') as f:
                f.write('')
            with mock.patch.dict(os.environ, {'KITTY_MUX_STATE_DIR': td, 'KITTY_PID': str(os.getpid()), 'KMUX_CTL_SOCK': '', 'XDG_RUNTIME_DIR': ''}):
                self.assertEqual(kmux_ctl._candidate_ctl_socks(), [])
            with mock.patch.dict(os.environ, {'KITTY_MUX_STATE_DIR': td, 'KITTY_PID': '99999999', 'KMUX_CTL_SOCK': '', 'XDG_RUNTIME_DIR': ''}):
                self.assertEqual(kmux_ctl._candidate_ctl_socks(), [other_sock])

    def test_d5_d6_d7_d8_identity_validation_cwd_reject_idempotent_manifest_and_gc(self) -> None:
        # D-6: invalid session/ws_id in ssh.py argv are rejected (never registered verbatim)
        parsed = remote_context.parse_ssh_py_argv(['--session', 'a b', '--ws-id', '../bad', 'devbox'])
        self.assertEqual(parsed['host'], 'devbox')
        self.assertEqual(parsed['session'], 'main')  # invalid 'a b' cleared -> default 'main'
        self.assertIsNone(parsed['ws_id'])

        parsed2 = remote_context.parse_ssh_py_argv(['--session=@selection', 'devbox'])
        self.assertEqual(parsed2['session'], 'main')

        # D-6: /tmp/kitty_mux/ssh.py is NOT recognized as our ssh.py
        self.assertFalse(remote_context._is_our_ssh_script('/tmp/kitty_mux/ssh.py'))

        # D-7: single rejecting sanitize_cwd
        self.assertEqual(manifest.sanitize_cwd('/a\nb'), '')
        self.assertIsNone(remote_context.sanitize_cwd('/a\nb'))
        self.assertEqual(manifest.sanitize_cwd('/home/user'), '/home/user')

        # D-7: validate_manifest idempotent on multi-pane tab with missing layout_state + clamps 10**200
        ws = {
            'id': 'abc123',
            'name': 'dev',
            'generation': 10 ** 200,
            'next_pane_seq': 10 ** 200,
            'tabs': [{
                'title': 't1',
                'layout_name': 'splits',
                'panes': [
                    {'id': 1, 'shpool_session': 'kmux_abc123_p1'},
                    {'id': 2, 'shpool_session': 'kmux_abc123_p2'},
                    {'id': 3, 'shpool_session': 'kmux_abc123_p3'},
                ],
            }],
        }
        v1 = manifest.validate_manifest(ws)
        v2 = manifest.validate_manifest(v1)
        self.assertEqual(v1, v2)
        self.assertEqual(len(v1['tabs'][0]['layout_state']['all_windows']['window_groups']), 3)
        self.assertLessEqual(v1['next_pane_seq'], manifest._MAX_PANE_SEQ)
        self.assertLessEqual(v1['generation'], manifest._MAX_GENERATION)

        # D-5: reattach_workspace_in_place refuses when workspace is NOT detached in os_wid
        registry.register_os_window_workspace(
            1, host='devbox', ws_id='live1', ws_name='Live', client_id='c1', owner_host='mac', detached=False
        )
        ok_r, err_r = mux.reattach_workspace_in_place(types.SimpleNamespace(), 1, 'devbox', 'live1', registry)
        self.assertFalse(ok_r)
        self.assertIn('not detached', err_r)

        # D-8: GC dead PID snapshots while keeping current PID snapshot
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.dict(os.environ, {'KITTY_MUX_STATE_DIR': td}):
                dead_p = os.path.join(td, 'registry-99999999.json')
                live_p = os.path.join(td, f'registry-{os.getpid()}.json')
                for p in (dead_p, live_p):
                    with open(p, 'w', encoding='utf-8') as f:
                        f.write('{}')
                removed = paths.gc_dead_pid_files('registry-', '.json')
                self.assertEqual(removed, 1)
                self.assertFalse(os.path.exists(dead_p))
                self.assertTrue(os.path.exists(live_p))

    def test_d9_mainthread_call_sync_race_and_idempotent_keepalive(self) -> None:
        # Idempotent named keepalive never leaks refcount across repeated on_load calls
        timers: dict[int, object] = {}
        nid = [1]

        def add_t(cb, _iv, _rep):
            t = nid[0]
            nid[0] += 1
            timers[t] = cb
            return t

        def rem_t(t):
            timers.pop(t, None)

        with mock.patch.object(mainthread, '_get_kitty_loop_hooks', return_value=(add_t, rem_t, lambda: None)):
            mainthread.set_keepalive('watcher', True)
            mainthread.set_keepalive('watcher', True)
            mainthread.set_keepalive('watcher', True)
            self.assertEqual(len(timers), 1)
            mainthread.set_keepalive('watcher', False)
            self.assertEqual(len(timers), 0)

        # call_sync race: if fn has ALREADY started when timeout hits, caller receives real result!
        started_ev = threading.Event()
        release_ev = threading.Event()
        box: list[tuple] = []

        def slow_started() -> str:
            started_ev.set()
            release_ev.wait(timeout=2.0)
            return 'completed-ok'

        def caller_thread() -> None:
            with mock.patch.object(mainthread, '_get_kitty_loop_hooks', return_value=(None, None, lambda: None)):
                box.append(mainthread.call_sync(slow_started, timeout=0.05))

        t = threading.Thread(target=caller_thread)
        t.start()
        # Wait until entry is queued, then start draining on another thread so it's in-progress during timeout
        time.sleep(0.01)
        drainer = threading.Thread(target=mainthread.drain)
        drainer.start()
        self.assertTrue(started_ev.wait(timeout=1.0))
        time.sleep(0.08)  # exceeds caller's 0.05s timeout while slow_started is running!
        release_ev.set()
        drainer.join(timeout=2.0)
        t.join(timeout=2.0)
        self.assertEqual(box[0][0], True)
        self.assertEqual(box[0][1], 'completed-ok')


class TestBatch2Core(unittest.TestCase):
    def setUp(self) -> None:
        registry.reset_for_tests(disable_snapshots=True)
        mainthread.reset_for_tests()
        ws_sync.reset_for_tests()

    def tearDown(self) -> None:
        ws_sync.reset_for_tests()
        registry.reset_for_tests(disable_snapshots=True)
        mainthread.reset_for_tests()

    def test_remote_helper_flock_rev_fail_closed_transfer_and_total_coercion(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws_dir = os.path.join(td, 'ws')
            os.makedirs(ws_dir, mode=0o700)
            ok_zmx = _make_fake_zmx(td, mode='ok', sessions=['kmux_wsA_p1', 'kmux_wsB_p1'])
            fail_zmx = _make_fake_zmx(td, mode='fail')

            with mock.patch.dict(os.environ, {'KITTY_MUX_WORKSPACES_DIR': ws_dir, 'KITTY_MUX_ZMX_BIN': ok_zmx}):
                # Create two workspaces A and B
                ws_a = manifest.make_initial_workspace('Alpha', 'cid-1', 'mac', ws_id='wsA')
                ws_b = manifest.make_initial_workspace('Beta', 'cid-1', 'mac', ws_id='wsB')
                r1 = remote_helper.dispatch(['remote_helper.py', 'create'], json.dumps(ws_a))
                r2 = remote_helper.dispatch(['remote_helper.py', 'create'], json.dumps(ws_b))
                self.assertTrue(r1['ok'] and r2['ok'])

                # Corrupt a 3rd manifest with non-string name and non-int generation -> list & claim MUST NOT crash (D-7)
                corrupt_p = os.path.join(ws_dir, 'wsC.json')
                with open(corrupt_p, 'w', encoding='utf-8') as f:
                    json.dump({
                        'id': 'wsC',
                        'name': ['not-a-str'],
                        'generation': 'bad-gen',
                        'tabs': [{'panes': [{'id': 1, 'shpool_session': 'kmux_wsC_p1'}]}],
                    }, f)
                listed = remote_helper.dispatch(['remote_helper.py', 'list'])
                self.assertTrue(listed['ok'])
                self.assertEqual(len(listed['workspaces']), 3)
                claimed_c = remote_helper.dispatch(['remote_helper.py', 'claim', 'wsC', 'cid-1', 'mac'])
                self.assertTrue(claimed_c['ok'])
                self.assertEqual(claimed_c['workspace']['generation'], 1)

                # Monotonic rev check rejects stale save (P0-6)
                ws_a['rev'] = 5
                s_ok = remote_helper.dispatch(['remote_helper.py', 'save', 'cid-1'], json.dumps(ws_a))
                self.assertTrue(s_ok['ok'])
                self.assertEqual(s_ok['rev'], 6)
                ws_a['rev'] = 2
                s_stale = remote_helper.dispatch(['remote_helper.py', 'save', 'cid-1'], json.dumps(ws_a))
                self.assertFalse(s_stale['ok'])
                self.assertEqual(s_stale['error'], 'stale_rev')

                # Owner-gated kill_panes rejects wrong client (P0-3)
                kp_bad = remote_helper.dispatch(
                    ['remote_helper.py', 'kill_panes'],
                    json.dumps({'ws_id': 'wsA', 'sessions': ['kmux_wsA_p1'], 'client_id': 'cid-other'}),
                )
                self.assertFalse(kp_bad['ok'])
                self.assertEqual(kp_bad['error'], 'taken_over')

                # Atomic transfer_panes moves kmux_wsA_p1 from wsA to wsB and DELETES empty wsA even though kmux_wsA_p1 is still live! (P0-5)
                ws_b_updated = manifest.make_initial_workspace('Beta', 'cid-1', 'mac', ws_id='wsB')
                ws_b_updated['tabs'].append({
                    'title': 'moved',
                    'layout_name': 'splits:split_axis=vertical',
                    'layout_state': manifest.default_single_pane_layout(1),
                    'active_pane_id': 1,
                    'panes': [{'id': 1, 'shpool_session': 'kmux_wsA_p1', 'cwd': '/tmp'}],
                })
                tr = remote_helper.dispatch(
                    ['remote_helper.py', 'transfer_panes'],
                    json.dumps({
                        'src_ws_id': 'wsA',
                        'dst_ws_id': 'wsB',
                        'sessions': ['kmux_wsA_p1'],
                        'client_id': 'cid-1',
                        'dst_payload': ws_b_updated,
                    }),
                )
                self.assertTrue(tr['ok'])
                self.assertTrue(tr['src_deleted'])
                self.assertFalse(os.path.exists(os.path.join(ws_dir, 'wsA.json')))

                # resolve_memberships maps kmux_wsA_p1 strictly to wsB (manifest truth, not PTY prefix!)
                mem = remote_helper.dispatch(['remote_helper.py', 'resolve_memberships'])
                self.assertTrue(mem['ok'])
                self.assertEqual(mem['memberships']['kmux_wsA_p1']['ws_id'], 'wsB')

            # delete_if_owner FAILS CLOSED when zmx list fails (P0-6 #9.10)
            with mock.patch.dict(os.environ, {'KITTY_MUX_WORKSPACES_DIR': ws_dir, 'KITTY_MUX_ZMX_BIN': fail_zmx}):
                d_fail = remote_helper.dispatch(['remote_helper.py', 'delete_if_owner', 'wsB', 'cid-1'])
                self.assertFalse(d_fail['ok'])
                self.assertEqual(d_fail['error'], 'zmx_unavailable')
                self.assertTrue(os.path.exists(os.path.join(ws_dir, 'wsB.json')))

    def test_p0_6_splits_group_id_divergence_and_zoomed_stack_serialization(self) -> None:
        # Kitty 0.51: WindowGroup ids (9, 10, 11) diverge from Window ids (10, 11, 12)
        w1 = types.SimpleNamespace(id=10, destroyed=False, user_vars={}, created_in_session_name='dev:w1',
                                   child=types.SimpleNamespace(argv=['/usr/bin/python3', remote_context._SSH_SCRIPT_REALPATH, '--session=kmux_w1_p1', '--ws-id=w1', 'dev']))
        w2 = types.SimpleNamespace(id=11, destroyed=False, user_vars={}, created_in_session_name='dev:w1',
                                   child=types.SimpleNamespace(argv=['/usr/bin/python3', remote_context._SSH_SCRIPT_REALPATH, '--session=kmux_w1_p2', '--ws-id=w1', 'dev']))
        w3 = types.SimpleNamespace(id=12, destroyed=False, user_vars={}, created_in_session_name='dev:w1',
                                   child=types.SimpleNamespace(argv=['/usr/bin/python3', remote_context._SSH_SCRIPT_REALPATH, '--session=kmux_w1_p3', '--ws-id=w1', 'dev']))

        class _FakeWindowList(list):
            def __init__(self, wins, groups):
                super().__init__(wins)
                self.groups = groups

        groups = [
            types.SimpleNamespace(id=9, windows=[w1]),
            types.SimpleNamespace(id=10, windows=[w2]),
            types.SimpleNamespace(id=11, windows=[w3]),
        ]
        splits_layout = types.SimpleNamespace(
            name='splits',
            layout_state=lambda: {
                'pairs': {'horizontal': False, 'one': 9, 'two': {'horizontal': True, 'one': 10, 'two': 11, 'bias': 0.4}},
                'opts': {'split_axis': 'vertical', 'equalize_on_window_close': 'n', 'proportional': 'n'},
            },
        )
        stack_layout = types.SimpleNamespace(name='stack')

        # Zoomed in stack layout while Splits lives in tab._used_layouts!
        tab = types.SimpleNamespace(
            id=1,
            name='code',
            created_in_session_name='dev:w1',
            windows=_FakeWindowList([w1, w2, w3], groups),
            active_window=w2,
            current_layout=stack_layout,
            _current_layout_name='stack',
            _used_layouts={'splits:split_axis=vertical': splits_layout, 'stack': stack_layout},
            enabled_layouts=('splits:split_axis=vertical', 'stack'),
        )
        tm = types.SimpleNamespace(os_window_id=1, tabs=[tab], active_tab=tab)
        ws_meta = {
            'host': 'dev', 'ws_id': 'w1', 'ws_name': 'Dev',
            'client_id': 'c1', 'owner_host': 'mac', 'generation': 2, 'rev': 3,
            'next_pane_seq': 4, 'session_name': 'dev:w1',
        }
        payload = mux.serialize_tab_manager_to_workspace(tm, ws_meta, registry)
        self.assertIsNotNone(payload)
        t0 = payload['tabs'][0]
        self.assertEqual(t0['layout_name'], 'stack')
        expected_pairs = {'horizontal': False, 'one': 1, 'two': {'horizontal': True, 'one': 2, 'two': 3, 'bias': 0.4}}
        self.assertEqual(t0['layout_state']['pairs'], expected_pairs)
        self.assertIn('other_layouts', t0['layout_state'])
        self.assertEqual(t0['layout_state']['other_layouts']['splits:split_axis=vertical']['pairs'], expected_pairs)
        self.assertEqual(t0['layout_state']['last_used_layout'], 'splits:split_axis=vertical')

        # Survives validate_manifest and prune_dead_panes!
        pruned = manifest.prune_dead_panes(payload, {'kmux_w1_p1', 'kmux_w1_p3'})
        self.assertEqual(pruned['tabs'][0]['layout_state']['other_layouts']['splits:split_axis=vertical']['pairs'],
                         {'horizontal': False, 'one': 1, 'two': 3})

    def test_p0_6_ws_sync_single_flight_max_wait_backoff_and_durable_desired_set(self) -> None:
        w1 = types.SimpleNamespace(id=20, destroyed=False, user_vars={}, created_in_session_name='dev:w1',
                                   child=types.SimpleNamespace(argv=['/usr/bin/python3', remote_context._SSH_SCRIPT_REALPATH, '--session=kmux_w1_p1', '--ws-id=w1', 'dev']))
        tab = types.SimpleNamespace(id=1, name='t', created_in_session_name='dev:w1', windows=[w1], active_window=w1)
        tm = types.SimpleNamespace(os_window_id=1, tabs=[tab], active_tab=tab)
        boss = types.SimpleNamespace(os_window_map={1: tm}, all_tab_managers=[tm])
        registry.register_os_window_workspace(
            1, host='dev', ws_id='w1', ws_name='Dev', client_id='c1', owner_host='mac', generation=1
        )

        # Spinner titles every 0.5s MUST still save once MAX_WAIT_SECS (6.0s) is reached!
        ws_sync.schedule_save(boss, 1, session_name='dev:w1')
        slot = ws_sync._STORE.slots[('dev', 'w1')]
        slot.first_dirty_at = 100.0
        slot.last_dirty_at = 106.0  # < 1.5s ago, but 6.5s since first_dirty_at!

        calls: list[dict] = []

        def fake_save(_host, payload, _cid, **_kw):
            calls.append(payload)
            if len(calls) == 1:
                return (False, {}, 'network blip')
            return (True, {'ok': True, 'rev': 2}, '')

        with mock.patch.object(mux, 'save_workspace', side_effect=fake_save):
            with mock.patch.object(mainthread, 'run_async', side_effect=lambda fn, cb, **kw: cb(fn(), None)):
                launched = ws_sync.process_save_tick(boss, now=106.5)
                self.assertEqual(launched, 1)
                # Failed save MUST NOT record last_saved_sig and MUST keep slot dirty with backoff!
                self.assertEqual(slot.last_saved_sig, '')
                self.assertTrue(slot.dirty)
                self.assertGreater(slot.backoff_until, 0.0)

                # Before backoff expires -> does not retry
                self.assertEqual(ws_sync.process_save_tick(boss, now=slot.backoff_until - 0.5), 0)
                # After backoff expires -> retries and succeeds, storing last_saved_sig and updating rev!
                self.assertEqual(ws_sync.process_save_tick(boss, now=slot.backoff_until + 2.0), 1)
                self.assertNotEqual(slot.last_saved_sig, '')
                self.assertEqual(registry.get_os_window_workspace(1, 'dev:w1')['rev'], 2)

        # Durable desired-set open-workspaces snapshot survives transient network failure on auto-reattach!
        ws_sync.save_desired_open_workspaces()
        registry.unregister_os_window_workspace(1, 'dev:w1')
        ws_sync.reset_for_tests()
        with mock.patch.object(mux, 'claim_workspace', return_value=(None, 'ssh unreachable')):
            with mock.patch.object(mainthread, 'run_async', side_effect=lambda fn, cb, **kw: cb(fn(), None)):
                with mock.patch.object(ws_sync.plugins, 'notify'):
                    pending = ws_sync.begin_startup_auto_reattach(boss)
        self.assertEqual(pending, 1)
        # Desired set on disk STILL retains dev:w1 (NOT deleted before claim succeeded!)
        saved_rows = ws_sync._read_desired_open_workspaces()
        self.assertEqual(len(saved_rows), 1)
        self.assertEqual(saved_rows[0]['ws_id'], 'w1')

    def test_p0_4_kmux_checks_rc_first_and_never_claims_out_of_process(self) -> None:
        with mock.patch.object(kmux, '_check_kitty_rc', return_value=(False, 'Not running inside Kitty')):
            with mock.patch.object(mux, 'claim_workspace') as m_claim, mock.patch.object(mux, 'create_workspace') as m_create:
                ok1, err1 = kmux.open_workspace_in_kitty('devbox', 'ws1')
                ok2, err2 = kmux.create_workspace_in_kitty('devbox', 'work')
        self.assertFalse(ok1)
        self.assertFalse(ok2)
        self.assertIn('Kitty', err1)
        m_claim.assert_not_called()
        m_create.assert_not_called()

        # When RC is reachable, dispatches intent ONLY to Kitty (attach_workspace / move_workspace_os_window)
        with mock.patch.object(kmux, '_check_kitty_rc', return_value=(True, '')):
            with mock.patch.object(kmux, '_kitty_action', return_value=(True, '')) as m_act:
                with mock.patch.object(mux, 'claim_workspace') as m_claim2:
                    ok3, _ = kmux.open_workspace_in_kitty('devbox', 'ws1', target_os_wid='3')
                    ok4, _ = kmux.open_workspace_in_kitty(
                        'devbox', 'ws1', target_os_wid='4', force_move=True, src_os_wid=1, session_name='devbox:ws1'
                    )
        self.assertTrue(ok3 and ok4)
        m_claim2.assert_not_called()
        self.assertEqual(m_act.call_args_list[0][0][0], ['attach_workspace', 'devbox', 'ws1', '3'])
        self.assertEqual(m_act.call_args_list[1][0][0], ['move_workspace_os_window', '1', 'devbox:ws1', '4'])

    def test_p0_9_resurrect_safe_argv_vs_lossy_ps_args(self) -> None:
        fake_cfg = {
            'resurrect': {
                'enabled': True,
                'commands': ['aider', 'nvim'],
                'overrides': {},
            }
        }
        with mock.patch.object(mux_config, 'load_config', return_value=fake_cfg):
            # Lossless argv from /proc/<pid>/cmdline quotes shell metacharacters safely!
            safe = mux_config.resolve_resurrect_command(
                'aider',
                'aider --message add tests; touch x',
                argv=['aider', '--message', 'add tests; touch x'],
            )
            self.assertEqual(safe, "aider --message 'add tests; touch x'")

            # Lossy ps args string WITHOUT lossless argv falls back strictly to bare argv0 (NEVER eval'ing '; touch x'!)
            fallback = mux_config.resolve_resurrect_command(
                'aider',
                'aider --message add tests; touch x',
            )
            self.assertEqual(fallback, 'aider')

    def test_resurrect_override_args_placeholder_forwarding(self) -> None:
        fake_cfg = {
            'resurrect': {
                'enabled': True,
                'commands': [],
                'overrides': {
                    'docs': 'docs-dash {args}',
                    're:--special-flag': 'tool-wrap {args}',
                },
            }
        }
        with mock.patch.object(mux_config, 'load_config', return_value=fake_cfg):
            # Exact override forwards lossless argv[1:] with shell quoting
            self.assertEqual(
                mux_config.resolve_resurrect_command(
                    'docs_bin',
                    'docs --doc abc123',
                    argv=['docs', '--doc', 'abc123'],
                ),
                'docs-dash --doc abc123',
            )
            # No extra args -> clean command with no trailing space
            self.assertEqual(
                mux_config.resolve_resurrect_command('docs_bin', 'docs', argv=['docs']),
                'docs-dash',
            )
            # Shell metacharacters in lossless argv[1:] are individually quoted
            self.assertEqual(
                mux_config.resolve_resurrect_command(
                    'docs_bin',
                    'docs --doc a; touch x',
                    argv=['docs', '--doc', 'a; touch x'],
                ),
                "docs-dash --doc 'a; touch x'",
            )
            # Lossy ps string WITHOUT lossless argv NEVER forwards args (P0-9)
            self.assertEqual(
                mux_config.resolve_resurrect_command('docs_bin', 'docs --doc a; touch x'),
                'docs-dash',
            )
            # Control chars in argv[1:] drop args safely
            self.assertEqual(
                mux_config.resolve_resurrect_command(
                    'docs_bin', 'docs --doc bad', argv=['docs', '--doc', 'bad\narg'],
                ),
                'docs-dash',
            )
            # Regex override also supports {args}
            self.assertEqual(
                mux_config.resolve_resurrect_command(
                    'proc', 'proc --special-flag 42', argv=['proc', '--special-flag', '42'],
                ),
                'tool-wrap --special-flag 42',
            )
            # Interpreter script launched via `exec -a docs bash /path/to/docs.sh ...` strips script path token
            self.assertEqual(
                mux_config.resolve_resurrect_command(
                    'bash',
                    'docs /opt/docs/docs_dash.sh --doc abc123',
                    argv=['docs', '/opt/docs/docs_dash.sh', '--doc', 'abc123'],
                ),
                'docs-dash --doc abc123',
            )
            self.assertEqual(
                mux_config.resolve_resurrect_command(
                    'bash',
                    'docs /opt/docs/docs_dash.sh',
                    argv=['docs', '/opt/docs/docs_dash.sh'],
                ),
                'docs-dash',
            )
            # Regex override matching interpreter script path strips the script path token too
            fake_cfg['resurrect']['overrides']['re:my_tool\\.sh'] = 'my-tool {args}'
            self.assertEqual(
                mux_config.resolve_resurrect_command(
                    'bash',
                    'bash /opt/bin/my_tool.sh --flag 1',
                    argv=['bash', '/opt/bin/my_tool.sh', '--flag', '1'],
                ),
                'my-tool --flag 1',
            )
            # Explicit interpreter override keeps the script path argument intact
            fake_cfg['resurrect']['overrides']['python3'] = 'uv run python {args}'
            self.assertEqual(
                mux_config.resolve_resurrect_command(
                    'python3',
                    'python3 /opt/app.py --port 8080',
                    argv=['python3', '/opt/app.py', '--port', '8080'],
                ),
                'uv run python /opt/app.py --port 8080',
            )

    def test_p0_5_move_workspace_to_os_window_moves_live_tabs_without_claim(self) -> None:
        w1 = types.SimpleNamespace(id=30, destroyed=False, user_vars={}, created_in_session_name='dev:w1',
                                   child=types.SimpleNamespace(argv=['/usr/bin/python3', remote_context._SSH_SCRIPT_REALPATH, '--session=kmux_w1_p1', '--ws-id=w1', 'dev']))
        t1 = types.SimpleNamespace(id=100, created_in_session_name='dev:w1', windows=[w1])
        src_tm = types.SimpleNamespace(os_window_id=1, tabs=[t1], active_tab=t1, mark_tab_bar_dirty=lambda: None)
        dst_tm = types.SimpleNamespace(os_window_id=2, tabs=[], active_tab=None, set_active_tab=lambda t: None, mark_tab_bar_dirty=lambda: None)
        moved_calls: list[tuple] = []

        def fake_move_tab(tab_obj, dst_ow):
            moved_calls.append((tab_obj.id, dst_ow))
            src_tm.tabs.remove(tab_obj)
            dst_tm.tabs.append(tab_obj)
            return tab_obj

        boss = types.SimpleNamespace(
            os_window_map={1: src_tm, 2: dst_tm},
            all_tab_managers=[src_tm, dst_tm],
            _move_tab_to=fake_move_tab,
        )
        registry.register_os_window_workspace(
            1, host='dev', ws_id='w1', ws_name='Dev', client_id='c1', owner_host='mac', generation=3
        )
        with mock.patch.object(mux, 'claim_workspace') as m_claim:
            with mock.patch.dict(sys.modules, {'kitty': types.SimpleNamespace(fast_data_types=types.SimpleNamespace(focus_os_window=lambda _ow: None)),
                                               'kitty.fast_data_types': types.SimpleNamespace(focus_os_window=lambda _ow: None)}):
                res_ow = mux.move_workspace_to_os_window(boss, 1, 2, 'dev:w1', registry)
        self.assertEqual(res_ow, 2)
        self.assertEqual(moved_calls, [(100, 2)])
        m_claim.assert_not_called()
        self.assertEqual(registry.find_workspace('dev', 'w1'), (2, 'dev:w1'))

    def test_d4_kmux_ctl_does_not_retry_next_socket_after_connect_succeeded(self) -> None:
        # First socket accepts connection then closes without replying (or times out):
        # kmux_ctl MUST NOT fall through and re-send the request to the second socket!
        with tempfile.TemporaryDirectory() as td:
            s1_path = os.path.join(td, 's1.sock')
            s2_path = os.path.join(td, 's2.sock')
            s2_hit = [0]

            srv1 = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv1.bind(s1_path)
            srv1.listen(2)

            srv2 = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv2.bind(s2_path)
            srv2.listen(2)

            def serve1() -> None:
                c, _ = srv1.accept()
                try:
                    c.recv(4096)
                    # Sleep longer than client timeout to trigger post-send socket timeout
                    time.sleep(0.3)
                finally:
                    c.close()
                    srv1.close()

            def serve2() -> None:
                srv2.settimeout(0.5)
                try:
                    c, _ = srv2.accept()
                    s2_hit[0] += 1
                    c.sendall(b'{"ok":true}\n')
                    c.close()
                except socket.timeout:
                    pass
                finally:
                    srv2.close()

            t1 = threading.Thread(target=serve1, daemon=True)
            t2 = threading.Thread(target=serve2, daemon=True)
            t1.start()
            t2.start()
            with mock.patch.object(kmux_ctl, '_candidate_ctl_socks', return_value=[s1_path, s2_path]):
                res = kmux_ctl._rpc_call({'op': 'new_tab'}, timeout=0.1)
            t1.join(timeout=2.0)
            t2.join(timeout=2.0)
        self.assertFalse(res['ok'])
        self.assertEqual(s2_hit[0], 0)


if __name__ == '__main__':
    unittest.main()
