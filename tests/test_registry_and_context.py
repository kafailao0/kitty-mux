"""Tests for trusted pane registry, control nonces, workspace resolution (P0-2, P0-3), and cmdline parsers."""

from __future__ import annotations

import importlib
import os
import sys
import types
import unittest

_REPO_PARENT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
if _REPO_PARENT not in sys.path:
    sys.path.insert(0, _REPO_PARENT)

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
        # Local zsh pane where untrusted terminal output emitted OSC 1337 SetUserVar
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

        # Sanitizing reserved vars strips the spoofed keys
        for k in ('shpool_host', 'shpool_session', 'shpool_ws_id'):
            registry.sanitize_reserved_user_var(win, k)
        self.assertNotIn('shpool_host', win.user_vars)
        self.assertNotIn('shpool_session', win.user_vars)
        self.assertNotIn('shpool_ws_id', win.user_vars)

    def test_p0_2b_registered_pane_identity_restored_after_osc_tampering(self) -> None:
        registry.register_pane(202, host='devbox', session='kmux_w1_p1', ws_id='w1', ws_name='work')
        win = _fake_window(
            202,
            os_wid=1,
            user_vars={'shpool_host': 'evil.host', 'shpool_session': 'other'},
        )
        ctx = remote_context.detect_remote_context(win)
        self.assertEqual(ctx['host'], 'devbox')
        self.assertEqual(ctx['session'], 'kmux_w1_p1')

        registry.sanitize_reserved_user_var(win, 'shpool_host')
        self.assertEqual(win.user_vars['shpool_host'], 'devbox')

    def test_p0_2a_control_nonce_lifecycle(self) -> None:
        nonce = registry.issue_control_nonce(host='devbox', ws_id='w1', is_placeholder=True)
        # Wrong format / forged nonce rejected
        self.assertEqual(registry.verify_control_nonce(50, 'reconnect:1:evil:w1', require_placeholder=True), (None, ''))
        self.assertEqual(registry.verify_control_nonce(50, '0' * 32 + ':reconnect', require_placeholder=True), (None, ''))
        # Valid nonce succeeds and binds to window 50
        rec, payload = registry.verify_control_nonce(50, f'{nonce}:reconnect', require_placeholder=True)
        self.assertIsNotNone(rec)
        self.assertEqual(payload, 'reconnect')
        self.assertEqual(rec['host'], 'devbox')
        self.assertEqual(rec['ws_id'], 'w1')
        # Cannot be reused by another window
        self.assertEqual(registry.verify_control_nonce(51, f'{nonce}:reconnect', require_placeholder=True), (None, ''))
        # Wrong placeholder expectation rejected
        self.assertEqual(registry.verify_control_nonce(50, f'{nonce}:reconnect', require_placeholder=False), (None, ''))
        # Unregistering pane revokes nonce
        registry.unregister_pane(50)
        self.assertEqual(registry.verify_control_nonce(50, f'{nonce}:reconnect', require_placeholder=True), (None, ''))

    def test_p0_3_non_workspace_pane_on_host_b_never_resolves_to_workspace_on_host_a(self) -> None:
        # OS window 1 hosts workspace W on hostA
        registry.register_os_window_workspace(
            1,
            host='hostA',
            ws_id='wsA',
            ws_name='WorkA',
            client_id='cid-1',
            owner_host='mac',
        )
        # Another pane in OS window 1 is a standalone remote zmx pane on hostB
        win_b = _fake_window(
            301,
            os_wid=1,
            session_name='',
            user_vars={'shpool_host': 'hostB', 'shpool_session': 's1'},
            cmdline=['/usr/bin/python3', '/Users/u/.config/kitty/kitty_mux/ssh.py', '--session', 's1', 'hostB'],
        )
        # Must NOT fall back to workspace W@hostA!
        self.assertIsNone(registry.get_workspace_for_window(win_b))

        # Meanwhile a real pane of W@hostA resolves cleanly
        win_a = _fake_window(
            302,
            os_wid=1,
            session_name='hostA:wsA',
            cmdline=['/usr/bin/python3', '/Users/u/.config/kitty/kitty_mux/ssh.py', '--session', 'kmux_wsA_p1', '--ws-id', 'wsA', 'hostA'],
        )
        ws = registry.get_workspace_for_window(win_a)
        self.assertIsNotNone(ws)
        self.assertEqual(ws['host'], 'hostA')
        self.assertEqual(ws['ws_id'], 'wsA')

    def test_parse_ssh_py_argv_all_options(self) -> None:
        parsed = remote_context.parse_ssh_py_argv([
            '--session', 'kmux_w1_p3',
            '--ws-id', 'w1',
            '--client-id', 'mac-1-ab',
            '--connect-timeout', '15',
            '--dir', '/srv/app',
            '--resurrect-cmd', 'nvim main.py',
            '--prefill-cmd', 'pytest -q',
            '--once',
            '--',
            'devbox.example.com',
        ])
        self.assertEqual(parsed['host'], 'devbox.example.com')
        self.assertEqual(parsed['session'], 'kmux_w1_p3')
        self.assertEqual(parsed['ws_id'], 'w1')
        self.assertEqual(parsed['dir'], '/srv/app')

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


if __name__ == '__main__':
    unittest.main()
