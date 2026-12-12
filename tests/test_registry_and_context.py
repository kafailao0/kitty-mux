"""Tests for trusted pane registry, moved-pane re-keying, ctl signal auth, and cmdline parsers (P0-2/P0-3/B1-2/B1-3/B1-6)."""

from __future__ import annotations

import importlib
import os
import sys
import types
import unittest

_TESTS_DIR = os.path.dirname(os.path.realpath(__file__))
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)
import _bootstrap  # noqa: E402,F401

from kitty_mux import ctl_server
from kitty_mux import registry
from kitty_mux import remote_context


def _fake_window(
    wid: int,
    os_wid: int = 1,
    *,
    session_name: str = '',
    user_vars: dict | None = None,
    cmdline: list[str] | None = None,
    fg_cmdline: list[str] | None = None,
) -> types.SimpleNamespace:
    child = types.SimpleNamespace(
        cmdline=cmdline or ['/bin/zsh'],
        foreground_cmdline=fg_cmdline or [],
        foreground_processes=[],
        last_reported_cwd=None,
    )
    return types.SimpleNamespace(
        id=wid,
        os_window_id=os_wid,
        created_in_session_name=session_name,
        user_vars=dict(user_vars or {}),
        child=child,
        cmdline=cmdline or ['/bin/zsh'],
        last_reported_cwd=None,
        destroyed=False,
    )


