"""Regression tests for Round 3 live QA findings (R3 #1-#2)."""

from __future__ import annotations

import argparse
import io
import json
import os
import sys
import tempfile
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
from kitty_mux import remote_context
from kitty_mux import ws_sync


class TestQARound3Fixes(unittest.TestCase):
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

    # --- R3 #1: Closing panes must never resurrect as ghost entries in registry ---

    def test_r3_1_resolve_pane_identity_never_resurrects_closed_or_destroyed_and_prunes_ghosts(self) -> None:
        ssh_argv = [
            '/usr/bin/python3',
            remote_context._SSH_SCRIPT_REALPATH,
            '--session=kmux_w1_p2',
            '--ws-id=w1',
            'devbox',
        ]
        # Window 92: during Kitty's Window.destroy -> on_close, destroyed is STILL False!
        w92 = types.SimpleNamespace(
            id=92, os_window_id=1, destroyed=False, user_vars={},
            child=types.SimpleNamespace(argv=ssh_argv),
        )
        registry.register_pane(92, host='devbox', session='kmux_w1_p2', ws_id='w1', ws_name='one')
        registry.unregister_pane(92)
        self.assertIsNone(registry.get_pane_identity(92))

        # Subsequent resolve_pane_identity (e.g. from session_prefill or plugin on_close) must NOT re-register!
        ident_closed = registry.resolve_pane_identity(w92)
        self.assertIsNotNone(ident_closed)
        self.assertEqual(ident_closed['ws_id'], 'w1')
        self.assertIsNone(registry.get_pane_identity(92))
        self.assertNotIn(92, registry._STORE.panes)

        # Destroyed window never registers into _STORE.panes or _STORE.unmanaged_panes
        w93 = types.SimpleNamespace(
            id=93, os_window_id=1, destroyed=True, user_vars={},
            child=types.SimpleNamespace(argv=ssh_argv),
        )
        ident_dest = registry.resolve_pane_identity(w93)
        self.assertIsNotNone(ident_dest)
        self.assertNotIn(93, registry._STORE.panes)

        w93_local = types.SimpleNamespace(
            id=930, os_window_id=1, destroyed=True, user_vars={},
            child=types.SimpleNamespace(argv=['/bin/zsh']),
        )
        self.assertIsNone(registry.resolve_pane_identity(w93_local))
        self.assertNotIn(930, registry._STORE.unmanaged_panes)

        # register=False never mutates _STORE.panes even on a live window
        w94 = types.SimpleNamespace(
            id=94, os_window_id=1, destroyed=False, user_vars={},
            child=types.SimpleNamespace(argv=ssh_argv),
        )
        ident_ro = registry.resolve_pane_identity(w94, register=False)
        self.assertIsNotNone(ident_ro)
        self.assertNotIn(94, registry._STORE.panes)

        # prune_dead_panes removes ghosts absent from boss.window_id_map or marked destroyed
        w10 = types.SimpleNamespace(id=10, destroyed=False, user_vars={})
        w87 = types.SimpleNamespace(id=87, destroyed=True, user_vars={})
        tab = types.SimpleNamespace(id=1, windows=[w10])
        tm = types.SimpleNamespace(os_window_id=1, tabs=[tab])
        boss = types.SimpleNamespace(all_tab_managers=[tm], window_id_map={10: w10, 87: w87})

        registry.register_pane(10, host='local', session='kmux_live_p1', ws_id='live')
        registry.register_pane(86, host='local', session='kmux_ghost_p1', ws_id='ghost')
        registry.register_pane(87, host='local', session='kmux_ghost_p2', ws_id='ghost')

        pruned = registry.prune_dead_panes(boss)
        self.assertEqual(pruned, 2)
        self.assertIsNotNone(registry.get_pane_identity(10))
        self.assertIsNone(registry.get_pane_identity(86))
        self.assertIsNone(registry.get_pane_identity(87))

        # watcher.on_close runs session_prefill.on_close and plugin on_close BEFORE unregister_pane
        watcher_path = os.path.join(os.path.dirname(_TESTS_DIR), 'watcher.py')
        with open(watcher_path, encoding='utf-8') as f:
            src = f.read()
        body = src[src.index('def on_close('):]
        pos_sp = body.index('mux_session_prefill.on_close(')
        pos_pl = body.index("mux_plugins.dispatch_lifecycle('on_close'")
        pos_unreg = body.index('registry.unregister_pane(')
        self.assertLess(pos_sp, pos_unreg)
        self.assertLess(pos_pl, pos_unreg)

    # --- R3 #2: set-var --target <wid> never writes pane-vars/<wid>.json ---

    def test_r3_2_set_var_numeric_wid_skips_overlay_and_persists_resolved_session(self) -> None:
        registry.register_pane(42, host='local', session='kmux_w1_p2', ws_id='w1', ws_name='one', ctl_host='local')
        registry.register_pane(90, host='local', session='', ws_id='', ctl_host='local', pane_token='ov-90')
        w42 = types.SimpleNamespace(id=42, os_window_id=1, destroyed=False, user_vars={})
        w90 = types.SimpleNamespace(id=90, os_window_id=9, destroyed=False, user_vars={'kmux_ephemeral_panel': '1'})
        t1 = types.SimpleNamespace(id=1, windows=[w42], active_window=w42)
        t9 = types.SimpleNamespace(id=9, windows=[w90], active_window=w90)
        tm1 = types.SimpleNamespace(os_window_id=1, tabs=[t1], active_tab=t1, mark_tab_bar_dirty=lambda: None)
        tm9 = types.SimpleNamespace(os_window_id=9, tabs=[t9], active_tab=t9, mark_tab_bar_dirty=lambda: None)
        boss = types.SimpleNamespace(all_tab_managers=[tm1, tm9], os_window_map={1: tm1, 9: tm9}, window_id_map={42: w42, 90: w90})

        # _op_set_var returns resolved zmx session ('' for ephemeral overlays)
        res_ov = ctl_server._handle_request_on_main(
            boss, 'local', {'op': 'set_var', 'key': 'tab_badge', 'value': 'OV', 'target': '90'}
        )
        self.assertTrue(res_ov['ok'])
        self.assertEqual(res_ov.get('session'), '')

        res_ws = ctl_server._handle_request_on_main(
            boss, 'local', {'op': 'set_var', 'key': 'tab_badge', 'value': 'OK', 'target': '42'}
        )
        self.assertTrue(res_ws['ok'])
        self.assertEqual(res_ws.get('session'), 'kmux_w1_p2')

        with tempfile.TemporaryDirectory() as pv_td:
            env = {'KITTY_MUX_PANE_VARS_DIR': pv_td, 'ZMX_SESSION': 'kmux_w1_p1'}
            with mock.patch.dict(os.environ, env):
                # Direct _persist_pane_var rejects purely numeric window IDs
                kmux_ctl._persist_pane_var('90', 'tab_badge', 'OV')
                self.assertEqual([f for f in os.listdir(pv_td) if f.endswith('.json')], [])

                # cmd_set_var targeting ephemeral overlay wid=90 leaves ZERO pane-vars files
                with mock.patch.object(kmux_ctl, '_rpc_call', return_value=res_ov), \
                     mock.patch.object(sys, 'stdout', io.StringIO()):
                    rc1 = kmux_ctl.cmd_set_var(argparse.Namespace(key='tab_badge', value='OV', target='90', json=True))
                self.assertEqual(rc1, 0)
                self.assertEqual([f for f in os.listdir(pv_td) if f.endswith('.json')], [])

                # cmd_set_var targeting managed pane by numeric wid=42 persists under kmux_w1_p2.json (NOT 42.json!)
                with mock.patch.object(kmux_ctl, '_rpc_call', return_value=res_ws), \
                     mock.patch.object(sys, 'stdout', io.StringIO()):
                    rc2 = kmux_ctl.cmd_set_var(argparse.Namespace(key='tab_badge', value='OK', target='42', json=True))
                self.assertEqual(rc2, 0)
                self.assertFalse(os.path.exists(os.path.join(pv_td, '42.json')))
                p2_file = os.path.join(pv_td, 'kmux_w1_p2.json')
                self.assertTrue(os.path.isfile(p2_file))
                with open(p2_file, encoding='utf-8') as f:
                    self.assertEqual(json.load(f), {'tab_badge': 'OK'})

                # Headless / detached session target still persists even if Kitty ctl socket is unreachable
                with mock.patch.object(kmux_ctl, '_rpc_call', return_value={'ok': False, 'error': 'offline'}), \
                     mock.patch.object(sys, 'stdout', io.StringIO()):
                    rc3 = kmux_ctl.cmd_set_var(
                        argparse.Namespace(key='pin_badge', value='5', target='kmux_w1_p1', json=True)
                    )
                self.assertEqual(rc3, 1)
                p1_file = os.path.join(pv_td, 'kmux_w1_p1.json')
                self.assertTrue(os.path.isfile(p1_file))
                with open(p1_file, encoding='utf-8') as f:
                    self.assertEqual(json.load(f), {'pin_badge': '5'})

    # --- Quit shutdown must never wipe open-workspaces.json ---

    def test_save_desired_open_workspaces_noop_after_mark_quitting(self) -> None:
        self.assertFalse(registry.is_quitting())
        registry.register_os_window_workspace(
            1, host='devbox', ws_id='ws1111', ws_name='dev',
            client_id='c1', owner_host='mac', generation=1,
        )
        registry.register_os_window_workspace(
            1, host='devbox', ws_id='ws2222', ws_name='ops',
            client_id='c1', owner_host='mac', generation=1,
        )
        registry.register_os_window_workspace(
            2, host='local', ws_id='ws3333', ws_name='main',
            client_id='c1', owner_host='mac', generation=1,
        )
        ws_sync._STORE.startup_loaded = True
        saved = ws_sync.save_desired_open_workspaces()
        self.assertEqual(len(saved), 3)

        registry.mark_quitting()
        self.assertTrue(registry.is_quitting())

        # Even if workspaces get unregistered during shutdown, saving while quitting must NOT touch disk.
        registry.unregister_os_window_workspace(1, 'devbox:ws1111')
        registry.unregister_os_window_workspace(1, 'devbox:ws2222')
        registry.unregister_os_window_workspace(2, 'local:ws3333')
        self.assertEqual(ws_sync.save_desired_open_workspaces(), [])

        persisted = ws_sync._read_desired_open_workspaces()
        self.assertEqual(
            {(r['host'], r['ws_id'], r['os_window_group']) for r in persisted},
            {('devbox', 'ws1111', 1), ('devbox', 'ws2222', 1), ('local', 'ws3333', 2)},
        )

    def test_watcher_on_quit_then_on_close_preserves_open_workspaces_json(self) -> None:
        try:
            from kitty_mux import mux as shpool_mux
            from kitty_mux import watcher
        except ImportError:
            self.skipTest('requires Kitty runtime')

        w1 = types.SimpleNamespace(
            id=11, os_window_id=1, destroyed=False, user_vars={},
            created_in_session_name='devbox:ws1111',
        )
        w2 = types.SimpleNamespace(
            id=12, os_window_id=1, destroyed=False, user_vars={},
            created_in_session_name='devbox:ws2222',
        )
        w3 = types.SimpleNamespace(
            id=21, os_window_id=2, destroyed=False, user_vars={},
            created_in_session_name='local:ws3333',
        )
        t1 = types.SimpleNamespace(id=101, windows=[w1], active_window=w1, created_in_session_name='devbox:ws1111')
        t2 = types.SimpleNamespace(id=102, windows=[w2], active_window=w2, created_in_session_name='devbox:ws2222')
        t3 = types.SimpleNamespace(id=201, windows=[w3], active_window=w3, created_in_session_name='local:ws3333')
        tm1 = types.SimpleNamespace(os_window_id=1, tabs=[t1, t2], active_tab=t1, mark_tab_bar_dirty=lambda: None)
        tm2 = types.SimpleNamespace(os_window_id=2, tabs=[t3], active_tab=t3, mark_tab_bar_dirty=lambda: None)
        boss = types.SimpleNamespace(
            os_window_map={1: tm1, 2: tm2},
            all_tab_managers=[tm1, tm2],
            all_windows=[w1, w2, w3],
            window_id_map={11: w1, 12: w2, 21: w3},
            is_quitting=False,
            shutting_down=False,
        )

        registry.register_os_window_workspace(
            1, host='devbox', ws_id='ws1111', ws_name='dev',
            client_id='c1', owner_host='mac', generation=1,
        )
        registry.register_os_window_workspace(
            1, host='devbox', ws_id='ws2222', ws_name='ops',
            client_id='c1', owner_host='mac', generation=1,
        )
        registry.register_os_window_workspace(
            2, host='local', ws_id='ws3333', ws_name='main',
            client_id='c1', owner_host='mac', generation=1,
        )
        registry.register_pane(11, host='devbox', session='kmux_ws1111_p1', ws_id='ws1111', ws_name='dev')
        registry.register_pane(12, host='devbox', session='kmux_ws2222_p1', ws_id='ws2222', ws_name='ops')
        registry.register_pane(21, host='local', session='kmux_ws3333_p1', ws_id='ws3333', ws_name='main')
        ws_sync._STORE.startup_loaded = True

        with mock.patch.object(watcher, '_cleanup_floating_panels'), \
             mock.patch.object(ws_sync, 'flush_all_saves'), \
             mock.patch.object(watcher.mux_session_prefill, 'on_quit'), \
             mock.patch.object(watcher.mux_session_prefill, 'on_close') as m_sp_close, \
             mock.patch.object(shpool_mux, 'delete_workspace_if_owner') as m_del:
            # 1. Kitty calls on_quit(confirmed=True)
            watcher.on_quit(boss, w1, {'confirmed': True})
            boss.is_quitting = True

            # 2. Kitty's Boss.on_os_window_closed pops each OS window BEFORE destroying tabs/windows
            boss.os_window_map.pop(1)
            watcher.on_close(boss, w1, {'reason': 'quit', 'cause': 'action', 'confirmed': True})
            watcher.on_close(boss, w2, {'reason': 'quit', 'cause': 'action', 'confirmed': True})

            boss.os_window_map.pop(2)
            watcher.on_close(boss, w3, {'reason': 'quit', 'cause': 'action', 'confirmed': True})

            # 3. Any stray periodic owner sync during shutdown is also a no-op
            self.assertFalse(watcher._sync_workspace_owners(boss))

        m_del.assert_not_called()
        m_sp_close.assert_not_called()
        persisted = ws_sync._read_desired_open_workspaces()
        self.assertEqual(
            {(r['host'], r['ws_id'], r['os_window_group']) for r in persisted},
            {('devbox', 'ws1111', 1), ('devbox', 'ws2222', 1), ('local', 'ws3333', 2)},
        )

    def test_watcher_on_close_signal_quit_and_non_quit_detach(self) -> None:
        try:
            from kitty_mux import mux as shpool_mux
            from kitty_mux import watcher
        except ImportError:
            self.skipTest('requires Kitty runtime')

        # Part A: Signal/logout Boss.destroy() teardown WITHOUT prior on_quit
        w1 = types.SimpleNamespace(
            id=31, os_window_id=1, destroyed=False, user_vars={},
            created_in_session_name='devbox:wsaaaa',
        )
        t1 = types.SimpleNamespace(id=301, windows=[w1], active_window=w1, created_in_session_name='devbox:wsaaaa')
        tm1 = types.SimpleNamespace(os_window_id=1, tabs=[t1], active_tab=t1, mark_tab_bar_dirty=lambda: None)
        boss_sig = types.SimpleNamespace(
            os_window_map={},
            all_tab_managers=[],
            all_windows=[],
            window_id_map={},
            is_quitting=False,
            shutting_down=True,
        )
        registry.register_os_window_workspace(
            1, host='devbox', ws_id='wsaaaa', ws_name='dev',
            client_id='c1', owner_host='mac', generation=1,
        )
        registry.register_pane(31, host='devbox', session='kmux_wsaaaa_p1', ws_id='wsaaaa', ws_name='dev')
        ws_sync._STORE.startup_loaded = True
        ws_sync.save_desired_open_workspaces()

        with mock.patch.object(shpool_mux, 'delete_workspace_if_owner') as m_del:
            watcher.on_close(boss_sig, w1, {'reason': 'quit', 'cause': 'signal', 'confirmed': False})

        self.assertTrue(registry.is_quitting())
        m_del.assert_not_called()
        self.assertEqual(
            {(r['host'], r['ws_id']) for r in ws_sync._read_desired_open_workspaces()},
            {('devbox', 'wsaaaa')},
        )

        # Part B: Non-quit detach closing the last tab of OS window 1 STILL removes only that workspace
        registry.reset_for_tests()
        ws_sync.reset_for_tests()
        ws_sync._STORE.startup_loaded = True
        w_det = types.SimpleNamespace(
            id=41, os_window_id=1, destroyed=False, user_vars={},
            created_in_session_name='devbox:wsdet1',
        )
        w_keep = types.SimpleNamespace(
            id=42, os_window_id=2, destroyed=False, user_vars={},
            created_in_session_name='local:wskep2',
        )
        t_keep = types.SimpleNamespace(id=402, windows=[w_keep], active_window=w_keep, created_in_session_name='local:wskep2')
        tm_keep = types.SimpleNamespace(os_window_id=2, tabs=[t_keep], active_tab=t_keep, mark_tab_bar_dirty=lambda: None)
        boss_det = types.SimpleNamespace(
            os_window_map={2: tm_keep},
            all_tab_managers=[tm_keep],
            all_windows=[w_keep],
            window_id_map={42: w_keep},
            is_quitting=False,
            shutting_down=False,
        )
        registry.register_os_window_workspace(
            1, host='devbox', ws_id='wsdet1', ws_name='det',
            client_id='c1', owner_host='mac', generation=1, detaching=True,
        )
        registry.register_os_window_workspace(
            2, host='local', ws_id='wskep2', ws_name='keep',
            client_id='c1', owner_host='mac', generation=1,
        )
        registry.register_pane(41, host='devbox', session='kmux_wsdet1_p1', ws_id='wsdet1', ws_name='det')
        registry.register_pane(42, host='local', session='kmux_wskep2_p1', ws_id='wskep2', ws_name='keep')
        ws_sync.save_desired_open_workspaces()

        with mock.patch.object(shpool_mux, 'delete_workspace_if_owner') as m_del2:
            watcher.on_close(boss_det, w_det, {'reason': 'os_window', 'cause': 'closed', 'confirmed': False})

        m_del2.assert_not_called()
        self.assertIsNone(registry.find_workspace('devbox', 'wsdet1'))
        self.assertEqual(
            {(r['host'], r['ws_id']) for r in ws_sync._read_desired_open_workspaces()},
            {('local', 'wskep2')},
        )


if __name__ == '__main__':
    unittest.main()
