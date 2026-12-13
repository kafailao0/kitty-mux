"""Unit tests for reboot-safe resurrection across mux_bridge, mux_attach, manifest, reattach, and ctl_server."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import types
import unittest
from typing import Any
from unittest import mock

_TESTS_DIR = os.path.dirname(os.path.realpath(__file__))
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)
import _bootstrap  # noqa: E402,F401

from kitty_mux import ctl_server
from kitty_mux import manifest
from kitty_mux import mux
from kitty_mux import mux_attach
from kitty_mux import mux_bridge
from kitty_mux import mux_proto
from kitty_mux import plugins as mux_plugins
from kitty_mux import reattach
from kitty_mux import registry
from kitty_mux import remote_helper
from kitty_mux import state as shpool_state
from kitty_mux import telemetry
from kitty_mux import ws_sync


class _FakeClient:
    def __init__(self, sid: int, host: str, req: dict[str, Any]) -> None:
        self.stream_id = sid
        self.host = host
        self.req = dict(req)
        self.session = str(req.get('session') or '')
        self.cols = int(req.get('cols') or 80)
        self.rows = int(req.get('rows') or 24)
        self.attached_once = bool(req.get('is_reconnect'))
        self.sent: list[bytes] = []

    def enqueue(self, raw_frame: bytes) -> None:
        self.sent.append(raw_frame)


def _decode_frames(raw_list: list[bytes]) -> list[tuple[int, int, int, bytes]]:
    buf = bytearray()
    for chunk in raw_list:
        buf.extend(chunk)
    return mux_proto.drain_frames(buf)


class TestMuxBridgeRebootSafety(unittest.TestCase):
    def setUp(self) -> None:
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)

    def tearDown(self) -> None:
        asyncio.set_event_loop(None)
        self._loop.close()

    def test_boot_id_change_emits_host_rebooted_for_reconnecting_clients_and_allows_new_clients(self) -> None:
        bridge = mux_bridge.MuxBridge('/tmp/test-bridge.sock')
        tunnel = mux_bridge.HostTunnel(bridge, 'devbox')

        cl_old = _FakeClient(1, 'devbox', {
            'host': 'devbox', 'session': 'kmux_w1_p1', 'ws_id': 'w1',
            'dir': '/work/repo', 'resurrect_cmd': 'nvim', 'supports_host_rebooted': True,
            'kitty_window_id': '41',
        })
        cl_old.attached_once = True
        cl_legacy = _FakeClient(3, 'devbox', {
            'host': 'devbox', 'session': 'kmux_w1_p3', 'ws_id': 'w1',
            'dir': '/work/repo', 'kitty_window_id': '43',
        })
        cl_legacy.attached_once = True
        cl_new = _FakeClient(2, 'devbox', {
            'host': 'devbox', 'session': 'kmux_w1_p2', 'ws_id': 'w1',
            'dir': '/work/repo', 'resurrect_cmd': 'nvim', 'supports_host_rebooted': True,
        })
        cl_new.attached_once = False
        tunnel.clients[1] = cl_old  # type: ignore[assignment]
        tunnel.clients[2] = cl_new  # type: ignore[assignment]
        tunnel.clients[3] = cl_legacy  # type: ignore[assignment]

        # Initial HELLO_ACK records boot_id="boot-A"
        ack1 = mux_proto.encode_json_frame(0, mux_proto.MSG_HELLO_ACK, {
            'version': 1, 'server_pid': 100, 'caps': ['rpc', 'no_create'], 'boot_id': 'boot-A',
        })
        _, m1, _, p1 = _decode_frames([ack1])[0]
        tunnel._handle_relay_frame(0, m1, p1)
        self.assertEqual(tunnel.remote_boot_id, 'boot-A')

        # Drain queued ATTACH frames from boot-A: cl_old gets no_create=True, cl_new gets normal attach
        queued1: list[bytes] = []
        while True:
            item = tunnel._tx_q._pop_nowait()
            if item is None:
                break
            queued1.append(item)
        frames1 = _decode_frames(queued1)
        by_sid1 = {sid: mux_proto.decode_json_payload(pl) for sid, mt, _, pl in frames1 if mt == mux_proto.MSG_ATTACH}
        self.assertTrue(by_sid1[1].get('no_create'))
        self.assertEqual(by_sid1[1].get('resurrect_cmd'), '')
        self.assertFalse(by_sid1[2].get('no_create', False))
        self.assertEqual(by_sid1[2].get('resurrect_cmd'), 'nvim')

        # Now host reboots -> HELLO_ACK returns boot_id="boot-B"
        cl_old.sent.clear()
        cl_legacy.sent.clear()
        cl_new.sent.clear()
        ack2 = mux_proto.encode_json_frame(0, mux_proto.MSG_HELLO_ACK, {
            'version': 1, 'server_pid': 200, 'caps': ['rpc', 'no_create'], 'boot_id': 'boot-B',
        })
        _, m2, _, p2 = _decode_frames([ack2])[0]
        with mock.patch.object(mux_bridge, '_resolve_kitty_local_ctl_sock', return_value='/tmp/kmux-ctl-1-local.sock'), \
             mock.patch.object(mux_bridge, '_send_kitty_local_signal_bg') as m_sig:
            tunnel._handle_relay_frame(0, m2, p2)
            self.assertEqual(tunnel.remote_boot_id, 'boot-B')
            m_sig.assert_called_once_with('/tmp/kmux-ctl-1-local.sock', 41, 'host_rebooted', 'devbox')

        # cl_old (supports_host_rebooted=True) receives MSG_ATTACH_ERR(code='host_rebooted', retryable=False)
        err_frames = _decode_frames(cl_old.sent)
        self.assertEqual(len(err_frames), 1)
        self.assertEqual(err_frames[0][1], mux_proto.MSG_ATTACH_ERR)
        err_body = mux_proto.decode_json_payload(err_frames[0][3])
        self.assertEqual(err_body['code'], 'host_rebooted')
        self.assertFalse(err_body['retryable'])

        # cl_legacy (without supports_host_rebooted) receives MSG_TUNNEL_STATE(paused) so it NEVER exits!
        leg_frames = _decode_frames(cl_legacy.sent)
        self.assertEqual(len(leg_frames), 1)
        self.assertEqual(leg_frames[0][1], mux_proto.MSG_TUNNEL_STATE)
        leg_body = mux_proto.decode_json_payload(leg_frames[0][3])
        self.assertEqual(leg_body['state'], 'paused')
        self.assertTrue(leg_body['paused'])

        queued2: list[bytes] = []
        while True:
            item = tunnel._tx_q._pop_nowait()
            if item is None:
                break
            queued2.append(item)
        frames2 = _decode_frames(queued2)
        sids2 = [sid for sid, mt, _, _ in frames2 if mt == mux_proto.MSG_ATTACH]
        self.assertEqual(sids2, [2])  # Only brand-new cl_new attaches; cl_old never spawns empty shell!

    def test_force_create_and_bare_shell_attach_flags(self) -> None:
        bridge = mux_bridge.MuxBridge('/tmp/test-bridge.sock')
        tunnel = mux_bridge.HostTunnel(bridge, 'devbox')
        tunnel.remote_caps = {'no_create'}
        cl = _FakeClient(3, 'devbox', {
            'host': 'devbox', 'session': 'kmux_w1_p3', 'exec_cmd': 'exec htop',
        })
        cl.attached_once = True

        tunnel._send_attach_for_client(cl, is_reconnect=False, force_create=True, bare_shell=False)
        raw1 = tunnel._tx_q._pop_nowait()
        assert raw1 is not None
        p1 = mux_proto.decode_json_payload(_decode_frames([raw1])[0][3])
        self.assertFalse(p1['no_create'])
        self.assertFalse(p1['is_reconnect'])
        self.assertEqual(p1['exec_cmd'], 'exec htop')

        tunnel._send_attach_for_client(cl, is_reconnect=False, force_create=True, bare_shell=True)
        raw2 = tunnel._tx_q._pop_nowait()
        assert raw2 is not None
        p2 = mux_proto.decode_json_payload(_decode_frames([raw2])[0][3])
        self.assertFalse(p2['no_create'])
        self.assertEqual(p2['exec_cmd'], '')


class TestMuxAttachAndReattachRebootUI(unittest.TestCase):
    def test_mux_attach_banners_for_host_rebooted_and_session_gone(self) -> None:
        b1 = mux_attach._format_banner_bytes(
            'devbox', 'kmux_w1_p1', 'host_rebooted', 'remote host rebooted', 100,
            in_place=False, include_cleanup=False,
        ).decode('utf-8')
        self.assertIn('[rebooted]', b1)
        self.assertIn('resurrect', b1)
        self.assertIn('new shell', b1)

        b2 = mux_attach._format_banner_bytes(
            'devbox', 'kmux_w1_p1', 'session_gone', 'session ended', 100,
            in_place=False, include_cleanup=False,
        ).decode('utf-8')
        self.assertIn('[session-gone]', b2)
        self.assertIn('new shell', b2)

    def test_reattach_spec_and_render_rebooted_mode(self) -> None:
        spec = manifest.build_reattach_session_spec(
            'devbox', 'w1', 'work', '', 1, reason='rebooted',
        )
        self.assertEqual(spec['reason'], 'rebooted')
        self.assertIn('--reason=rebooted', spec['argv'])

        parsed = reattach._parse_args([
            '--host=devbox', '--ws-id=w1', '--ws-name=work', '--owner=', '--reason=rebooted', '--os-wid=1',
        ])
        self.assertEqual(parsed, ('devbox', 'w1', 'work', 'another client', 'rebooted'))

        frame = reattach._render('devbox', 'work', '', 80, 24, reason='rebooted')
        self.assertIn('rebooted', frame)
        self.assertIn('Host rebooted', frame)
        self.assertIn('Resurrect workspace', frame)
        self.assertIn('Resurrect all workspaces', frame)


class TestManifestNotifyVarsAndRebootTransition(unittest.TestCase):
    def setUp(self) -> None:
        registry.reset_for_tests()
        ws_sync.reset_for_tests()

    def tearDown(self) -> None:
        registry.reset_for_tests()
        ws_sync.reset_for_tests()

    def test_notify_suppress_and_priority_roundtrip_in_manifest_and_launch_args(self) -> None:
        raw_ws = {
            'version': 1,
            'id': 'w1',
            'name': 'dev',
            'owner_client_id': 'c1',
            'owner_host': 'mac',
            'generation': 1,
            'next_pane_seq': 3,
            'active_tab_idx': 0,
            'tabs': [{
                'title': '',
                'layout_name': 'splits:split_axis=vertical',
                'active_pane_id': 1,
                'panes': [
                    {
                        'id': 1, 'shpool_session': 'kmux_w1_p1', 'cwd': '/work/a',
                        'pin_icon': 'X', 'notify_suppress': True, 'notify_always': True, 'notify_priority': 'none',
                        'cmd': 'app-tui',
                    },
                    {
                        'id': 2, 'shpool_session': 'kmux_w1_p2', 'cwd': '/work/b',
                        'notify_priority': 'bogus',
                    },
                ],
            }],
        }
        clean = manifest.validate_manifest(raw_ws)
        p1, p2 = clean['tabs'][0]['panes']
        self.assertIs(p1['notify_suppress'], True)
        self.assertIs(p1['notify_always'], True)
        self.assertEqual(p1['notify_priority'], 'none')
        self.assertNotIn('notify_suppress', p2)
        self.assertNotIn('notify_always', p2)
        self.assertNotIn('notify_priority', p2)

        spec = manifest.build_kitty_session_spec('devbox', clean, client_id='c1')
        argv1 = spec['tabs'][0]['windows'][0]['argv']
        self.assertIn('--var=notify_suppress=1', argv1)
        self.assertIn('--var=notify_always=1', argv1)
        self.assertIn('--var=notify_priority=none', argv1)
        argv2 = spec['tabs'][0]['windows'][1]['argv']
        self.assertFalse(any(a.startswith('--var=notify_') for a in argv2))

    def test_transition_host_workspaces_to_rebooted_freezes_saves_and_keeps_desired_set(self) -> None:
        sn1 = shpool_state.make_kitty_session_name('devbox', 'w1')
        sn2 = shpool_state.make_kitty_session_name('devbox', 'w2')
        sn_other = shpool_state.make_kitty_session_name('otherbox', 'w9')

        shpool_state.register_os_window_workspace(
            1, host='devbox', ws_id='w1', ws_name='dev', client_id='c1', owner_host='mac', session_name=sn1,
        )
        shpool_state.register_os_window_workspace(
            1, host='devbox', ws_id='w2', ws_name='ops', client_id='c1', owner_host='mac', session_name=sn2,
        )
        shpool_state.register_os_window_workspace(
            2, host='otherbox', ws_id='w9', ws_name='other', client_id='c1', owner_host='mac', session_name=sn_other,
        )

        # Seed dirty save slot for w1 to verify reboot transition clears it
        ws_sync.schedule_save(None, None, host='devbox', ws_id='w1')
        self.assertIn(('devbox', 'w1'), ws_sync._STORE.slots)

        class _FakeWin:
            def __init__(self, wid: int, sname: str, host: str, ws_id: str) -> None:
                self.id = wid
                self.destroyed = False
                self.created_in_session_name = sname
                self.user_vars = {'shpool_host': host, 'shpool_ws_id': ws_id}

        class _FakeTab:
            def __init__(self, tid: int, sname: str, wins: list[_FakeWin]) -> None:
                self.id = tid
                self.created_in_session_name = sname
                self.windows = wins
                self.active_window = wins[0] if wins else None

        class _FakeTM:
            def __init__(self, ow_id: int, tabs: list[_FakeTab]) -> None:
                self.os_window_id = ow_id
                self.tabs = list(tabs)
                self.active_tab = tabs[1] if len(tabs) > 1 else (tabs[0] if tabs else None)
                self._next_tid = 100
                self.dirty = 0

            def add_tabs_from_session(self, _sess: Any, session_name: str = '') -> None:
                self._next_tid += 1
                ph_w = _FakeWin(self._next_tid * 10, session_name, 'devbox', session_name.rsplit(':', 1)[-1])
                ph_w.user_vars['shpool_reattach_placeholder'] = '1'
                self.tabs.append(_FakeTab(self._next_tid, session_name, [ph_w]))

            def set_active_tab(self, t: _FakeTab) -> None:
                self.active_tab = t

            def mark_tab_bar_dirty(self) -> None:
                self.dirty += 1

        class _FakeBoss:
            def __init__(self, tms: list[_FakeTM]) -> None:
                self.os_window_map = {tm.os_window_id: tm for tm in tms}
                self.closed_tabs: list[_FakeTab] = []

            def close_tab_no_confirm(self, tab: _FakeTab) -> None:
                self.closed_tabs.append(tab)
                for tm in self.os_window_map.values():
                    if tab in tm.tabs:
                        tm.tabs.remove(tab)

        t1 = _FakeTab(1, sn1, [_FakeWin(11, sn1, 'devbox', 'w1')])
        t2 = _FakeTab(2, sn2, [_FakeWin(12, sn2, 'devbox', 'w2')])
        t9 = _FakeTab(9, sn_other, [_FakeWin(19, sn_other, 'otherbox', 'w9')])
        tm1 = _FakeTM(1, [t1, t2])
        tm2 = _FakeTM(2, [t9])
        boss = _FakeBoss([tm1, tm2])

        fake_kitty = types.ModuleType('kitty')
        fake_fdt = types.ModuleType('kitty.fast_data_types')
        fake_fdt.get_options = lambda: object()  # type: ignore[attr-defined]
        fake_kitty.fast_data_types = fake_fdt  # type: ignore[attr-defined]
        with mock.patch.dict(sys.modules, {'kitty': fake_kitty, 'kitty.fast_data_types': fake_fdt}), \
             mock.patch.object(manifest, 'build_reattach_session', side_effect=lambda host, ws_id, ws_name, new_owner_host, os_wid, opts, session_name='', reason='taken_over': (
                 object(),
                 manifest.build_reattach_session_spec(host, ws_id, ws_name, new_owner_host, os_wid, reason=reason),
             )), \
             mock.patch.object(mux, 'switch_to_workspace_session') as m_sw, \
             mock.patch.object(shpool_state, 'sync_tab_bar_filter'), \
             mock.patch.object(ws_sync, '_read_desired_open_workspaces', return_value=[]), \
             mock.patch.object(ws_sync, '_write_desired_open_workspaces') as m_write_desired:
            cnt = mux.transition_host_workspaces_to_rebooted(boss, 'devbox', shpool_state)
            self.assertEqual(cnt, 2)
            # Both devbox workspaces are now detached+rebooted; otherbox untouched!
            m1 = shpool_state.get_os_window_workspace(1, sn1)
            m2 = shpool_state.get_os_window_workspace(1, sn2)
            m9 = shpool_state.get_os_window_workspace(2, sn_other)
            assert m1 and m2 and m9
            self.assertTrue(m1['detached'])
            self.assertTrue(m1['rebooted'])
            self.assertTrue(m2['detached'])
            self.assertTrue(m2['rebooted'])
            self.assertFalse(m9['detached'])
            # Dirty save slot for w1 was cancelled so it can never overwrite the server manifest
            self.assertNotIn(('devbox', 'w1'), ws_sync._STORE.slots)
            # Active workspace session (sn2) was restored in OS window 1
            m_sw.assert_called_once_with(boss, 1, sn2)
            # Rebooted workspaces remain in durable desired open-workspaces snapshot!
            saved_rows = ws_sync.save_desired_open_workspaces()
            saved_pairs = {(r['host'], r['ws_id']) for r in saved_rows}
            self.assertEqual(saved_pairs, {('devbox', 'w1'), ('devbox', 'w2'), ('otherbox', 'w9')})
            m_write_desired.assert_called()

            # Second call is a clean idempotent no-op
            self.assertEqual(mux.transition_host_workspaces_to_rebooted(boss, 'devbox', shpool_state), 0)

            # reattach_all_rebooted_for_host triggers both w1 and w2
            with mock.patch.object(mux, 'reattach_workspace_in_place', return_value=(True, '')) as m_reat:
                started, err = mux.reattach_all_rebooted_for_host(boss, 'devbox', shpool_state)
                self.assertEqual(started, 2)
                self.assertEqual(err, '')
                called_ws = {c.args[3] for c in m_reat.call_args_list}
                self.assertEqual(called_ws, {'w1', 'w2'})

    def test_ctl_server_host_rebooted_and_reattach_all_signals(self) -> None:
        class _Win:
            id = 55
            destroyed = False
            user_vars = {'shpool_host': 'devbox', 'shpool_ws_id': 'w1'}

        class _Boss:
            window_id_map = {55: _Win()}

        boss = _Boss()
        with mock.patch.object(registry, 'resolve_pane_identity', return_value={
            'host': 'devbox', 'ws_id': 'w1', 'session': 'kmux_w1_p1', 'is_placeholder': False,
        }), \
             mock.patch.object(mux, 'transition_host_workspaces_to_rebooted', return_value=3) as m_tr, \
             mock.patch.object(mux_plugins, 'mark_tab_bars_dirty') as m_dirty, \
             mock.patch.object(mux_plugins, 'notify') as m_notify:
            res = ctl_server._op_signal(boss, 'local', {'window_id': 55, 'kind': 'host_rebooted', 'payload': 'devbox'})
            self.assertTrue(res['ok'])
            self.assertEqual(res['transitioned'], 3)
            m_tr.assert_called_once()
            m_dirty.assert_called_once()
            m_notify.assert_called_once()

        # reattach_all_host requires placeholder window
        with mock.patch.object(registry, 'resolve_pane_identity', return_value={
            'host': 'devbox', 'ws_id': 'w1', 'is_placeholder': False,
        }), mock.patch.object(registry, 'is_placeholder_window', return_value=False):
            res_bad = ctl_server._op_signal(boss, 'local', {'window_id': 55, 'kind': 'reattach_all_host', 'payload': 'devbox'})
            self.assertFalse(res_bad['ok'])

        with mock.patch.object(registry, 'resolve_pane_identity', return_value={
            'host': 'devbox', 'ws_id': 'w1', 'is_placeholder': True,
        }), mock.patch.object(registry, 'is_placeholder_window', return_value=True), \
             mock.patch.object(mux, 'reattach_all_rebooted_for_host', return_value=(3, '')) as m_all:
            res_ok = ctl_server._op_signal(boss, 'local', {'window_id': 55, 'kind': 'reattach_all_host', 'payload': 'devbox'})
            self.assertTrue(res_ok['ok'])
            self.assertEqual(res_ok['started'], 3)
            m_all.assert_called_once()

    def test_remote_helper_boot_id_blocks_post_reboot_save_delete_and_transfer(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            existing_dir = os.path.join(td, 'mounted-repo')
            missing_dir = os.path.join(td, 'unmounted-repo')
            os.makedirs(existing_dir)
            ws_dir = os.path.join(td, 'workspaces')
            os.makedirs(ws_dir)

            initial = {
                'version': 1,
                'id': 'w1',
                'name': 'dev',
                'owner_client_id': 'mac-1',
                'owner_host': 'mac',
                'generation': 1,
                'rev': 1,
                'next_pane_seq': 3,
                'active_tab_idx': 0,
                'tabs': [{
                    'title': 'main',
                    'layout_name': 'splits:split_axis=vertical',
                    'active_pane_id': 1,
                    'panes': [
                        {'id': 1, 'shpool_session': 'kmux_w1_p1', 'cwd': existing_dir, 'cmd': 'nvim'},
                        {'id': 2, 'shpool_session': 'kmux_w1_p2', 'cwd': missing_dir, 'cmd': 'htop'},
                    ],
                }],
            }

            with mock.patch.dict(os.environ, {'KITTY_MUX_WORKSPACES_DIR': ws_dir}), \
                 mock.patch.object(remote_helper, '_is_host_shutting_down', return_value=False):
                # Boot 1: create & normal save stamp and accept boot-1
                with mock.patch.object(remote_helper, '_detect_boot_id', return_value='boot-1'):
                    r_create = remote_helper.dispatch(['rh', 'create'], stdin_text=json.dumps(initial))
                    self.assertTrue(r_create['ok'])
                    self.assertEqual(r_create['workspace']['boot_id'], 'boot-1')

                    r_save1 = remote_helper.dispatch(['rh', 'save', 'mac-1'], stdin_text=json.dumps(initial))
                    self.assertTrue(r_save1['ok'])
                    self.assertEqual(r_save1['rev'], 2)

                # Host shutting down: save and delete_if_owner fail closed
                with mock.patch.object(remote_helper, '_detect_boot_id', return_value='boot-1'), \
                     mock.patch.object(remote_helper, '_is_host_shutting_down', return_value=True):
                    r_sd_save = remote_helper.dispatch(['rh', 'save', 'mac-1'], stdin_text=json.dumps(initial))
                    self.assertFalse(r_sd_save['ok'])
                    self.assertEqual(r_sd_save['error'], 'host_shutting_down')
                    r_sd_del = remote_helper.dispatch(['rh', 'delete_if_owner', 'w1', 'mac-1'])
                    self.assertFalse(r_sd_del['ok'])
                    self.assertEqual(r_sd_del['error'], 'host_shutting_down')

                # Boot 2 (after reboot!): stale save, delete_if_owner, and transfer_panes MUST fail closed!
                truncated = dict(initial, rev=2, tabs=[{
                    'title': 'main',
                    'layout_name': 'splits:split_axis=vertical',
                    'active_pane_id': 1,
                    'panes': [{'id': 1, 'shpool_session': 'kmux_w1_p1', 'cwd': existing_dir}],
                }])
                with mock.patch.object(remote_helper, '_detect_boot_id', return_value='boot-2'), \
                     mock.patch.object(remote_helper, 'zmx_list_tristate', return_value=(True, {})):
                    r_stale_save = remote_helper.dispatch(['rh', 'save', 'mac-1'], stdin_text=json.dumps(truncated))
                    self.assertFalse(r_stale_save['ok'])
                    self.assertEqual(r_stale_save['error'], 'host_rebooted')

                    r_stale_del = remote_helper.dispatch(['rh', 'delete_if_owner', 'w1', 'mac-1'])
                    self.assertFalse(r_stale_del['ok'])
                    self.assertEqual(r_stale_del['error'], 'host_rebooted')

                    r_stale_xfer = remote_helper.dispatch(
                        ['rh', 'transfer_panes'],
                        stdin_text=json.dumps({'src_ws_id': 'w1', 'dst_ws_id': '', 'client_id': 'mac-1', 'sessions': ['kmux_w1_p1']}),
                    )
                    self.assertFalse(r_stale_xfer['ok'])
                    self.assertEqual(r_stale_xfer['error'], 'host_rebooted')

                    # Saved manifest on disk MUST still have both panes and both cmd fields untouched!
                    with open(os.path.join(ws_dir, 'w1.json'), encoding='utf-8') as f_disk:
                        on_disk = json.load(f_disk)
                    self.assertEqual(len(on_disk['tabs'][0]['panes']), 2)
                    self.assertEqual(on_disk['tabs'][0]['panes'][0]['cmd'], 'nvim')
                    self.assertEqual(on_disk['tabs'][0]['panes'][1]['cmd'], 'htop')

                    # Explicit claim after reboot updates boot_id -> boot-2 and reports missing_cwds
                    r_claim = remote_helper.dispatch(['rh', 'claim', 'w1', 'mac-1', 'mac'])
                    self.assertTrue(r_claim['ok'])
                    self.assertEqual(r_claim['workspace']['boot_id'], 'boot-2')
                    self.assertEqual(r_claim['missing_cwds'], [missing_dir])

                    # Subsequent save on boot-2 now succeeds normally
                    post_claim = dict(r_claim['workspace'])
                    r_save2 = remote_helper.dispatch(['rh', 'save', 'mac-1'], stdin_text=json.dumps(post_claim))
                    self.assertTrue(r_save2['ok'])

    def test_ws_sync_host_rebooted_error_cancels_save_and_pauses_workspaces(self) -> None:
        ws_sync._STORE.slots.clear()
        ws_sync.schedule_save(None, None, host='devbox', ws_id='w1')
        self.assertIn(('devbox', 'w1'), ws_sync._STORE.slots)
        fake_boss = types.SimpleNamespace()
        with mock.patch.object(registry, 'find_workspace', return_value=(1, 'devbox:w1')), \
             mock.patch.object(registry, 'is_quitting', return_value=False), \
             mock.patch.object(mux, 'transition_host_workspaces_to_rebooted', return_value=2) as m_tr, \
             mock.patch.object(mux_plugins, 'mark_tab_bars_dirty') as m_dirty, \
             mock.patch.object(mux_plugins, 'notify') as m_notify:
            ok = ws_sync._apply_save_result_on_main(
                fake_boss, 'devbox', 'w1', 'sig1', False, {'error': 'host_rebooted'}, 'host_rebooted'
            )
        self.assertFalse(ok)
        self.assertNotIn(('devbox', 'w1'), ws_sync._STORE.slots)
        m_tr.assert_called_once_with(fake_boss, 'devbox', shpool_state)
        m_dirty.assert_called_once()
        m_notify.assert_called_once()

    def test_claim_workspace_preserves_missing_cwds_and_reattach_card_shows_tip(self) -> None:
        ws_payload = {
            'version': 1,
            'id': 'w1',
            'name': 'dev',
            'owner_client_id': 'mac-1',
            'owner_host': 'mac',
            'generation': 2,
            'rev': 5,
            'next_pane_seq': 2,
            'active_tab_idx': 0,
            'tabs': [{
                'title': '',
                'layout_name': 'splits:split_axis=vertical',
                'active_pane_id': 1,
                'panes': [{'id': 1, 'shpool_session': 'kmux_w1_p1', 'cwd': '/mnt/unmounted/repo', 'cmd': 'nvim'}],
            }],
        }
        with mock.patch.object(
            mux,
            '_run_remote_mux',
            return_value=(True, {'workspace': ws_payload, 'live_sessions': [], 'zmx_ok': True, 'missing_cwds': ['/mnt/unmounted/repo']}, None),
        ):
            claimed, err = mux.claim_workspace('devbox', 'w1', client_id='mac-1', owner_host='mac')
        self.assertIsNone(err)
        self.assertIsNotNone(claimed)
        assert claimed is not None
        self.assertTrue(claimed.get('_resurrecting'))
        self.assertEqual(claimed.get('_missing_cwds'), ['/mnt/unmounted/repo'])

        card = reattach._render('devbox', 'dev', '', 80, 24, reason='rebooted')
        self.assertIn('auth / mounts', card)
        self.assertIn('remote sessions lost', card)

        local_card = reattach._render('local', 'main', '', 80, 24, reason='rebooted')
        self.assertIn('local sessions lost', local_card)
        self.assertIn('Ensure local auth / mounts', local_card)

    def test_remote_helper_macos_boot_id_and_non_traversable_cwd(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ok_dir = os.path.join(td, 'ok')
            no_exec_dir = os.path.join(td, 'noexec')
            missing_dir = os.path.join(td, 'missing')
            os.makedirs(ok_dir)
            os.makedirs(no_exec_dir)
            doc = {
                'tabs': [{
                    'panes': [
                        {'id': 1, 'shpool_session': 'kmux_w1_p1', 'cwd': ok_dir},
                        {'id': 2, 'shpool_session': 'kmux_w1_p2', 'cwd': no_exec_dir},
                        {'id': 3, 'shpool_session': 'kmux_w1_p3', 'cwd': missing_dir},
                    ],
                }],
            }
            orig_access = os.access
            with mock.patch.object(
                remote_helper.os,
                'access',
                side_effect=lambda p, mode: False if p == no_exec_dir else orig_access(p, mode),
            ):
                missing = remote_helper._find_missing_cwds(doc)
            self.assertEqual(missing, [no_exec_dir, missing_dir])

            # macOS kern.bootsessionuuid fallback when /proc boot_id is unavailable
            fake_sysctl = types.SimpleNamespace(returncode=0, stdout='11111111-2222-3333-4444-555555555555\n')
            with mock.patch.object(remote_helper.sys, 'platform', 'darwin'), \
                 mock.patch('builtins.open', side_effect=FileNotFoundError), \
                 mock.patch.object(remote_helper.subprocess, 'run', return_value=fake_sysctl) as m_run:
                bid = remote_helper._detect_boot_id()
            self.assertEqual(bid, '11111111-2222-3333-4444-555555555555')
            self.assertIn('kern.bootsessionuuid', m_run.call_args[0][0])

    def test_open_rebooted_workspace_placeholder_and_ws_sync_pause_on_missing_cwds(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.dict(os.environ, {'KITTY_MUX_STATE_DIR': td}):
                registry.reset_for_tests()
                ws_sync.reset_for_tests()

                class _FakeWin:
                    def __init__(self, wid: int, sname: str) -> None:
                        self.id = wid
                        self.destroyed = False
                        self.created_in_session_name = sname
                        self.user_vars: dict[str, str] = {}

                class _FakeTab:
                    def __init__(self, tid: int, sname: str, wins: list[_FakeWin]) -> None:
                        self.id = tid
                        self.created_in_session_name = sname
                        self.windows = wins
                        self.active_window = wins[0] if wins else None

                class _FakeTM:
                    def __init__(self, ow_id: int) -> None:
                        self.os_window_id = ow_id
                        self.tabs: list[_FakeTab] = []
                        self.active_tab: _FakeTab | None = None
                        self._next_tid = 10
                        self.dirty = 0

                    def add_tabs_from_session(self, _sess: Any, session_name: str = '') -> None:
                        self._next_tid += 1
                        w = _FakeWin(self._next_tid * 10, session_name)
                        w.user_vars['shpool_reattach_placeholder'] = '1'
                        self.tabs.append(_FakeTab(self._next_tid, session_name, [w]))

                    def set_active_tab(self, t: _FakeTab) -> None:
                        self.active_tab = t

                    def mark_tab_bar_dirty(self) -> None:
                        self.dirty += 1

                class _FakeBoss:
                    def __init__(self) -> None:
                        self.tm1 = _FakeTM(1)
                        self.os_window_map = {1: self.tm1}
                        self.active_tab_manager = self.tm1

                boss = _FakeBoss()
                ws_sync._write_desired_open_workspaces([
                    {'host': 'local', 'ws_id': 'w1', 'ws_name': 'main', 'os_window_group': 1},
                ])
                ws_payload = {
                    'version': 1,
                    'id': 'w1',
                    'name': 'main',
                    'owner_client_id': 'c1',
                    'owner_host': 'workstation',
                    'generation': 2,
                    'rev': 5,
                    'next_pane_seq': 3,
                    'active_tab_idx': 0,
                    'tabs': [{
                        'title': 'work',
                        'layout_name': 'splits:split_axis=vertical',
                        'active_pane_id': 1,
                        'panes': [{'id': 1, 'shpool_session': 'kmux_w1_p1', 'cwd': '/mnt/unmounted/repo', 'cmd': 'nvim'}],
                    }],
                    '_resurrecting': True,
                    '_missing_cwds': ['/mnt/unmounted/repo'],
                }

                fake_kitty = types.ModuleType('kitty')
                fake_fdt = types.ModuleType('kitty.fast_data_types')
                fake_fdt.get_options = lambda: object()  # type: ignore[attr-defined]
                fake_fdt.focus_os_window = lambda _ow: None  # type: ignore[attr-defined]
                fake_sess = types.ModuleType('kitty.session')
                fake_sess.append_to_session_history = lambda _s: None  # type: ignore[attr-defined]
                fake_kitty.fast_data_types = fake_fdt  # type: ignore[attr-defined]
                fake_kitty.session = fake_sess  # type: ignore[attr-defined]

                with mock.patch.dict(
                    sys.modules,
                    {'kitty': fake_kitty, 'kitty.fast_data_types': fake_fdt, 'kitty.session': fake_sess},
                ), \
                     mock.patch.object(
                         manifest,
                         'build_reattach_session',
                         side_effect=lambda host, ws_id, ws_name, new_owner_host, os_wid, opts, session_name='', reason='taken_over': (
                             object(),
                             manifest.build_reattach_session_spec(host, ws_id, ws_name, new_owner_host, os_wid, reason=reason),
                         ),
                     ), \
                     mock.patch.object(mux, 'claim_workspace', return_value=(ws_payload, None)), \
                     mock.patch.object(mux, 'open_workspace_in_os_window', side_effect=AssertionError('must pause instead of clobbering CWDs')), \
                     mock.patch.object(mux, 'open_workspace_in_new_os_window', side_effect=AssertionError('must pause instead of clobbering CWDs')), \
                     mock.patch.object(ws_sync.plugins, 'get_plugins', return_value=[]), \
                     mock.patch.object(ws_sync.plugins, 'notify') as m_notify, \
                     mock.patch.object(shpool_state, 'sync_tab_bar_filter'), \
                     mock.patch.object(ws_sync.mainthread, 'run_async', side_effect=lambda fn, cb, **_kw: cb(fn(), None)):
                    ws_sync.begin_startup_auto_reattach(boss)

                sn = shpool_state.make_kitty_session_name('local', 'w1')
                meta = shpool_state.get_os_window_workspace(1, sn)
                self.assertIsNotNone(meta)
                assert meta is not None
                self.assertTrue(meta['detached'])
                self.assertTrue(meta['rebooted'])
                self.assertEqual(len(boss.tm1.tabs), 1)
                self.assertEqual(ws_sync.pending_reattach_count(), 0)
                # Desired set on disk preserves rebooted workspace
                desired = ws_sync._read_desired_open_workspaces()
                self.assertEqual([(r['host'], r['ws_id']) for r in desired], [('local', 'w1')])
                # Notification informs the user why resurrection paused
                m_notify.assert_called_once()
                self.assertIn('Resurrect paused', m_notify.call_args[0][1])
                self.assertIn('/mnt/unmounted/repo', m_notify.call_args[0][2])
                ws_sync.reset_for_tests()
                registry.reset_for_tests()

    def test_telemetry_detects_child_under_resurrect_sh_wrapper(self) -> None:
        # Resurrected pane: `/bin/sh -c 'eval "$1"; ...'` runs child in same pgrp (tpgid == spgrp == spid)
        procs = {
            100: (99, 100, 100, '/bin/sh -c eval "$1"; exec "$SHELL" -l _'),
            101: (100, 100, 100, 'nvim --clean file.txt'),
            200: (199, 200, 200, '-zsh'),
        }
        cmds, argvs = telemetry._resolve_fg_cmds_from_procs(
            [(100, 'kmux_w1_p1'), (200, 'kmux_w1_p2')],
            procs,
        )
        self.assertEqual(cmds['kmux_w1_p1'], ('nvim', 'nvim --clean file.txt'))
        self.assertEqual(argvs['kmux_w1_p1'], ('nvim', ['nvim', '--clean', 'file.txt']))
        # Truly idle shell with no child in foreground pgrp remains idle ('', '')
        self.assertEqual(cmds['kmux_w1_p2'], ('', ''))

    def test_prepare_host_before_resurrect_plugin_hook(self) -> None:
        boss = types.SimpleNamespace()
        # 1. No plugin handles hook -> runs on_ready(True) immediately
        seen: list[bool] = []
        with mock.patch.object(mux_plugins, 'get_plugins', return_value=[]):
            deferred = mux_plugins.prepare_host_before_resurrect(boss, 'devbox', seen.append)
        self.assertFalse(deferred)
        self.assertEqual(seen, [True])

        # 2. External plugin handles on_before_resurrect -> defers reattach_all_rebooted_for_host until ready
        saved_cb: list[Any] = []

        class _FakePlugin:
            __name__ = 'fake_prep'

            @staticmethod
            def on_before_resurrect(_b: Any, h: str, cb: Any) -> bool:
                if h == 'devbox':
                    saved_cb.append(cb)
                    return True
                return False

        registry.register_os_window_workspace(
            1, host='devbox', ws_id='w1', ws_name='dev',
            client_id='c1', owner_host='mac', generation=1, detached=True, rebooted=True,
        )
        with mock.patch.object(mux_plugins, 'get_plugins', return_value=[_FakePlugin]), \
             mock.patch.object(mux, 'reattach_workspace_in_place', return_value=(True, '')) as m_reat:
            started, err = mux.reattach_all_rebooted_for_host(boss, 'devbox', shpool_state)
            self.assertEqual((started, err), (1, ''))
            self.assertEqual(len(saved_cb), 1)
            m_reat.assert_not_called()

            # Aborting preparation does NOT call reattach_workspace_in_place
            saved_cb[0](False)
            m_reat.assert_not_called()

            # Completing preparation triggers reattach_workspace_in_place with _skip_prepare=True
            saved_cb[0](True)
            m_reat.assert_called_once_with(boss, 1, 'devbox', 'w1', shpool_state, _skip_prepare=True)


if __name__ == '__main__':
    unittest.main()
