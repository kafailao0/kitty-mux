"""Tests for ephemeral SSH tunneling (config, tunnels manager, ctl_server RPCs, kmux CLI)."""

from __future__ import annotations

from collections import deque
import contextlib
import importlib
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

_TESTS_DIR = os.path.dirname(os.path.realpath(__file__))
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)
import _bootstrap  # noqa: F401

from kitty_mux import config, ctl_server, kmux_ctl, tunnels


def _make_cfg(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        'enabled': True,
        'allow_hosts': ['devbox.example.com', '*.lab.example.com'],
        'allow_local_forward': True,
        'allow_remote_forward': True,
        'allowed_local_ports': [9222, 8443],
        'blocked_local_ports': [],
        'min_port': 1024,
        'default_ttl': '1h',
        'max_ttl': '4h',
        'max_per_host': 8,
        'max_total': 16,
        'notify': True,
    }
    base.update(overrides)
    return {'tunnels': base}


class TestTunnelConfig(unittest.TestCase):
    def test_parse_duration_secs_valid(self) -> None:
        self.assertEqual(config.parse_duration_secs(60), 60)
        self.assertEqual(config.parse_duration_secs(90.4), 90)
        self.assertEqual(config.parse_duration_secs('120'), 120)
        self.assertEqual(config.parse_duration_secs('30s'), 30)
        self.assertEqual(config.parse_duration_secs('15m'), 900)
        self.assertEqual(config.parse_duration_secs('2h'), 7200)
        self.assertEqual(config.parse_duration_secs('1h30m'), 5400)
        self.assertEqual(config.parse_duration_secs('1h 5m 10s'), 3910)
        self.assertEqual(config.parse_duration_secs('1d'), 86400)

    def test_parse_duration_secs_invalid(self) -> None:
        for bad in (None, True, False, 0, -1, float('nan'), float('inf'), '', '   ', '0s', '5x', '1h2h', 'abc'):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    config.parse_duration_secs(bad)

    def test_defaults_and_toml_fallback_parsing(self) -> None:
        tcfg = config.get_tunnels_config({})
        self.assertFalse(tcfg['enabled'])
        self.assertEqual(tcfg['allow_hosts'], [])
        self.assertTrue(tcfg['allow_local_forward'])
        self.assertFalse(tcfg['allow_remote_forward'])
        self.assertEqual(tcfg['allowed_local_ports'], frozenset())
        self.assertEqual(tcfg['min_port'], 1024)
        self.assertEqual(tcfg['default_ttl_secs'], 3600)
        self.assertEqual(tcfg['max_ttl_secs'], 14400)

        parsed = config._parse_toml_fallback(
            '[tunnels]\n'
            'enabled = true\n'
            'allow_hosts = ["*.example.com"]\n'
            'allow_remote_forward = true\n'
            'allowed_local_ports = [8443, 9222]\n'
            'default_ttl = "30m"\n'
            'max_ttl = "2h"\n'
        )
        tcfg2 = config.get_tunnels_config(parsed)
        self.assertTrue(tcfg2['enabled'])
        self.assertEqual(tcfg2['allowed_local_ports'], frozenset((8443, 9222)))
        self.assertEqual(tcfg2['default_ttl_secs'], 1800)
        self.assertEqual(tcfg2['max_ttl_secs'], 7200)
        self.assertTrue(config.is_tunnel_host_allowed('box.example.com', tcfg2))
        self.assertFalse(config.is_tunnel_host_allowed('box.other.net', tcfg2))
        self.assertTrue(config.is_tunnel_host_allowed('local', tcfg2))


