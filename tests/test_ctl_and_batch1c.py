"""Tests for Batch 1c (C-1..C-7) and P0-7 / P1-5 (ctl_server & kmux_ctl)."""

from __future__ import annotations

import importlib
import json
import os
import socket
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
from kitty_mux import kmux
from kitty_mux import kmux_ctl
from kitty_mux import mainthread
from kitty_mux import manifest
from kitty_mux import registry
from kitty_mux import remote_context


class TestBatch1c(unittest.TestCase):
    def setUp(self) -> None:
        registry.reset_for_tests()
        mainthread.reset_for_tests()
        ctl_server.reset_for_tests()

    def tearDown(self) -> None:
        ctl_server.reset_for_tests()
        registry.reset_for_tests()
        mainthread.reset_for_tests()

    def test_c1_macos_python_framework_argv_and_pre_exec_cmdline(self) -> None:
        # macOS `/usr/bin/python3` re-execs `.../Python3.framework/.../MacOS/Python`
        mac_argv = [
            '/Library/Developer/CommandLineTools/Library/Frameworks/Python3.framework/Versions/3.9/Resources/Python.app/Contents/MacOS/Python',
            '-u',
            remote_context._SSH_SCRIPT_REALPATH,
            '--session=kmux_w1_p1',
            '--ws-id=w1',
            '--',
            'devbox',
        ]
        # Pre-exec child.cmdline is still Kitty's own argv; child.argv has the real launch argv!
        win = types.SimpleNamespace(
            id=11,
            os_window_id=1,
            created_in_session_name='devbox:w1',
            user_vars={},
            destroyed=False,
            child=types.SimpleNamespace(
                argv=mac_argv,
                cmdline=['/Applications/kitty.app/Contents/MacOS/kitty'],
                foreground_cmdline=[],
                foreground_processes=[],
            ),
            cmdline=['/Applications/kitty.app/Contents/MacOS/kitty'],
        )
        ident = registry.resolve_pane_identity(win)
        self.assertIsNotNone(ident)
        self.assertEqual(ident['host'], 'devbox')
        self.assertEqual(ident['session'], 'kmux_w1_p1')
        self.assertEqual(ident['ws_id'], 'w1')

        # Unpopulated child.argv (pre-spawn) must NOT be negative-cached
        win_early = types.SimpleNamespace(
            id=12,
            os_window_id=1,
            user_vars={},
            destroyed=False,
            child=types.SimpleNamespace(argv=[], cmdline=['/Applications/kitty.app/Contents/MacOS/kitty']),
        )
        self.assertIsNone(registry.resolve_pane_identity(win_early))
        win_early.child.argv = mac_argv
        ident2 = registry.resolve_pane_identity(win_early)
        self.assertIsNotNone(ident2)
        self.assertEqual(ident2['host'], 'devbox')

    def test_c2_kmux_tree_snapshot_hit_miss_and_panel_kitty_pid(self) -> None:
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
                    # Launch cmdline still has SOURCE ws aaa111, but registry snapshot moved it to bbb222!
                    'cmdline': ['/usr/bin/python3', remote_context._SSH_SCRIPT_REALPATH, '--session=kmux_aaa111_p1', '--ws-id=aaa111', 'devbox'],
                    'user_vars': {'shpool_ws_name': 'prod'},
                }],
            }],
        }]
        fake_ls = mock.Mock(returncode=0, stdout=json.dumps(ls_payload), stderr='')

        with tempfile.TemporaryDirectory() as td:
            snap_path = os.path.join(td, 'registry-9999.json')
            with open(snap_path, 'w', encoding='utf-8') as f:
                json.dump({
                    'version': 1,
                    'kitty_pid': 9999,
                    'session_token': 'tok1',
                    'updated_at': time.time(),
                    'workspaces': [{'os_wid': 7, 'session_name': 'devbox:bbb222', 'host': 'devbox', 'ws_id': 'bbb222', 'ws_name': 'prod', 'detached': False}],
                    'panes': {'501': {'host': 'devbox', 'session': 'kmux_aaa111_p1', 'ws_id': 'bbb222', 'ws_name': 'prod', 'is_placeholder': False}},
                }, f)

            # Even when $KITTY_PID is the panel's own PID (11111), explicit registry_file + parent_kitty_pid=9999 hits!
            with mock.patch.dict(os.environ, {'KITTY_PID': '11111'}):
                with mock.patch.object(kmux.subprocess, 'run', return_value=fake_ls):
                    groups, err, warn = kmux.query_host_tree(
                        current_os_wid=7,
                        registry_file=snap_path,
                        registry_token='tok1',
                        parent_kitty_pid=9999,
                    )
            self.assertIsNone(err)
            self.assertIsNone(warn)
            sessions = [s for g in groups for s in g.get('sessions', [])]
            self.assertEqual(len(sessions), 1)
            self.assertEqual(sessions[0]['ws_id'], 'bbb222')
            self.assertEqual(sessions[0]['ws_name'], 'prod')
            self.assertTrue(sessions[0]['snapshot_verified'])

            # Missing/stale snapshot returns warning SEPARATELY from tree_error + snapshot_verified=False (D-2)
            with mock.patch.dict(os.environ, {'KITTY_PID': '11111'}):
                with mock.patch.object(kmux.subprocess, 'run', return_value=fake_ls):
                    groups2, err2, warn2 = kmux.query_host_tree(
                        current_os_wid=7,
                        registry_file=os.path.join(td, 'missing.json'),
                        parent_kitty_pid=9999,
                    )
            self.assertIsNone(err2)
            self.assertIsNotNone(warn2)
            sessions2 = [s for g in groups2 for s in g.get('sessions', [])]
            self.assertFalse(sessions2[0]['snapshot_verified'])

    def test_c3_cross_version_store_reload_migration(self) -> None:
        # Simulate an older _RegistryStore instance missing newer fields
        old_store = types.SimpleNamespace(
            lock=threading.RLock(),
            client_host='mac',
            client_id='mac-1-old',
            workspaces={(1, 'dev:w1'): {'os_wid': 1, 'host': 'dev', 'ws_id': 'w1', 'session_name': 'dev:w1'}},
            panes={},
        )
        migrated = registry._migrate_store(old_store)
        self.assertEqual(migrated.client_id, 'mac-1-old')
        self.assertIn((1, 'dev:w1'), migrated.workspaces)
        self.assertIsInstance(migrated.unmanaged_panes, set)
        self.assertTrue(migrated.snapshot_enabled)
        self.assertFalse(migrated.quitting)

        old_mt = types.SimpleNamespace(lock=threading.Lock(), queue=mainthread.deque(), inflight=2, timer_id=77)
        migrated_mt = mainthread._migrate_store(old_mt)
        self.assertEqual(migrated_mt.timer_id, 77)
        self.assertEqual(migrated_mt.inflight, 2)
        self.assertEqual(migrated_mt.keepalive, 0)

    def test_c4_at_selection_never_standalone_argv_element(self) -> None:
        ws = manifest.make_initial_workspace('@selection', 'mac-1-ab', 'mac', ws_id='abc123')
        ws['_resurrecting'] = True
        ws['tabs'][0]['panes'][0]['cmd'] = '@selection'
        spec = manifest.build_kitty_session_spec('devbox', ws)
        argv = spec['tabs'][0]['windows'][0]['argv']
        self.assertNotIn('@selection', argv)
        self.assertIn('--resurrect-cmd=@selection', argv)

        rspec = manifest.build_reattach_session_spec('devbox', 'abc123', '@selection', '@first-line-on-screen', 1)
        self.assertNotIn('@selection', rspec['argv'])
        self.assertNotIn('@first-line-on-screen', rspec['argv'])
        self.assertIn('--ws-name=@selection', rspec['argv'])
        self.assertIn('--owner=@first-line-on-screen', rspec['argv'])

    def test_c5_total_sanitizers_hostile_numbers_surrogates_empty_tabs_dup_pairs(self) -> None:
        ws = manifest.make_initial_workspace('dev', 'cid', 'mac', ws_id='abc123')
        ws['generation'] = float('inf')
        ws['updated_at'] = 'not-a-float'
        ws['active_tab_idx'] = float('nan')
        ws['tabs'][0]['title'] = 'bad\ud800surrogate'
        ws['tabs'][0]['active_pane_id'] = float('inf')
        ws['tabs'][0]['layout_state'] = {
            'class': 'Splits',
            'pairs': {'horizontal': True, 'one': 1, 'two': 1},
        }
        # Trailing empty tab must be dropped
        ws['tabs'].append({'title': 'empty', 'layout_name': 'splits', 'panes': []})

        clean = manifest.validate_manifest(ws)
        self.assertEqual(len(clean['tabs']), 1)
        self.assertEqual(clean['generation'], 1)
        self.assertEqual(clean['updated_at'], 0.0)
        # UTF-8 encoding of sanitized title must succeed
        clean['tabs'][0]['title'].encode('utf-8')
        # Duplicate leaf {one:1, two:1} collapsed to single leaf
        self.assertEqual(clean['tabs'][0]['layout_state']['pairs'], {'horizontal': False, 'one': 1})

        # List row with non-list tabs & inf generation never raises
        row = manifest.sanitize_workspace_list_row({
            'id': 'abc123',
            'generation': float('inf'),
            'updated_at': ['bad'],
            'tabs': 'not-a-list',
        })
        self.assertIsNotNone(row)
        self.assertEqual(row['tabs'], [])
        self.assertEqual(row['generation'], 0)

    def test_c6_transfer_preserves_placeholder_and_plain_local_not_stored(self) -> None:
        # Moving a managed pane into destination workspace updates ws_id/ws_name cleanly
        managed_win = types.SimpleNamespace(
            id=887, os_window_id=1, created_in_session_name='dev:a', user_vars={}, destroyed=False,
            child=types.SimpleNamespace(argv=['/usr/bin/python3', remote_context._SSH_SCRIPT_REALPATH, '--session=kmux_a_p1', '--ws-id=a', 'dev']),
        )
        registry.register_pane(887, host='dev', session='kmux_a_p1', ws_id='a', ws_name='A')
        registry.transfer_panes_workspace([managed_win], dst_host='dev', dst_ws_id='b', dst_ws_name='B', dst_session_name='dev:b')
        ident_after = registry.get_pane_identity(887)
        self.assertIsNotNone(ident_after)
        self.assertEqual(ident_after['ws_id'], 'b')
        self.assertEqual(managed_win.created_in_session_name, 'dev:b')

        # Plain local window moved to local must NOT create an empty pane record
        local_win = types.SimpleNamespace(
            id=888, os_window_id=1, created_in_session_name='', user_vars={}, destroyed=False,
            child=types.SimpleNamespace(argv=['/bin/zsh']),
        )
        registry.transfer_panes_workspace([local_win], dst_session_name='__local__')
        self.assertIsNone(registry.get_pane_identity(888))

    def test_p0_7_ctl_timer_count_stays_one_across_reload(self) -> None:
        timers: dict[int, object] = {}
        next_tid = [1]

        def fake_add(cb, interval, rep):
            tid = next_tid[0]
            next_tid[0] += 1
            timers[tid] = cb
            return tid

        def fake_rem(tid):
            timers.pop(tid, None)

        boss = types.SimpleNamespace(all_tab_managers=[], window_id_map={})
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.dict(os.environ, {'KITTY_MUX_STATE_DIR': td}):
                with mock.patch.object(mainthread, '_get_kitty_loop_hooks', return_value=(fake_add, fake_rem, lambda: None)):
                    ctl_server.sync_servers_for_boss(boss)
                    self.assertEqual(len(timers), 1)
                    tid1 = ctl_server.active_timer_id()
                    # Repeated sync keeps single unified mainthread timer
                    ctl_server.sync_servers_for_boss(boss)
                    self.assertEqual(len(timers), 1)
                    self.assertEqual(ctl_server.active_timer_id(), tid1)

                    importlib.reload(ctl_server)
                    self.assertEqual(ctl_server.active_timer_id(), tid1)
                    ctl_server.sync_servers_for_boss(boss)
                    self.assertEqual(len(timers), 1)
                    ctl_server.stop_all_servers()
                    self.assertEqual(len(timers), 0)

    def test_p0_7_cancelled_pending_entry_never_executes_and_waiter_reports_real_exit_code(self) -> None:
        executed = [0]

        def slow_op(_boss):
            executed[0] += 1
            return {'ok': True}

        boss = types.SimpleNamespace(all_tab_managers=[], window_id_map={})
        ctl_server._STORE.boss_ref[0] = boss
        res_box: list[tuple] = []

        def caller() -> None:
            with mock.patch.object(mainthread, '_get_kitty_loop_hooks', return_value=(None, None, lambda: None)):
                res_box.append(ctl_server._run_on_main_thread(boss, slow_op, timeout=0.05))

        t = threading.Thread(target=caller)
        t.start()
        t.join(timeout=2.0)
        self.assertEqual(res_box[0][0], False)
        # Draining after caller timed out must skip the cancelled entry!
        mainthread.drain()
        self.assertEqual(executed[0], 0)

        # Waiter lifecycle reports real child_exit_code
        waiter = ctl_server._Waiter('tok-exit')
        waiter.window_id = 777
        ctl_server._STORE.waiters['tok-exit'] = waiter
        closed_win = types.SimpleNamespace(id=777, child_exit_code=42)
        ctl_server.notify_window_closed(closed_win)
        self.assertTrue(waiter.event.is_set())
        self.assertEqual(waiter.exit_code, 42)

    def test_p0_7_and_p1_5_validation_strict_host_and_close_refusal(self) -> None:
        # Validation rejects string cmd and invalid bias BEFORE any side effects
        v1, err1 = ctl_server._validate_launch_request('split', {'cmd': 'ls -la'})
        self.assertIsNone(v1)
        self.assertIn('list', err1)
        v2, err2 = ctl_server._validate_launch_request('split', {'bias': 150})
        self.assertIsNone(v2)
        self.assertIn('bias', err2)

        # Strict host matching never equates user@host with host
        self.assertFalse(ctl_server._host_matches('user@devbox', 'devbox'))
        self.assertTrue(ctl_server._host_matches('devbox', 'devbox'))

        # Close without target or resolved caller refuses instead of closing candidates[0]
        registry.register_pane(10, host='devbox', session='s1')
        w1 = types.SimpleNamespace(id=10, destroyed=False, user_vars={})
        tab = types.SimpleNamespace(id=1, windows=[w1])
        tm = types.SimpleNamespace(os_window_id=1, tabs=[tab])
        closed_calls: list = []
        boss = types.SimpleNamespace(
            all_tab_managers=[tm],
            window_id_map={10: w1},
            active_window=w1,
            close_windows_no_confirm=lambda ws: closed_calls.extend(ws),
        )
        res = ctl_server._handle_request_on_main(boss, 'devbox', {'op': 'close'})
        self.assertFalse(res['ok'])
        self.assertEqual(closed_calls, [])

    def test_p1_5_kmux_ctl_socket_ordering_and_macos_xdg_runtime_dir(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p_old = os.path.join(td, 'kmux-ctl-9876-local.sock')
            p_new = os.path.join(td, 'kmux-ctl-12345-local.sock')
            for p in (p_old, p_new):
                with open(p, 'w', encoding='utf-8') as f:
                    f.write('')
            os.utime(p_old, (1000, 1000))
            os.utime(p_new, (2000, 2000))

            with mock.patch.dict(os.environ, {'KITTY_MUX_STATE_DIR': td, 'KMUX_CTL_SOCK': '', 'XDG_RUNTIME_DIR': '', 'KITTY_PID': '', 'KITTY_LISTEN_ON': ''}):
                cands = kmux_ctl._candidate_ctl_socks()
            self.assertEqual(cands[0], p_new)
            self.assertEqual(cands[1], p_old)

        with mock.patch.object(kmux_ctl.sys, 'platform', 'darwin'):
            with mock.patch.dict(os.environ, {}, clear=True):
                env = kmux_ctl._zmx_env()
                self.assertNotIn('XDG_RUNTIME_DIR', env)

    def test_pane_vars_persistence_and_replay(self) -> None:
        from kitty_mux import ssh as mux_ssh
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.dict(os.environ, {'KITTY_MUX_PANE_VARS_DIR': td, 'ZMX_SESSION': 'kmux_abc_p9'}):
                # Durable badge var is persisted even when Kitty ctl socket is absent
                kmux_ctl._persist_pane_var('kmux_abc_p9', 'pin_badge', '3')
                kmux_ctl._persist_pane_var('kmux_abc_p9', 'tab_badge', 'hi')
                # Transient agent_status is NOT persisted
                kmux_ctl._persist_pane_var('kmux_abc_p9', 'agent_status', 'done')
                # Path traversal session name is rejected
                kmux_ctl._persist_pane_var('../escape', 'pin_badge', '9')
                self.assertFalse(os.path.exists(os.path.join(os.path.dirname(td), 'escape.json')))

                pv_file = os.path.join(td, 'kmux_abc_p9.json')
                self.assertTrue(os.path.isfile(pv_file))
                with open(pv_file, encoding='utf-8') as f:
                    saved = json.load(f)
                self.assertEqual(saved, {'pin_badge': '3', 'tab_badge': 'hi'})

                # Local replay emits OSC 1337 vars when session is live
                emitted: list[tuple[str, str]] = []
                with mock.patch.object(mux_ssh, '_emit_kitty_user_var', side_effect=lambda k, v: emitted.append((k, v))):
                    mux_ssh._replay_local_pane_vars('kmux_abc_p9', already_live=True)
                self.assertEqual(dict(emitted), {'pin_badge': '3', 'tab_badge': 'hi'})

                # Clearing keys deletes the file once empty
                kmux_ctl._persist_pane_var('kmux_abc_p9', 'pin_badge', '')
                kmux_ctl._persist_pane_var('kmux_abc_p9', 'tab_badge', '')
                self.assertFalse(os.path.exists(pv_file))

                # Dead session replay prunes stale file instead of emitting
                kmux_ctl._persist_pane_var('kmux_abc_p9', 'pin_badge', '7')
                self.assertTrue(os.path.isfile(pv_file))
                emitted.clear()
                with mock.patch.object(mux_ssh, '_emit_kitty_user_var', side_effect=lambda k, v: emitted.append((k, v))):
                    mux_ssh._replay_local_pane_vars('kmux_abc_p9', already_live=False)
                self.assertEqual(emitted, [])
                self.assertFalse(os.path.exists(pv_file))

        # Remote _build_ssh_cmd includes live-only pane-vars replay snippet
        cmd = mux_ssh._build_ssh_cmd('/usr/bin/ssh', 'devbox', 'kmux_abc_p9', False, None, 5)
        joined = ' '.join(cmd)
        self.assertIn('.local/state/kitty-mux/pane-vars/$KMUX_SESSION.json', joined)
        self.assertIn('SetUserVar=', joined)

    def test_managed_command_launch_edge_bias_and_new_tab_focus(self) -> None:
        # 1. Validation: split/new_tab with cmd stays managed unless ephemeral/wait/control-chars/too-long
        v_split, err = ctl_server._validate_launch_request(
            'split',
            {'cmd': ['/usr/bin/nvim', '-c', 'echo "hi"', '/tmp/a.rs'], 'env': {'FOO': 'bar baz'}},
        )
        self.assertEqual(err, '')
        self.assertIsNotNone(v_split)
        self.assertFalse(v_split['ephemeral'])

        v_tab, err = ctl_server._validate_launch_request('new_tab', {'cmd': ['/usr/bin/nvim', '/tmp/a.rs']})
        self.assertEqual(err, '')
        self.assertFalse(v_tab['ephemeral'])

        v_wait, err = ctl_server._validate_launch_request('split', {'cmd': ['/bin/true'], 'wait': True})
        self.assertEqual(err, '')
        self.assertTrue(v_wait['ephemeral'])

        v_eph, err = ctl_server._validate_launch_request('split', {'cmd': ['/bin/true'], 'ephemeral': True})
        self.assertEqual(err, '')
        self.assertTrue(v_eph['ephemeral'])

        v_ovl, err = ctl_server._validate_launch_request('overlay', {'cmd': ['/usr/bin/nvim']})
        self.assertEqual(err, '')
        self.assertFalse(v_ovl['ephemeral'])

        v_ovl_wait, err = ctl_server._validate_launch_request('overlay', {'cmd': ['/usr/bin/nvim'], 'wait': True})
        self.assertEqual(err, '')
        self.assertTrue(v_ovl_wait['ephemeral'])

        v_ovl_eph, err = ctl_server._validate_launch_request('overlay', {'cmd': ['/usr/bin/nvim'], 'ephemeral': True})
        self.assertEqual(err, '')
        self.assertTrue(v_ovl_eph['ephemeral'])

        v_ctrl, err = ctl_server._validate_launch_request('split', {'cmd': ['python3', '-c', 'a\nb']})
        self.assertEqual(err, '')
        self.assertTrue(v_ctrl['ephemeral'])

        v_huge, err = ctl_server._validate_launch_request(
            'split', {'cmd': ['nvim', 'x' * (manifest.MAX_EXEC_CMD_LEN + 100)]}
        )
        self.assertEqual(err, '')
        self.assertTrue(v_huge['ephemeral'])

        # 2. _build_managed_exec_cmd quotes env and command safely; manifest preserves >1024 chars up to MAX_EXEC_CMD_LEN
        exec_str = ctl_server._build_managed_exec_cmd(
            ['/usr/bin/nvim', '-c', "lua print('ok')", '/tmp/my file.rs'],
            {'REVIEW_ID': '12345', 'BAD-KEY': 'ignored'},
        )
        self.assertIn("export REVIEW_ID=12345", exec_str)
        self.assertNotIn('BAD-KEY', exec_str)
        self.assertIn("exec /usr/bin/nvim -c", exec_str)
        self.assertIn("'/tmp/my file.rs'", exec_str)

        long_exec = 'exec /usr/bin/nvim ' + ' '.join(f'/tmp/file_{i:04d}.rs' for i in range(150))
        self.assertGreater(len(long_exec), 2048)
        self.assertLess(len(long_exec), manifest.MAX_EXEC_CMD_LEN)
        ws = manifest.make_initial_workspace('dev', 'cid', 'mac', ws_id='abc123')
        ws['tabs'][0]['panes'][0]['exec_cmd'] = long_exec
        clean_ws = manifest.validate_manifest(ws)
        self.assertEqual(clean_ws['tabs'][0]['panes'][0]['exec_cmd'], long_exec)

        # 3. _op_launch split with cmd + --edge bottom --bias 55 launches managed zmx pane and applies bias after move
        registry.register_os_window_workspace(
            1,
            host='devbox',
            ws_id='w1',
            ws_name='dev',
            client_id='cid1',
            owner_host='mac',
            session_name='devbox:w1',
        )
        registry.register_pane(10, host='devbox', session='kmux_w1_p1', ws_id='w1', ws_name='dev')

        layout_calls: list[tuple[str, tuple]] = []
        active_wins: list[int] = []
        active_tabs: list[int] = []

        class FakeTab:
            def __init__(self, tid: int, wins: list[object]) -> None:
                self.id = tid
                self.windows = wins
                self.active_window = wins[0] if wins else None
                self.created_in_session_name = 'devbox:w1'
                self.title = ''

            def goto_layout(self, _name: str) -> None:
                pass

            def set_active_window(self, w: object) -> None:
                self.active_window = w
                active_wins.append(getattr(w, 'id', -1))

            def layout_action(self, name: str, args: tuple) -> None:
                layout_calls.append((name, tuple(args)))

            def set_title(self, title: str) -> None:
                self.title = title

        w1 = types.SimpleNamespace(id=10, os_window_id=1, destroyed=False, user_vars={}, created_in_session_name='devbox:w1')
        tab1 = FakeTab(100, [w1])
        w1.tabref = lambda: tab1

        class FakeTM:
            def __init__(self) -> None:
                self.os_window_id = 1
                self.tabs = [tab1]
                self.active_tab = tab1

            def set_active_tab(self, t: object) -> None:
                self.active_tab = t
                active_tabs.append(getattr(t, 'id', -1))

            def mark_tab_bar_dirty(self) -> None:
                pass

        tm = FakeTM()
        boss = types.SimpleNamespace(
            all_tab_managers=[tm],
            os_window_map={1: tm},
            window_id_map={10: w1},
            active_window=w1,
            active_tab=tab1,
        )

        captured_launch_args: list[list[str]] = []
        flushed_saves: list[tuple] = []

        def fake_launch(_boss, launch_args, *, op, target_tab, orig_win, use_os_panel=False, child_death_callback=None):
            captured_launch_args.append(list(launch_args))
            if op == 'new_tab':
                new_tab = FakeTab(200, [])
                nw = types.SimpleNamespace(id=21, os_window_id=1, destroyed=False, user_vars={}, tabref=lambda: new_tab)
                new_tab.windows.append(nw)
                new_tab.active_window = nw
                tm.tabs.append(new_tab)
                boss.window_id_map[21] = nw
                return nw
            nw = types.SimpleNamespace(id=20, os_window_id=1, destroyed=False, user_vars={}, tabref=lambda: tab1)
            tab1.windows.append(nw)
            boss.window_id_map[20] = nw
            return nw

        with mock.patch.object(ctl_server, '_invoke_kitty_launch', side_effect=fake_launch), \
             mock.patch.object(ctl_server, '_flush_workspace_save_from_bg', side_effect=lambda *a: flushed_saves.append(a)), \
             mock.patch.object(ctl_server.ws_sync, 'schedule_save'), \
             mock.patch.object(ctl_server.shpool_state, 'sync_tab_bar_filter'):
            res_split = ctl_server._op_launch(
                boss,
                'devbox',
                'split',
                {
                    'caller_session': 'kmux_w1_p1',
                    'dir': 'down',
                    'edge': 'bottom',
                    'bias': 55,
                    'cwd': '/tmp',
                    'cmd': ['/usr/bin/nvim', '/tmp/foo.rs'],
                    'env': {'REVIEW_ID': '42'},
                },
            )
            self.assertTrue(res_split['ok'])
            self.assertEqual(res_split['session'], 'kmux_w1_p2')
            self.assertIn(('--exec-cmd=' + ctl_server._build_managed_exec_cmd(['/usr/bin/nvim', '/tmp/foo.rs'], {'REVIEW_ID': '42'})), captured_launch_args[0])
            self.assertEqual(layout_calls, [('move_to_screen_edge', ('bottom',)), ('bias', ('55',))])
            ident = registry.get_pane_identity(20)
            self.assertIsNotNone(ident)
            self.assertEqual(ident['session'], 'kmux_w1_p2')
            self.assertIn('exec /usr/bin/nvim', ident['exec_cmd'])

            # 4. _op_launch new_tab activates the newly created tab and creates a managed zmx pane
            res_tab = ctl_server._op_launch(
                boss,
                'devbox',
                'new_tab',
                {
                    'caller_session': 'kmux_w1_p1',
                    'title': 'foo.rs',
                    'cwd': '/tmp',
                    'cmd': ['/usr/bin/nvim', '/tmp/foo.rs'],
                },
            )
            self.assertTrue(res_tab['ok'])
            self.assertEqual(res_tab['session'], 'kmux_w1_p3')
            self.assertIn(200, active_tabs)
            self.assertEqual(tm.active_tab.id, 200)

        # 5. Overlay panel caller_token resolves back to originating window via kmux_caller_wid
        w_other = types.SimpleNamespace(id=5, os_window_id=1, destroyed=False, user_vars={}, created_in_session_name='devbox:w1')
        tab_other = FakeTab(99, [w_other])
        w_other.tabref = lambda: tab_other
        tm.tabs.insert(0, tab_other)
        boss.window_id_map[5] = w_other
        registry.register_pane(5, host='devbox', session='kmux_w1_p9', ws_id='w1', ws_name='dev')

        w_ov = types.SimpleNamespace(
            id=88, os_window_id=9, destroyed=False,
            user_vars={'kmux_ephemeral_panel': '1', 'kmux_caller_wid': '10'},
        )
        tab_ov = FakeTab(900, [w_ov])
        w_ov.tabref = lambda: tab_ov
        tm_ov = types.SimpleNamespace(os_window_id=9, tabs=[tab_ov], active_tab=tab_ov)
        boss.all_tab_managers.append(tm_ov)
        boss.window_id_map[88] = w_ov
        boss.active_window = w_ov
        registry.register_pane(88, host='devbox', session='', pane_token='ov-tok-88', ctl_host='devbox')
        ov_ctx = ctl_server._find_caller_context(boss, 'devbox', caller_token='ov-tok-88', allow_fallback=True)
        self.assertIsNotNone(ov_ctx)
        self.assertEqual(ov_ctx[2].id, 10)

    def test_tab_bias_split_rotation_and_sync(self) -> None:
        class MiniPair:
            def __init__(self, horizontal: bool = True) -> None:
                self.horizontal = horizontal
                self.bias = 0.5
                self.one: object = None
                self.two: object = None

            def pair_for_window(self, gid: int) -> 'MiniPair | None':
                if self.one == gid or self.two == gid:
                    return self
                for ch in (self.one, self.two):
                    if isinstance(ch, MiniPair):
                        hit = ch.pair_for_window(gid)
                        if hit is not None:
                            return hit
                return None

            def parent(self, root: 'MiniPair') -> 'MiniPair | None':
                if root is self:
                    return None
                if root.one is self or root.two is self:
                    return root
                for ch in (root.one, root.two):
                    if isinstance(ch, MiniPair):
                        hit = self.parent(ch)
                        if hit is not None:
                            return hit
                return None

        root = MiniPair(horizontal=False)
        root.bias = 0.14
        inner = MiniPair(horizontal=False)
        inner.one, inner.two = 1, 2
        rest = MiniPair(horizontal=True)
        rest.one, rest.two = 3, 4
        root.one, root.two = inner, rest

        wins = {
            1: types.SimpleNamespace(id=1, destroyed=False, user_vars={'kmux_aux_pane': '1'}, screen=types.SimpleNamespace(lines=0, columns=120)),
            2: types.SimpleNamespace(id=2, destroyed=False, user_vars={'kmux_tab_bias_h': '50'}, screen=types.SimpleNamespace(lines=0, columns=120)),
            3: types.SimpleNamespace(id=3, destroyed=False, user_vars={}, screen=types.SimpleNamespace(lines=0, columns=120)),
            4: types.SimpleNamespace(id=4, destroyed=False, user_vars={}, screen=types.SimpleNamespace(lines=0, columns=120)),
        }
        tab_rows = [80]

        def recompute(node: object, h: int) -> None:
            if isinstance(node, int):
                wins[node].screen.lines = max(1, h)
                return
            assert isinstance(node, MiniPair)
            if not node.horizontal:
                r1 = max(1, int(round(h * node.bias)))
                recompute(node.one, r1)
                recompute(node.two, max(1, h - r1))
            else:
                recompute(node.one, h)
                recompute(node.two, h)

        layout = types.SimpleNamespace(
            name='splits',
            pairs_root=root,
            bias_increment_for_cell=lambda _w, _h: 1.0 / tab_rows[0],
        )
        tab = types.SimpleNamespace(
            id=7,
            current_layout=layout,
            windows=[wins[1], wins[2], wins[3], wins[4]],
            relayout=lambda: recompute(layout.pairs_root, tab_rows[0]),
        )
        tab.relayout()

        self.assertTrue(ctl_server._apply_tab_bias_split(tab, wins[1], wins[2], direction='down', bias=50.0))
        self.assertEqual(root.one, 1)
        self.assertIsInstance(root.two, MiniPair)
        self.assertEqual(root.two.one, 2)
        self.assertIs(root.two.two, rest)
        self.assertEqual(wins[1].screen.lines, 11)
        self.assertEqual(wins[2].screen.lines, 40)
        self.assertEqual(wins[3].screen.lines, 29)

        # Top drawer grows from 11 -> 20 rows: pinned pane stays 40 rows (50% of 80)
        root.bias = 20 / 80
        tab.relayout()
        ctl_server.sync_tab_bias_windows(tab, cause='sibling_auto_resize')
        self.assertEqual(wins[2].screen.lines, 40)
        self.assertEqual(wins[3].screen.lines, 20)

        # Closing top drawer collapses Root -> Sub(2, rest): pinned pane resets to 50% (30 of 60)
        tab_rows[0] = 60
        layout.pairs_root = root.two
        tab.windows = [wins[2], wins[3], wins[4]]
        tab.relayout()
        ctl_server.sync_tab_bias_windows(tab)
        self.assertEqual(wins[2].screen.lines, 30)
        self.assertEqual(wins[3].screen.lines, 30)

        # Regression: when border compensation shifts bias away from raw 0.50 (e.g. 0.52 gives exact
        # 30 rows due to border pixels), subsequent sync_tab_bias_windows calls MUST be zero-relayout
        # no-ops instead of resetting to 0.50 and flickering.
        relayout_count = [0]
        orig_relayout = tab.relayout

        def counted_relayout() -> None:
            relayout_count[0] += 1
            orig_relayout()

        tab.relayout = counted_relayout
        layout.pairs_root.bias = 0.52
        wins[2].screen.lines = 30
        self.assertFalse(ctl_server.sync_tab_bias_windows(tab, force=True))
        self.assertEqual(relayout_count[0], 0)
        self.assertAlmostEqual(layout.pairs_root.bias, 0.52)


if __name__ == '__main__':
    unittest.main()