class TestRegistryAndContext(unittest.TestCase):
    def setUp(self) -> None:
        registry.reset_for_tests()

    def tearDown(self) -> None:
        registry.reset_for_tests()

    def test_p0_2b_osc_spoofed_user_vars_cannot_forge_host_or_session(self) -> None:
        win = _fake_window(
            101,
            os_wid=1,
            user_vars={
                'shpool_host': '-oProxyCommand=touch /tmp/pwned',
                'shpool_session': 'victim_sess',
                'shpool_ws_id': 'ws1',
            },
            cmdline=['/bin/zsh'],
        )
        ctx = remote_context.detect_remote_context(win)
        self.assertIsNone(ctx['host'])
        self.assertIsNone(ctx['session'])

        for k in ('shpool_host', 'shpool_session', 'shpool_ws_id'):
            registry.sanitize_reserved_user_var(win, k)
        self.assertNotIn('shpool_host', win.user_vars)
        self.assertNotIn('shpool_session', win.user_vars)
        self.assertNotIn('shpool_ws_id', win.user_vars)

    def test_sanitize_restores_ctl_host_and_wait_token(self) -> None:
        registry.register_pane(
            202,
            host='devbox',
            session='kmux_w1_p1',
            ws_id='w1',
            ws_name='work',
            ctl_host='devbox',
            wait_token='tok-99',
        )
        win = _fake_window(
            202,
            os_wid=1,
            user_vars={
                'shpool_host': 'evil.host',
                'kmux_ctl_host': 'evil.host',
                'kmux_wait_token': 'tampered',
                'kmux_reconnect_host': 'evil.host',
            },
        )
        for k in ('shpool_host', 'kmux_ctl_host', 'kmux_wait_token', 'kmux_reconnect_host'):
            registry.sanitize_reserved_user_var(win, k)
        self.assertEqual(win.user_vars['shpool_host'], 'devbox')
        self.assertEqual(win.user_vars['kmux_ctl_host'], 'devbox')
        self.assertEqual(win.user_vars['kmux_wait_token'], 'tok-99')
        self.assertNotIn('kmux_reconnect_host', win.user_vars)

    def test_b1_2_moved_pane_resolves_to_destination_workspace_and_local_clears_ws(self) -> None:
        registry.register_os_window_workspace(
            1, host='devbox', ws_id='aaa111', ws_name='scratch', client_id='cid', owner_host='mac'
        )
        registry.register_os_window_workspace(
            1, host='devbox', ws_id='bbb222', ws_name='prod', client_id='cid', owner_host='mac'
        )
        win = _fake_window(
            401,
            os_wid=1,
            session_name='devbox:aaa111',
            cmdline=['/usr/bin/python3', remote_context._SSH_SCRIPT_REALPATH, '--session', 'kmux_aaa111_p1', '--ws-id', 'aaa111', 'devbox'],
        )
        tab = types.SimpleNamespace(created_in_session_name='devbox:aaa111', windows=[win])
        # Initially resolves to scratch
        ws0 = registry.get_workspace_for_window(win)
        self.assertEqual(ws0['ws_id'], 'aaa111')

        # Transfer to prod -> registry, user_vars, and session name all point to prod
        registry.transfer_panes_workspace(
            [win],
            dst_host='devbox',
            dst_ws_id='bbb222',
            dst_ws_name='prod',
            dst_session_name='devbox:bbb222',
            tab=tab,
        )
        ws1 = registry.get_workspace_for_window(win)
        self.assertIsNotNone(ws1)
        self.assertEqual(ws1['ws_id'], 'bbb222')
        self.assertEqual(win.user_vars['shpool_ws_id'], 'bbb222')
        self.assertEqual(win.user_vars['shpool_ws_name'], 'prod')
        self.assertEqual(tab.created_in_session_name, 'devbox:bbb222')

        # Transfer to local -> resolves to None (no snap-back to aaa111!)
        registry.transfer_panes_workspace(
            [win],
            dst_host='',
            dst_ws_id='',
            dst_ws_name='',
            dst_session_name='__local__',
            tab=tab,
        )
        self.assertIsNone(registry.get_workspace_for_window(win))
        self.assertNotIn('shpool_ws_id', win.user_vars)
        self.assertEqual(tab.created_in_session_name, '')

    def test_b1_2_register_workspace_never_silently_drops_live_record_in_other_os_window(self) -> None:
        sn1 = registry.register_os_window_workspace(
            1, host='devbox', ws_id='w1', ws_name='work', client_id='cid', owner_host='mac'
        )
        self.assertEqual(sn1, 'devbox:w1')
        # Duplicate registration in OS window 2 must be refused, keeping OS window 1 intact
        sn2 = registry.register_os_window_workspace(
            2, host='devbox', ws_id='w1', ws_name='work', client_id='cid', owner_host='mac'
        )
        self.assertEqual(sn2, '')
        self.assertEqual(registry.find_workspace('devbox', 'w1'), (1, 'devbox:w1'))
        # Explicit rekey moves cleanly
        moved = registry.rekey_workspace_os_window(1, 2, 'devbox:w1')
        self.assertIsNotNone(moved)
        self.assertEqual(registry.find_workspace('devbox', 'w1'), (2, 'devbox:w1'))

    def test_b1_3_ctl_signal_local_only_and_pane_session_preserves_ws_name(self) -> None:
        registry.register_pane(500, host='devbox', session='s1', ws_id='w1', ws_name='prod')
        win = _fake_window(500, os_wid=1, user_vars={'shpool_session': 's1'})
        boss = types.SimpleNamespace(window_id_map={500: win}, all_tab_managers=[])

        # Rejected on remote bound_host
        res_remote = ctl_server._handle_request_on_main(
            boss, 'devbox', {'op': 'signal', 'window_id': 500, 'kind': 'pane_session', 'payload': 's2'}
        )
        self.assertFalse(res_remote['ok'])

        # Accepted on local bound_host and preserves ws_name
        res_local = ctl_server._handle_request_on_main(
            boss, 'local', {'op': 'signal', 'window_id': 500, 'kind': 'pane_session', 'payload': 's2'}
        )
        self.assertTrue(res_local['ok'])
        ident = registry.get_pane_identity(500)
        self.assertEqual(ident['session'], 's2')
        self.assertEqual(ident['ws_name'], 'prod')
        self.assertEqual(ident['ws_id'], 'w1')

    def test_send_local_signal_real_unix_socket_roundtrip(self) -> None:
        import json as _json
        import socket as _socket
        import tempfile as _tempfile
        import threading as _threading
        from unittest import mock as _mock

        received: list[dict] = []
        with _tempfile.TemporaryDirectory() as td:
            sock_path = os.path.join(td, 'kmux-ctl-77777-local.sock')
            srv = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
            srv.bind(sock_path)
            srv.listen(1)

            def _accept() -> None:
                conn, _ = srv.accept()
                try:
                    data = conn.recv(4096)
                    received.append(_json.loads(data.decode('utf-8')))
                    conn.sendall(b'{"ok":true}\n')
                finally:
                    conn.close()
                    srv.close()

            th = _threading.Thread(target=_accept, daemon=True)
            th.start()
            with _mock.patch.dict(os.environ, {'KITTY_MUX_STATE_DIR': td, 'KITTY_WINDOW_ID': '42', 'KITTY_PID': '77777'}):
                ok, err = ctl_server.send_local_signal('reconnect_host', 'devbox')
            th.join(timeout=2.0)

        self.assertTrue(ok, msg=err)
        self.assertEqual(err, '')
        self.assertEqual(received, [{'op': 'signal', 'window_id': 42, 'kind': 'reconnect_host', 'payload': 'devbox'}])

    def test_b1_8_set_var_policy_includes_notify_keys_and_blocks_reserved(self) -> None:
        for allowed in ('notify_priority', 'notify_suppress', 'notify_always', 'tab_badge', 'pin_badge', 'pin_icon', 'tab_name', 'remote_cwd'):
            self.assertTrue(registry.is_ctl_writable_var(allowed), msg=allowed)
        for blocked in (
            'agent_status', 'notify_msg', 'shpool_host', 'shpool_session',
            'shpool_ws_id', 'kmux_ctl_host', 'shpool_reattach', 'open_url',
        ):
            self.assertFalse(registry.is_ctl_writable_var(blocked), msg=blocked)

    def test_osc7_screen_last_reported_cwd_fallback(self) -> None:
        win = _fake_window(
            399,
            os_wid=1,
            cmdline=['/usr/bin/python3', remote_context._SSH_SCRIPT_REALPATH, '--session', 's1', 'devbox'],
        )
        win.screen = types.SimpleNamespace(last_reported_cwd='file://devbox.example.com/home/alice/my%20repo')
        ctx = remote_context.detect_remote_context(win)
        self.assertEqual(ctx['host'], 'devbox')
        self.assertEqual(ctx['cwd'], '/home/alice/my repo')

    def test_p0_3_non_workspace_pane_on_host_b_never_resolves_to_workspace_on_host_a(self) -> None:
        registry.register_os_window_workspace(
            1, host='hostA', ws_id='wsA', ws_name='WorkA', client_id='cid-1', owner_host='mac'
        )
        win_b = _fake_window(
            301,
            os_wid=1,
            session_name='',
            user_vars={'shpool_host': 'hostB', 'shpool_session': 's1'},
            cmdline=['/usr/bin/python3', remote_context._SSH_SCRIPT_REALPATH, '--session', 's1', 'hostB'],
        )
        self.assertIsNone(registry.get_workspace_for_window(win_b))

        win_a = _fake_window(
            302,
            os_wid=1,
            session_name='hostA:wsA',
            cmdline=['/usr/bin/python3', remote_context._SSH_SCRIPT_REALPATH, '--session', 'kmux_wsA_p1', '--ws-id', 'wsA', 'hostA'],
        )
        ws = registry.get_workspace_for_window(win_a)
        self.assertIsNotNone(ws)
        self.assertEqual(ws['host'], 'hostA')
        self.assertEqual(ws['ws_id'], 'wsA')

    def test_b1_6_direct_ssh_and_cmdline_parser_edge_cases(self) -> None:
        # Must NOT misparse non-ssh commands containing 'ssh' as an argument
        self.assertEqual(remote_context.extract_host_from_cmdline(['rsync', '-e', 'ssh', 'notes.txt', 'devbox:']), (None, None))
        self.assertEqual(remote_context.extract_host_from_cmdline(['man', 'ssh', 'config']), (None, None))
        # Must handle bundled short flags like `-vp 22 devbox`
        self.assertEqual(remote_context.extract_host_from_cmdline(['ssh', '-vp', '22', 'devbox']), ('devbox', None))
        self.assertEqual(remote_context.extract_host_from_cmdline(['ssh', '-oBatchMode=yes', 'user@devbox']), ('devbox', None))
        # Must handle `kitten ssh --kitten env=SHPOOL_SESSION=s2 devbox`
        self.assertEqual(
            remote_context.extract_host_from_cmdline(['kitten', 'ssh', '--kitten', 'env=SHPOOL_SESSION=s2', 'devbox']),
            ('devbox', 's2'),
        )
        # Must handle ssh.py with all options + default session 'main' when not --auto
        parsed = remote_context.parse_ssh_py_argv([
            '--ws-id', 'w1',
            '--client-id', 'mac-1-ab',
            '--connect-timeout', '15',
            '--dir=/srv/app',
            '--resurrect-cmd', 'nvim main.py',
            '--prefill-cmd', 'pytest -q',
            '--once',
            '--',
            'devbox.example.com',
        ])
        self.assertEqual(parsed['host'], 'devbox.example.com')
        self.assertEqual(parsed['session'], 'main')
        self.assertEqual(parsed['ws_id'], 'w1')
        self.assertEqual(parsed['dir'], '/srv/app')

    def test_negative_cache_avoids_repeated_cmdline_inspection(self) -> None:
        calls = 0

        class CountingWindow:
            id = 999
            destroyed = False
            @property
            def child(self):
                nonlocal calls
                calls += 1
                return types.SimpleNamespace(cmdline=['/bin/zsh'])
            cmdline = ['/bin/zsh']

        w = CountingWindow()
        self.assertIsNone(registry.resolve_pane_identity(w))
        first_calls = calls
        self.assertIsNone(registry.resolve_pane_identity(w))
        self.assertEqual(calls, first_calls)

    def test_canonical_session_key_maps_non_workspace_sessions_to_local(self) -> None:
        ws_set = {'devbox:abc123'}
        self.assertEqual(registry.canonical_session_key('', ws_set), registry.LOCAL_SESSION_KEY)
        self.assertEqual(registry.canonical_session_key('last', ws_set), registry.LOCAL_SESSION_KEY)
        self.assertEqual(registry.canonical_session_key('startup', ws_set), registry.LOCAL_SESSION_KEY)
        self.assertEqual(registry.canonical_session_key('devbox:abc123', ws_set), 'devbox:abc123')

    def test_client_identity_survives_module_reload(self) -> None:
        cid1, host1 = registry.get_client_identity()
        importlib.reload(registry)
        cid2, host2 = registry.get_client_identity()
        self.assertEqual(cid1, cid2)
        self.assertEqual(host1, host2)

    def test_extract_osc7_cwd_handles_bytes_file_and_kitty_shell_cwd(self) -> None:
        self.assertEqual(remote_context.extract_osc7_cwd('/home/alice/proj'), '/home/alice/proj')
        self.assertEqual(
            remote_context.extract_osc7_cwd('file://devbox/home/alice/my%20proj'),
            '/home/alice/my proj',
        )
        # Kitty Screen.last_reported_cwd can be bytes
        self.assertEqual(
            remote_context.extract_osc7_cwd(b'file://devbox/home/alice/my%20proj'),
            '/home/alice/my proj',
        )
        # kitty-shell-cwd:// carries raw (non-percent-encoded) paths including '#' and '%'
        self.assertEqual(
            remote_context.extract_osc7_cwd(b'kitty-shell-cwd://devbox/home/alice/dir#1/100%'),
            '/home/alice/dir#1/100%',
        )
        self.assertIsNone(remote_context.extract_osc7_cwd('kitty-shell-cwd://devbox'))
        self.assertIsNone(remote_context.extract_osc7_cwd(None))

        # detect_remote_context decodes bytes screen.last_reported_cwd when remote_cwd is unset
        w = _fake_window(
            401,
            cmdline=['/usr/bin/python3', remote_context._SSH_SCRIPT_REALPATH, '--session', 'main', 'devbox'],
            user_vars={},
        )
        w.screen = types.SimpleNamespace(last_reported_cwd=b'kitty-shell-cwd://devbox/srv/work#2')
        ctx = remote_context.detect_remote_context(w)
        self.assertEqual(ctx['cwd'], '/srv/work#2')


if __name__ == '__main__':
    unittest.main()