class TestTunnelManager(unittest.TestCase):
    def setUp(self) -> None:
        with tunnels._LOCK:
            tunnels._STORE.tunnels.clear()
            tunnels._STORE.last_poll_mono = 0.0
        self.cancel_calls: list[tuple[str, str, str]] = []

        def _fake_cancel(host: str, ssh_flag: str, spec: str, timeout: float = 2.0) -> bool:
            self.cancel_calls.append((host, ssh_flag, spec))
            return True

        self._p_cancel = mock.patch.object(tunnels, '_cancel_via_mux', side_effect=_fake_cancel)
        self._p_dirty = mock.patch.object(tunnels, '_notify_dirty')
        self._p_free = mock.patch.object(tunnels, '_is_local_port_free', return_value=True)
        self._p_cm = mock.patch.object(tunnels, '_get_control_master_pid', return_value=42424)
        self._p_cancel.start()
        self._p_dirty.start()
        self._p_free.start()
        self._p_cm.start()

    def tearDown(self) -> None:
        with tunnels._LOCK:
            tunnels._STORE.tunnels.clear()
        self._p_cm.stop()
        self._p_free.stop()
        self._p_dirty.stop()
        self._p_cancel.stop()

    def test_remote_policy_guards(self) -> None:
        # Disabled
        r = tunnels.open_tunnel(
            host='devbox.example.com', direction='to_local', target_port=8080,
            caller_host='devbox.example.com', cfg=_make_cfg(enabled=False),
        )
        self.assertFalse(r['ok'])
        self.assertIn('disabled', r['error'])

        # Host not allowlisted
        r = tunnels.open_tunnel(
            host='stranger.example.org', direction='to_local', target_port=8080,
            caller_host='stranger.example.org', cfg=_make_cfg(),
        )
        self.assertFalse(r['ok'])
        self.assertIn('allow_hosts', r['error'])

        # Cross-host target spoof blocked
        r = tunnels.open_tunnel(
            host='other.lab.example.com', direction='to_local', target_port=8080,
            caller_host='devbox.example.com', cfg=_make_cfg(),
        )
        self.assertFalse(r['ok'])
        self.assertIn('own host', r['error'])

        # to_remote disabled
        r = tunnels.open_tunnel(
            host='devbox.example.com', direction='to_remote', target_port=9222,
            caller_host='devbox.example.com', cfg=_make_cfg(allow_remote_forward=False),
        )
        self.assertFalse(r['ok'])
        self.assertIn('disabled', r['error'])

        # to_remote enabled but empty allowlist -> fail-closed
        r = tunnels.open_tunnel(
            host='devbox.example.com', direction='to_remote', target_port=9222,
            caller_host='devbox.example.com', cfg=_make_cfg(allowed_local_ports=[]),
        )
        self.assertFalse(r['ok'])
        self.assertIn('allowed_local_ports', r['error'])

        # to_remote port not in allowlist
        r = tunnels.open_tunnel(
            host='devbox.example.com', direction='to_remote', target_port=5432,
            caller_host='devbox.example.com', cfg=_make_cfg(allowed_local_ports=[9222]),
        )
        self.assertFalse(r['ok'])
        self.assertIn('5432', r['error'])

        # TTL bounds
        r = tunnels.open_tunnel(
            host='devbox.example.com', direction='to_local', target_port=8080,
            ttl='10s', caller_host='devbox.example.com', cfg=_make_cfg(),
        )
        self.assertFalse(r['ok'])
        r = tunnels.open_tunnel(
            host='devbox.example.com', direction='to_local', target_port=8080,
            ttl='8h', caller_host='devbox.example.com', cfg=_make_cfg(max_ttl='4h'),
        )
        self.assertFalse(r['ok'])
        self.assertIn('max_ttl', r['error'])

        # min_port & blocked_local_ports
        r = tunnels.open_tunnel(
            host='devbox.example.com', direction='to_local', target_port=80,
            caller_host='devbox.example.com', cfg=_make_cfg(),
        )
        self.assertFalse(r['ok'])
        self.assertIn('min_port', r['error'])

        r = tunnels.open_tunnel(
            host='devbox.example.com', direction='to_local', target_port=8080,
            bind_port=6000, caller_host='devbox.example.com', cfg=_make_cfg(blocked_local_ports=[6000]),
        )
        self.assertFalse(r['ok'])
        self.assertIn('blocked', r['error'])

    def test_local_caller_bypasses_remote_allowlist(self) -> None:
        with mock.patch.object(tunnels, '_open_via_mux', return_value=(True, None, '', False)) as m_open:
            r = tunnels.open_tunnel(
                host='devbox.example.com',
                direction='to_remote',
                target_port=5432,
                caller_host='local',
                cfg={'tunnels': {'enabled': False}},
            )
        self.assertTrue(r['ok'], r)
        self.assertFalse(r['_notify'])
        m_open.assert_called_once_with(
            'devbox.example.com', '-R', '127.0.0.1:5432:127.0.0.1:5432', needs_alloc=False,
        )

    def test_open_dynamic_port_and_cancel_exact_spec(self) -> None:
        with mock.patch.object(tunnels, '_open_via_mux', return_value=(True, 54321, '', False)) as m_open:
            r = tunnels.open_tunnel(
                host='devbox.example.com',
                direction='to_local',
                target_port=3000,
                bind_port=0,
                ttl='2h',
                label='web preview\n',
                caller_host='devbox.example.com',
                caller_session='kmux_dev_p1',
                cfg=_make_cfg(),
            )
        self.assertTrue(r['ok'], r)
        self.assertTrue(r['_notify'])
        tun = r['tunnel']
        self.assertEqual(tun['local_port'], 54321)
        self.assertEqual(tun['remote_port'], 3000)
        self.assertEqual(tun['url'], 'http://localhost:54321')
        self.assertEqual(tun['label'], 'web preview')
        self.assertEqual(tun['ttl_secs'], 7200)
        m_open.assert_called_once_with(
            'devbox.example.com', '-L', '127.0.0.1:0:127.0.0.1:3000', needs_alloc=True,
        )

        # Remote caller on another host cannot see or close it
        self.assertEqual(tunnels.snapshot(caller_host='other.lab.example.com'), [])
        c_other = tunnels.close_tunnel(tun['id'], caller_host='other.lab.example.com')
        self.assertFalse(c_other['ok'])

        c = tunnels.close_tunnel(tun['id'], caller_host='devbox.example.com')
        self.assertTrue(c['ok'])
        self.assertEqual(self.cancel_calls, [('devbox.example.com', '-L', '127.0.0.1:54321:127.0.0.1:3000')])

    def test_omitted_local_port_falls_back_to_zero_when_busy(self) -> None:
        with mock.patch.object(tunnels, '_is_local_port_free', return_value=False), \
                mock.patch.object(tunnels, '_open_via_mux', return_value=(True, 51111, '', False)) as m_open:
            r = tunnels.open_tunnel(
                host='devbox.example.com', direction='to_local', target_port=8080,
                caller_host='devbox.example.com', cfg=_make_cfg(),
            )
        self.assertTrue(r['ok'])
        self.assertEqual(r['tunnel']['local_port'], 51111)
        m_open.assert_called_once_with('devbox.example.com', '-L', '127.0.0.1:0:127.0.0.1:8080', needs_alloc=True)

        # Explicit local port fails cleanly when busy
        with mock.patch.object(tunnels, '_is_local_port_free', return_value=False):
            r2 = tunnels.open_tunnel(
                host='devbox.example.com', direction='to_local', target_port=8080,
                bind_port=8080, caller_host='devbox.example.com', cfg=_make_cfg(),
            )
        self.assertFalse(r2['ok'])
        self.assertIn('already in use', r2['error'])

    def test_standalone_fallback_when_mux_dead(self) -> None:
        fake_proc = mock.MagicMock()
        fake_proc.poll.return_value = None
        fake_proc.pid = 99999
        with mock.patch.object(tunnels, '_open_via_mux', return_value=(False, None, 'dead', True)), \
                mock.patch.object(
                    tunnels, '_open_via_standalone',
                    return_value=(True, fake_proc, deque(maxlen=5), 49999, ''),
                ) as m_sa, \
                mock.patch.object(tunnels, '_kill_proc') as m_kill:
            r = tunnels.open_tunnel(
                host='devbox.example.com', direction='to_local', target_port=8000,
                bind_port=0, caller_host='devbox.example.com', cfg=_make_cfg(),
            )
            self.assertTrue(r['ok'], r)
            self.assertFalse(r['tunnel']['via_mux'])
            self.assertEqual(r['tunnel']['local_port'], 49999)
            m_sa.assert_called_once()
            tunnels.close_tunnel(r['tunnel']['id'], caller_host='local')
            m_kill.assert_called_once_with(fake_proc)

    def test_extend_cap_and_reap_drop_and_sleep_expiry(self) -> None:
        with mock.patch.object(tunnels, '_open_via_mux', return_value=(True, None, '', False)):
            r1 = tunnels.open_tunnel(
                host='devbox.example.com', direction='to_local', target_port=8080,
                ttl='1h', caller_host='devbox.example.com', cfg=_make_cfg(max_ttl='2h'),
            )
            r2 = tunnels.open_tunnel(
                host='devbox.example.com', direction='to_local', target_port=8081,
                ttl='1h', caller_host='devbox.example.com', cfg=_make_cfg(max_ttl='2h'),
            )
        tid1 = r1['tunnel']['id']
        tid2 = r2['tunnel']['id']

        ext = tunnels.extend_tunnel(tid1, caller_host='devbox.example.com', ttl='3h', cfg=_make_cfg(max_ttl='2h'))
        self.assertTrue(ext['ok'])
        self.assertLessEqual(ext['tunnel']['remaining_secs'], 7200)
        self.assertGreaterEqual(ext['tunnel']['remaining_secs'], 7190)

        # Simulate ControlMaster PID death on tid1 -> marked dropped, wait_event set
        ev1 = tunnels.get_wait_event(tid1)
        assert ev1 is not None
        with tunnels._LOCK:
            tunnels._STORE.tunnels[tid1]['cm_pid'] = 11111
            tunnels._STORE.tunnels[tid2]['cm_pid'] = 22222
        with mock.patch.object(tunnels, '_pid_alive', side_effect=lambda p: p == 22222):
            changed = tunnels.reap_and_poll(force=True)
        self.assertTrue(changed)
        self.assertTrue(ev1.is_set())
        cur1 = tunnels.get_tunnel(tid1)
        assert cur1 is not None
        self.assertEqual(cur1['status'], 'dropped')
        # Cannot extend dropped tunnel
        self.assertFalse(tunnels.extend_tunnel(tid1, caller_host='local', ttl='1h')['ok'])

        # Simulate macOS sleep: wall-clock jumps forward while monotonic stays unchanged
        ev2 = tunnels.get_wait_event(tid2)
        assert ev2 is not None
        with mock.patch.object(tunnels.time, 'time', return_value=time.time() + 10000), \
                mock.patch.object(tunnels, '_pid_alive', return_value=True), \
                mock.patch.object(tunnels, '_cancel_records_async') as m_async:
            changed2 = tunnels.reap_and_poll(force=True)
        self.assertTrue(changed2)
        self.assertTrue(ev2.is_set())
        self.assertIsNone(tunnels.get_tunnel(tid2))
        m_async.assert_called_once()

    def test_limits_and_reload_preservation(self) -> None:
        cfg = _make_cfg(max_per_host=1, max_total=2)
        with mock.patch.object(tunnels, '_open_via_mux', return_value=(True, None, '', False)):
            r1 = tunnels.open_tunnel(host='devbox.example.com', direction='to_local', target_port=8080, cfg=cfg)
            self.assertTrue(r1['ok'])
            r2 = tunnels.open_tunnel(host='devbox.example.com', direction='to_local', target_port=8081, cfg=cfg)
            self.assertFalse(r2['ok'])
            self.assertIn('limit', r2['error'])

        ver_before = tunnels.get_version()
        reloaded = importlib.reload(tunnels)
        self.assertEqual(reloaded.get_version(), ver_before)
        self.assertEqual(len(reloaded.snapshot()), 1)

    def test_parse_allocated_port(self) -> None:
        self.assertEqual(tunnels._parse_allocated_port('54321\n'), 54321)
        self.assertEqual(
            tunnels._parse_allocated_port('Allocated port 41234 for remote forward to 127.0.0.1:9222\n'),
            41234,
        )
        self.assertEqual(
            tunnels._parse_allocated_port('debug1: Local forwarding listening on 127.0.0.1 port 41235.\n'),
            41235,
        )
        self.assertIsNone(tunnels._parse_allocated_port('not a port'))


class TestTunnelCtlServer(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.remote_sock = os.path.join(self._td.name, 'ctl-remote.sock')
        self.local_sock = os.path.join(self._td.name, 'ctl-local.sock')
        self._prev_boss = ctl_server._STORE.boss_ref[0]
        ctl_server._STORE.boss_ref[0] = types.SimpleNamespace(all_windows=())
        with tunnels._LOCK:
            tunnels._STORE.tunnels.clear()
        self.srv_remote = ctl_server._HostCtlServer('devbox.example.com', self.remote_sock)
        self.srv_local = ctl_server._HostCtlServer('local', self.local_sock)
        self.assertTrue(self.srv_remote.start())
        self.assertTrue(self.srv_local.start())

    def tearDown(self) -> None:
        self.srv_remote.stop()
        self.srv_local.stop()
        ctl_server._STORE.boss_ref[0] = self._prev_boss
        with tunnels._LOCK:
            tunnels._STORE.tunnels.clear()
        self._td.cleanup()

    def _rpc(self, sock_path: str, payload: dict[str, object]) -> dict[str, object]:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(5.0)
            s.connect(sock_path)
            s.sendall((json.dumps(payload) + '\n').encode('utf-8'))
            data = s.recv(65536).decode('utf-8').splitlines()[0]
            return json.loads(data)

    def test_remote_and_local_rpc_scoping(self) -> None:
        cfg = _make_cfg()
        with mock.patch.object(config, 'load_config', return_value=cfg), \
                mock.patch.object(tunnels, '_get_control_master_pid', return_value=os.getpid()), \
                mock.patch.object(tunnels, '_pid_alive', return_value=True), \
                mock.patch.object(tunnels, '_is_local_port_free', return_value=True), \
                mock.patch.object(tunnels, '_open_via_mux', return_value=(True, None, '', False)), \
                mock.patch.object(tunnels, '_cancel_via_mux', return_value=True), \
                mock.patch.object(ctl_server, '_notify_tunnel_opened') as m_notify:
            # Remote cannot target other host or local
            bad1 = self._rpc(self.remote_sock, {'op': 'tunnel_open', 'host': 'other.example.com', 'direction': 'to_local', 'target_port': 8080})
            self.assertFalse(bad1['ok'])
            bad2 = self._rpc(self.remote_sock, {'op': 'tunnel_open', 'host': 'local', 'direction': 'to_local', 'target_port': 8080})
            self.assertFalse(bad2['ok'])

            # Remote opens for itself
            opened = self._rpc(self.remote_sock, {'op': 'tunnel_open', 'direction': 'to_local', 'target_port': 8080, 'label': 'app'})
            self.assertTrue(opened['ok'], opened)
            tid = opened['tunnel']['id']
            m_notify.assert_called_once()

            # Local must pass --host to open
            bad_loc = self._rpc(self.local_sock, {'op': 'tunnel_open', 'direction': 'to_local', 'target_port': 8081})
            self.assertFalse(bad_loc['ok'])

            # Local opens on another host
            opened2 = self._rpc(self.local_sock, {'op': 'tunnel_open', 'host': 'other.lab.example.com', 'direction': 'to_local', 'target_port': 8081})
            self.assertTrue(opened2['ok'], opened2)

            # Remote sees only its own tunnel; local sees both
            r_ls = self._rpc(self.remote_sock, {'op': 'tunnel_ls'})
            self.assertEqual([t['id'] for t in r_ls['tunnels']], [tid])
            l_ls = self._rpc(self.local_sock, {'op': 'tunnel_ls'})
            self.assertEqual(len(l_ls['tunnels']), 2)
            l_filt = self._rpc(self.local_sock, {'op': 'tunnel_ls', 'host': 'other.lab.example.com'})
            self.assertEqual(len(l_filt['tunnels']), 1)

            # Extend & close
            ext = self._rpc(self.remote_sock, {'op': 'tunnel_extend', 'id': tid, 'ttl': '30m'})
            self.assertTrue(ext['ok'])
            cls = self._rpc(self.local_sock, {'op': 'tunnel_close', 'all': True})
            self.assertTrue(cls['ok'])
            self.assertEqual(cls['count'], 2)

    def test_wait_closes_tunnel_on_disconnect_and_notifies_on_external_close(self) -> None:
        cfg = _make_cfg()
        with mock.patch.object(config, 'load_config', return_value=cfg), \
                mock.patch.object(tunnels, '_get_control_master_pid', return_value=os.getpid()), \
                mock.patch.object(tunnels, '_pid_alive', return_value=True), \
                mock.patch.object(tunnels, '_is_local_port_free', return_value=True), \
                mock.patch.object(tunnels, '_open_via_mux', return_value=(True, None, '', False)), \
                mock.patch.object(tunnels, '_cancel_via_mux', return_value=True), \
                mock.patch.object(ctl_server, '_notify_tunnel_opened'):
            # 1) Client disconnect closes tunnel automatically
            s1 = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s1.settimeout(5.0)
            s1.connect(self.remote_sock)
            s1.sendall((json.dumps({'op': 'tunnel_open', 'direction': 'to_local', 'target_port': 8080, 'wait': True}) + '\n').encode('utf-8'))
            line1 = s1.recv(65536).decode('utf-8').splitlines()[0]
            resp1 = json.loads(line1)
            self.assertTrue(resp1['ok'])
            self.assertTrue(resp1['waiting'])
            tid1 = resp1['tunnel']['id']
            s1.close()

            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and tunnels.get_tunnel(tid1) is not None:
                time.sleep(0.05)
            self.assertIsNone(tunnels.get_tunnel(tid1))

            # 2) External close sends closed event on waiting socket
            s2 = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s2.settimeout(5.0)
            s2.connect(self.remote_sock)
            try:
                s2.sendall((json.dumps({'op': 'tunnel_open', 'direction': 'to_local', 'target_port': 8081, 'wait': True}) + '\n').encode('utf-8'))
                first = json.loads(s2.recv(65536).decode('utf-8').splitlines()[0])
                tid2 = first['tunnel']['id']
                tunnels.close_tunnel(tid2, caller_host='local')
                second_raw = s2.recv(65536).decode('utf-8').splitlines()[0]
                second = json.loads(second_raw)
                self.assertEqual(second['event'], 'closed')
                self.assertEqual(second['id'], tid2)
            finally:
                s2.close()

            # 3) ControlMaster drop sends dropped event on waiting socket
            with mock.patch.object(tunnels, '_pid_alive', return_value=False):
                with tunnels._LOCK:
                    tunnels._STORE.last_poll_mono = 0.0
                s3 = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                s3.settimeout(5.0)
                s3.connect(self.remote_sock)
                try:
                    s3.sendall((json.dumps({'op': 'tunnel_open', 'direction': 'to_local', 'target_port': 8082, 'wait': True}) + '\n').encode('utf-8'))
                    buf = ''
                    while buf.count('\n') < 2:
                        chunk = s3.recv(65536).decode('utf-8')
                        if not chunk:
                            break
                        buf += chunk
                    lines = [ln for ln in buf.splitlines() if ln.strip()]
                    self.assertGreaterEqual(len(lines), 2, lines)
                    ev = json.loads(lines[1])
                    self.assertEqual(ev['event'], 'dropped')
                finally:
                    s3.close()


class TestTunnelCli(unittest.TestCase):
    def test_cli_open_ls_extend_close(self) -> None:
        calls: list[dict[str, object]] = []

        def _fake_rpc(req: dict[str, object], timeout: float = 18.0, **_kw: object) -> dict[str, object]:
            calls.append(dict(req))
            op = req['op']
            if op == 'tunnel_open':
                return {
                    'ok': True,
                    'tunnel': {
                        'id': 'abcd1234',
                        'host': 'devbox.example.com',
                        'direction': req['direction'],
                        'local_port': 8080 if req['direction'] == 'to_local' else 9222,
                        'remote_port': 8080 if req['direction'] == 'to_local' else 50000,
                        'remaining_secs': 7200,
                        'label': req.get('label', ''),
                        'status': 'live',
                    },
                }
            if op == 'tunnel_ls':
                return {'ok': True, 'tunnels': []}
            if op == 'tunnel_extend':
                return {'ok': True, 'tunnel': {'id': req['id'], 'remaining_secs': 10800}}
            if op == 'tunnel_close':
                return {'ok': True, 'count': 1}
            return {'ok': False, 'error': 'unexpected'}

        with mock.patch.object(kmux_ctl, '_rpc_call', side_effect=_fake_rpc):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = kmux_ctl.main(['tunnel', 'open', '--to-local', '8080', '--ttl', '2h', '--label', 'docs'])
            self.assertEqual(rc, 0)
            self.assertIn('http://localhost:8080', buf.getvalue())
            self.assertEqual(calls[-1]['direction'], 'to_local')
            self.assertEqual(calls[-1]['target_port'], 8080)
            self.assertIsNone(calls[-1]['bind_port'])

            buf2 = io.StringIO()
            with contextlib.redirect_stdout(buf2):
                rc2 = kmux_ctl.main(['tunnel', 'open', '--to-remote', '9222', '--remote-port', '0', '--json'])
            self.assertEqual(rc2, 0)
            self.assertTrue(json.loads(buf2.getvalue())['ok'])
            self.assertEqual(calls[-1]['direction'], 'to_remote')
            self.assertEqual(calls[-1]['bind_port'], 0)

            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(kmux_ctl.main(['tunnel', 'open', '--to-local', '8080', '--remote-port', '8081']), 2)
                self.assertEqual(kmux_ctl.main(['tunnel', 'open', '--to-remote', '9222', '--local-port', '9223']), 2)
                self.assertEqual(kmux_ctl.main(['tunnel', 'close']), 2)

            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(kmux_ctl.main(['tunnel', 'ls']), 0)
                self.assertEqual(kmux_ctl.main(['tunnel', 'extend', 'abcd1234', '--ttl', '1h']), 0)
                self.assertEqual(kmux_ctl.main(['tunnel', 'close', 'abcd1234']), 0)
                self.assertEqual(kmux_ctl.main(['tunnel', 'close', '--all']), 0)
                self.assertEqual(kmux_ctl.main(['tunnel']), 2)


if __name__ == '__main__':
    unittest.main()
