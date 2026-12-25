"""Tests for bidirectional cross-host `kmux --host` policy, ctl_server RPCs, and CLI."""

from __future__ import annotations

import base64
import io
import json
import os
import socket
import subprocess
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

from kitty_mux import config as mux_config
from kitty_mux import ctl_server
from kitty_mux import kmux_ctl
from kitty_mux import mainthread
from kitty_mux import registry
from kitty_mux import ssh_util


def _send_sock_rpc(sock_path: str, req: dict[str, object], timeout: float = 5.0) -> dict[str, object]:
    raw = (json.dumps(req, separators=(',', ':')) + '\n').encode('utf-8')
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(timeout)
        s.connect(sock_path)
        s.sendall(raw)
        buf = b''
        while b'\n' not in buf:
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
    return json.loads(buf.split(b'\n', 1)[0].decode('utf-8'))


class _FakeWindow:
    def __init__(
        self,
        wid: int,
        *,
        host: str = 'local',
        session: str = '',
        ws_id: str = '',
        ws_name: str = '',
        title: str = '',
        cwd: str = '',
        fg_cmd: str = '',
        screen_text: str = 'line1\nline2\nline3\n',
        program_status: object = None,
    ) -> None:
        self.id = wid
        self.destroyed = False
        self.title = title
        self.cwd_of_child = cwd
        self.is_visible_in_layout = True
        self.program_status = program_status if program_status is not None else []
        self.user_vars: dict[str, str] = {}
        if host:
            self.user_vars['kmux_ctl_host'] = host
        if session:
            self.user_vars['kmux_session'] = session
        if ws_id:
            self.user_vars['kmux_ws_id'] = ws_id
        if ws_name:
            self.user_vars['kmux_ws_name'] = ws_name
        self.child = types.SimpleNamespace(foreground_cmdline=[fg_cmd] if fg_cmd else [])
        self._screen_text = screen_text
        self.written: list[bytes] = []
        self.as_text_calls: list[tuple[bool, bool]] = []
        self.tabref = lambda: None

    def as_text(self, *, as_ansi: bool = False, add_history: bool = True) -> str:
        self.as_text_calls.append((as_ansi, add_history))
        return self._screen_text

    def write_to_child(self, data: bytes | str) -> None:
        self.written.append(data.encode('utf-8') if isinstance(data, str) else bytes(data))


class _FakeTab:
    def __init__(self, tid: int, wins: list[_FakeWindow], *, os_window_id: int = 1, title: str = '') -> None:
        self.id = tid
        self.os_window_id = os_window_id
        self.title = title
        self.windows = list(wins)
        self.active_window = wins[0] if wins else None
        for w in self.windows:
            w.tabref = lambda _t=self: _t

    def set_active_window(self, w: _FakeWindow, for_keep_focus: object = None) -> None:
        self.active_window = w


class _FakeTabManager:
    def __init__(self, os_window_id: int, tabs: list[_FakeTab], active_idx: int = 0) -> None:
        self.os_window_id = os_window_id
        self.tabs = list(tabs)
        self._active_tab_idx = active_idx
        self.mark_dirty_calls = 0

    @property
    def active_tab(self) -> _FakeTab | None:
        return self.tabs[self._active_tab_idx] if self.tabs else None

    def set_active_tab(self, t: _FakeTab) -> bool:
        self._active_tab_idx = self.tabs.index(t)
        return True

    def mark_tab_bar_dirty(self) -> None:
        self.mark_dirty_calls += 1


class _FakeBoss:
    def __init__(self, tms: list[_FakeTabManager]) -> None:
        self.all_tab_managers = list(tms)
        self.os_window_map = {tm.os_window_id: tm for tm in tms}
        self.window_id_map: dict[int, _FakeWindow] = {}
        self.closed: list[_FakeWindow] = []
        for tm in tms:
            for t in tm.tabs:
                for w in t.windows:
                    self.window_id_map[w.id] = w

    def close_windows_no_confirm(self, wins: list[_FakeWindow]) -> None:
        for w in wins:
            w.destroyed = True
            self.closed.append(w)


class CrossHostPolicyConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.cfg_path = os.path.join(self._tmp.name, 'kitty_mux.toml')
        self._env_patch = mock.patch.dict(os.environ, {'KITTY_MUX_CONFIG': self.cfg_path})
        self._env_patch.start()
        mux_config.reload_config()

    def tearDown(self) -> None:
        self._env_patch.stop()
        mux_config.reload_config()
        self._tmp.cleanup()

    def _write_cfg(self, text: str) -> None:
        with open(self.cfg_path, 'w', encoding='utf-8') as f:
            f.write(text)
        mux_config.reload_config()

    def test_default_policy_is_safe(self) -> None:
        # Remote callers are denied cross-host by default
        ok, err = mux_config.check_ctl_cross_host_policy('devbox.example.com', 'local', 'ls')
        self.assertFalse(ok)
        self.assertIn('allow_hosts', err)
        self.assertFalse(mux_config.is_ctl_cross_host_allowed('devbox.example.com', 'buildbox', 'capture'))

        # Same host is always allowed
        self.assertTrue(mux_config.is_ctl_cross_host_allowed('devbox.example.com', 'devbox.example.com', 'send'))
        self.assertTrue(mux_config.is_ctl_cross_host_allowed('local', 'local', 'focus'))

        # Local caller may target any remote host for default pane I/O ops
        for op in ('hosts', 'ping', 'ls', 'capture', 'send', 'wait', 'screenshot'):
            self.assertTrue(mux_config.is_ctl_cross_host_allowed('local', 'devbox.example.com', op))

        # Local caller cannot invoke UI ops cross-host unless opted into allow_ops
        ok_ui, err_ui = mux_config.check_ctl_cross_host_policy('local', 'devbox.example.com', 'focus')
        self.assertFalse(ok_ui)
        self.assertIn('allow_ops', err_ui)

        # Signal is strictly local-only
        ok_sig, _ = mux_config.check_ctl_cross_host_policy('local', 'devbox.example.com', 'signal')
        self.assertFalse(ok_sig)

    def test_allow_hosts_globs_aliases_and_inline_ops(self) -> None:
        toml_text = (
            '[statusbar.host_aliases]\n'
            '"devbox.example.com" = "devbox"\n'
            '"build.example.com" = "buildbox"\n'
            '\n'
            '[ctl]\n'
            'allow_ops = ["ls", "capture", "send", "wait", "screenshot"]\n'
            '[ctl.allow_hosts]\n'
            '"*.example.com" = ["local"]\n'
            'devbox = ["local", "buildbox"]\n'
            'readonly = { targets = ["local"], ops = ["ls", "capture"] }\n'
        )
        self._write_cfg(toml_text)

        # Fallback TOML parser matches stdlib tomllib identically
        parsed_fb = mux_config._parse_toml_fallback(toml_text)
        self.assertEqual(parsed_fb['ctl']['allow_hosts']['devbox'], ['local', 'buildbox'])
        self.assertEqual(
            parsed_fb['ctl']['allow_hosts']['readonly'],
            {'targets': ['local'], 'ops': ['ls', 'capture']},
        )

        # Exact alias key `devbox` overrides `*.example.com` glob and resolves target alias `buildbox`
        self.assertTrue(mux_config.is_ctl_cross_host_allowed('devbox.example.com', 'local', 'send'))
        self.assertTrue(mux_config.is_ctl_cross_host_allowed('devbox.example.com', 'build.example.com', 'capture'))
        self.assertFalse(mux_config.is_ctl_cross_host_allowed('devbox.example.com', 'other.example.net', 'ls'))

        # Another host matching `*.example.com` can access `local` only
        self.assertTrue(mux_config.is_ctl_cross_host_allowed('build.example.com', 'local', 'send'))
        self.assertFalse(mux_config.is_ctl_cross_host_allowed('build.example.com', 'devbox.example.com', 'ls'))

        # Per-source inline table restricts ops to read-only
        self.assertTrue(mux_config.is_ctl_cross_host_allowed('readonly', 'local', 'ls'))
        self.assertTrue(mux_config.is_ctl_cross_host_allowed('readonly', 'local', 'capture'))
        self.assertFalse(mux_config.is_ctl_cross_host_allowed('readonly', 'local', 'send'))

        # Unlisted remote host remains denied
        self.assertFalse(mux_config.is_ctl_cross_host_allowed('untrusted.net', 'local', 'ls'))

    def test_wildcard_ops_and_local_override(self) -> None:
        self._write_cfg(
            '[ctl]\n'
            'allow_ops = ["*"]\n'
            '[ctl.allow_hosts]\n'
            '"*" = ["local"]\n'
        )
        # Wildcard remote rule does NOT lock out local from reaching remote hosts
        self.assertTrue(mux_config.is_ctl_cross_host_allowed('local', 'devbox.example.com', 'focus'))
        self.assertTrue(mux_config.is_ctl_cross_host_allowed('devbox.example.com', 'local', 'new-tab'))
        # Signal is NEVER allowed cross-host even under wildcard ops
        self.assertFalse(mux_config.is_ctl_cross_host_allowed('devbox.example.com', 'local', 'signal'))

        # Explicit `"local" = []` restricts local callers
        self._write_cfg('[ctl.allow_hosts]\nlocal = []\n')
        self.assertFalse(mux_config.is_ctl_cross_host_allowed('local', 'devbox.example.com', 'ls'))


class CrossHostCtlServerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.cfg_path = os.path.join(self._tmp.name, 'kitty_mux.toml')
        self._env_patch = mock.patch.dict(os.environ, {'KITTY_MUX_CONFIG': self.cfg_path})
        self._env_patch.start()
        mux_config.reload_config()
        ctl_server.reset_for_tests()
        registry.reset_for_tests()

        self.w_local_zmx = _FakeWindow(
            10,
            host='local',
            session='kmux_main_p1',
            ws_id='main',
            ws_name='main',
            title='agent',
            cwd='/Users/dev/project',
            fg_cmd='agent',
        )
        self.w_local_plain = _FakeWindow(
            11,
            host='local',
            session='',
            title='plain-shell',
            cwd='/Users/dev/tmp',
            fg_cmd='zsh',
            screen_text='alpha\nbeta\ngamma\n\n\n\x1b[0m\n',
        )
        self.w_devbox = _FakeWindow(
            20,
            host='devbox.example.com',
            session='kmux_dev_p2',
            ws_id='dev',
            ws_name='dev',
            title='remote-agent',
            cwd='/home/dev/repo',
        )
        self.w_other = _FakeWindow(
            30,
            host='other.example.net',
            session='kmux_oth_p1',
            ws_id='oth',
            ws_name='oth',
            title='secret-pane',
        )

        self.t_local = _FakeTab(1, [self.w_local_zmx, self.w_local_plain], os_window_id=1, title='local-tab')
        self.t_devbox = _FakeTab(2, [self.w_devbox], os_window_id=1, title='dev-tab')
        self.t_mixed = _FakeTab(3, [self.w_local_zmx, self.w_other], os_window_id=1, title='mixed-tab')
        self.tm = _FakeTabManager(1, [self.t_local, self.t_devbox, self.t_mixed], active_idx=0)
        self.boss = _FakeBoss([self.tm])

        registry.register_pane(10, host='local', ctl_host='local', session='kmux_main_p1', ws_id='main', ws_name='main')
        registry.register_pane(20, host='devbox.example.com', ctl_host='devbox.example.com', session='kmux_dev_p2', ws_id='dev', ws_name='dev')
        registry.register_pane(30, host='other.example.net', ctl_host='other.example.net', session='kmux_oth_p1', ws_id='oth', ws_name='oth')

        ctl_server._STORE.boss_ref[0] = self.boss
        # Run main-thread callbacks synchronously in tests
        self._mt_patch = mock.patch.object(
            ctl_server,
            '_run_on_main_thread',
            side_effect=lambda b, fn, timeout=8.0: (True, fn(b)),
        )
        self._mt_patch.start()

        self.servers: list[ctl_server._HostCtlServer] = []

    def tearDown(self) -> None:
        for s in self.servers:
            s.stop()
        self._mt_patch.stop()
        ctl_server.reset_for_tests()
        registry.reset_for_tests()
        self._env_patch.stop()
        mux_config.reload_config()
        self._tmp.cleanup()

    def _write_cfg(self, text: str) -> None:
        with open(self.cfg_path, 'w', encoding='utf-8') as f:
            f.write(text)
        mux_config.reload_config()

    def _start_srv(self, bound_host: str, name: str) -> str:
        sock_path = os.path.join(self._tmp.name, f'{name}.sock')
        srv = ctl_server._HostCtlServer(bound_host, sock_path)
        self.assertTrue(srv.start())
        self.servers.append(srv)
        with ctl_server._LOCK:
            ctl_server._STORE.servers[bound_host] = srv
        return sock_path

    def test_hosts_op_respects_policy_and_hides_unlisted_hosts(self) -> None:
        self._write_cfg(
            '[statusbar.host_aliases]\n'
            '"devbox.example.com" = "devbox"\n'
            '[ctl.allow_hosts]\n'
            '"devbox.example.com" = ["local"]\n'
        )
        sock_untrusted = self._start_srv('other.example.net', 'other')
        sock_devbox = self._start_srv('devbox.example.com', 'devbox')
        sock_local = self._start_srv('local', 'local')

        with mock.patch.object(ssh_util, 'is_host_connected', return_value=True):
            # Untrusted remote only sees itself (no info leak!)
            res_u = _send_sock_rpc(sock_untrusted, {'op': 'hosts'})
            self.assertTrue(res_u['ok'])
            self.assertEqual([h['host'] for h in res_u['hosts']], ['other.example.net'])

            # Allowlisted devbox sees itself + local
            res_d = _send_sock_rpc(sock_devbox, {'op': 'hosts'})
            self.assertTrue(res_d['ok'])
            self.assertEqual([h['host'] for h in res_d['hosts']], ['devbox.example.com', 'local'])
            local_entry = res_d['hosts'][1]
            self.assertEqual(local_entry['alias'], 'local')
            self.assertIn('send', local_entry['allowed_ops'])
            self.assertNotIn('close', local_entry['allowed_ops'])

            # Local sees local + open/configured remote hosts
            res_l = _send_sock_rpc(sock_local, {'op': 'hosts'})
            self.assertTrue(res_l['ok'])
            local_hosts = [h['host'] for h in res_l['hosts']]
            self.assertIn('local', local_hosts)
            self.assertIn('devbox.example.com', local_hosts)
            self.assertIn('other.example.net', local_hosts)

    def test_remote_to_local_ls_capture_send_wait_and_boundary_checks(self) -> None:
        self._write_cfg(
            '[ctl.allow_hosts]\n'
            '"devbox.example.com" = ["local"]\n'
        )
        sock_devbox = self._start_srv('devbox.example.com', 'devbox')
        sock_untrusted = self._start_srv('other.example.net', 'other')

        # Untrusted host denied
        denied = _send_sock_rpc(sock_untrusted, {'op': 'ls', 'target_host': 'local'})
        self.assertFalse(denied['ok'])
        self.assertIn('not allowed', str(denied['error']))

        # ls --host local merges zmx panes and non-zmx local Kitty panes
        fake_local_panes = [{
            'ws_id': 'main',
            'ws_name': 'main',
            'tab_idx': 0,
            'tab_title': 'agent',
            'pane_id': 1,
            'session': 'kmux_main_p1',
            'cwd': '/Users/dev/project',
            'shell_pid': 111,
            'fg_cmd': 'agent',
            'fg_pid': 112,
            'live': True,
            'attached': True,
            'is_current': True,
            'is_active_tab': True,
            'is_active_pane': True,
        }]
        with mock.patch.object(kmux_ctl, 'collect_local_panes', return_value=fake_local_panes):
            res_ls = _send_sock_rpc(sock_devbox, {'op': 'ls', 'target_host': 'local'})
        self.assertTrue(res_ls['ok'])
        self.assertEqual(res_ls['host'], 'local')
        targets = [p['target'] for p in res_ls['panes']]
        self.assertIn('kmux_main_p1', targets)
        self.assertIn('win:11', targets)
        # Cross-host rows never claim is_current=True
        for p in res_ls['panes']:
            self.assertFalse(p['is_current'])

        # capture --host local for zmx session calls local zmx history
        fake_hist = subprocess.CompletedProcess(['zmx'], 0, stdout='l1\nl2\nl3\n', stderr='')
        with mock.patch.object(ctl_server.zmx, 'find_local_zmx', return_value='/usr/local/bin/zmx'), \
             mock.patch.object(subprocess, 'run', return_value=fake_hist) as mock_run:
            res_cap = _send_sock_rpc(
                sock_devbox,
                {
                    'op': 'capture',
                    'target_host': 'local',
                    'target': 'kmux_main_p1',
                    'ansi': True,
                    'screen': True,
                    'scrollback': 50,
                    'lines': 2,
                },
            )
        self.assertTrue(res_cap['ok'])
        self.assertEqual(res_cap['output'], 'l2\nl3\n')
        called_argv = mock_run.call_args[0][0]
        self.assertEqual(
            called_argv,
            ['/usr/local/bin/zmx', 'history', 'kmux_main_p1', '--vt', '--screen', '--scrollback', '50'],
        )

        # capture --host local for non-zmx Kitty window reads window.as_text()
        res_plain_cap = _send_sock_rpc(
            sock_devbox,
            {'op': 'capture', 'target_host': 'local', 'target': 'win:11', 'lines': 2, 'ansi': True},
        )
        self.assertTrue(res_plain_cap['ok'])
        self.assertEqual(res_plain_cap['output'], 'beta\ngamma\n')
        self.assertEqual(self.w_local_plain.as_text_calls[-1], (True, True))

        # Cannot escape host scope by guessing a window ID belonging to another remote host!
        res_escape = _send_sock_rpc(
            sock_devbox,
            {'op': 'capture', 'target_host': 'local', 'target': 'win:30'},
        )
        self.assertFalse(res_escape['ok'])
        self.assertIn('not found on host local', str(res_escape['error']))

        # send --host local for zmx session sends exact raw bytes to zmx send stdin
        raw_payload = b'\x1b[200~hello local\x1b[201~\r'
        fake_send = subprocess.CompletedProcess(['zmx'], 0, stdout=b'', stderr=b'')
        with mock.patch.object(ctl_server.zmx, 'find_local_zmx', return_value='/usr/local/bin/zmx'), \
             mock.patch.object(subprocess, 'run', return_value=fake_send) as mock_send:
            res_send = _send_sock_rpc(
                sock_devbox,
                {
                    'op': 'send',
                    'target_host': 'local',
                    'target': 'kmux_main_p1',
                    'data_b64': base64.b64encode(raw_payload).decode('ascii'),
                },
            )
        self.assertTrue(res_send['ok'])
        self.assertEqual(res_send['bytes'], len(raw_payload))
        self.assertEqual(mock_send.call_args[0][0], ['/usr/local/bin/zmx', 'send', 'kmux_main_p1'])
        self.assertEqual(mock_send.call_args[1]['input'], raw_payload)

        # send --host local for non-zmx Kitty window writes to child PTY directly
        res_plain_send = _send_sock_rpc(
            sock_devbox,
            {
                'op': 'send',
                'target_host': 'local',
                'target': 'win:11',
                'text': 'echo hi',
            },
        )
        self.assertTrue(res_plain_send['ok'])
        self.assertEqual(self.w_local_plain.written[-1], b'echo hi\r')

        # wait --host local calls local zmx wait
        fake_wait = subprocess.CompletedProcess(['zmx'], 0, stdout='', stderr='')
        with mock.patch.object(ctl_server.zmx, 'find_local_zmx', return_value='/usr/local/bin/zmx'), \
             mock.patch.object(subprocess, 'run', return_value=fake_wait) as mock_wait:
            res_wait = _send_sock_rpc(
                sock_devbox,
                {'op': 'wait', 'target_host': 'local', 'target': 'kmux_main_p1', 'timeout': 5},
            )
        self.assertTrue(res_wait['ok'])
        self.assertEqual(mock_wait.call_args[0][0], ['/usr/local/bin/zmx', 'wait', 'kmux_main_p1'])

        # signal is ALWAYS rejected from remote sockets even with target_host='local'
        res_sig = _send_sock_rpc(
            sock_devbox,
            {'op': 'signal', 'target_host': 'local', 'window_id': 10, 'kind': 'heartbeat'},
        )
        self.assertFalse(res_sig['ok'])

        # Invalid session / host rejected cleanly before any subprocess
        res_bad_sess = _send_sock_rpc(
            sock_devbox,
            {'op': 'capture', 'target_host': 'local', 'target': 'bad;rm -rf /'},
        )
        self.assertFalse(res_bad_sess['ok'])
        res_bad_host = _send_sock_rpc(
            sock_devbox,
            {'op': 'ls', 'target_host': '-oProxyCommand=id'},
        )
        self.assertFalse(res_bad_host['ok'])

    def test_local_to_remote_alias_ls_capture_send_and_wait(self) -> None:
        self._write_cfg(
            '[statusbar.host_aliases]\n'
            '"devbox.example.com" = "devbox"\n'
        )
        sock_local = self._start_srv('local', 'local')

        # ls --host devbox resolves alias -> devbox.example.com and merges live window_id
        remote_ls_json = json.dumps({
            'ok': True,
            'panes': [{
                'ws_id': 'dev',
                'ws_name': 'dev',
                'tab_idx': 0,
                'tab_title': 'remote-agent',
                'pane_id': 2,
                'session': 'kmux_dev_p2',
                'cwd': '/home/dev/repo',
                'shell_pid': 200,
                'fg_cmd': 'agent',
                'fg_pid': 201,
                'live': True,
                'attached': True,
                'is_current': False,
                'is_active_tab': True,
                'is_active_pane': True,
            }],
        })
        with mock.patch.object(
            ssh_util,
            'run_remote_cmd',
            return_value=ssh_util.RemoteCmdResult(returncode=0, stdout=remote_ls_json, transport='mux'),
        ) as mock_rc:
            res_ls = _send_sock_rpc(sock_local, {'op': 'ls', 'target_host': 'devbox'})
        self.assertTrue(res_ls['ok'])
        self.assertEqual(res_ls['host'], 'devbox.example.com')
        self.assertEqual(res_ls['host_alias'], 'devbox')
        self.assertEqual(mock_rc.call_args[0][0], 'devbox.example.com')
        self.assertEqual(res_ls['panes'][0]['window_id'], 20)

        # ls fallback when remote host lacks `kmux` CLI (uses `__KMUX_ZMX_LIST__`)
        zmx_fallback = '__KMUX_ZMX_LIST__\nname=kmux_dev_p9 pid=999 clients=1 cwd=/home/dev/app\n'
        with mock.patch.object(
            ssh_util,
            'run_remote_cmd',
            return_value=ssh_util.RemoteCmdResult(returncode=0, stdout=zmx_fallback, transport='mux'),
        ):
            res_fb = _send_sock_rpc(sock_local, {'op': 'ls', 'target_host': 'devbox'})
        self.assertTrue(res_fb['ok'])
        sessions = [p['session'] for p in res_fb['panes']]
        self.assertIn('kmux_dev_p9', sessions)

        # capture --host devbox invokes remote zmx history cleanly
        with mock.patch.object(
            ssh_util,
            'run_remote_cmd',
            return_value=ssh_util.RemoteCmdResult(returncode=0, stdout='r1\nr2\nr3\n', transport='mux'),
        ) as mock_cap:
            res_cap = _send_sock_rpc(
                sock_local,
                {'op': 'capture', 'target_host': 'devbox', 'target': 'kmux_dev_p2', 'lines': 2},
            )
        self.assertTrue(res_cap['ok'])
        self.assertEqual(res_cap['output'], 'r2\nr3\n')
        self.assertEqual(mock_cap.call_args[0][0], 'devbox.example.com')
        self.assertIn('history kmux_dev_p2', mock_cap.call_args[0][1])

        # send --host devbox sends base64 payload over stdin (lossless binary/escape safety)
        raw_bytes = b'hello remote\x03\r'
        with mock.patch.object(
            ssh_util,
            'run_remote_cmd',
            return_value=ssh_util.RemoteCmdResult(returncode=0, stdout='', transport='mux'),
        ) as mock_send:
            res_send = _send_sock_rpc(
                sock_local,
                {
                    'op': 'send',
                    'target_host': 'devbox',
                    'target': 'kmux_dev_p2',
                    'data_b64': base64.b64encode(raw_bytes).decode('ascii'),
                },
            )
        self.assertTrue(res_send['ok'])
        self.assertEqual(mock_send.call_args[0][0], 'devbox.example.com')
        self.assertEqual(mock_send.call_args[1]['input_text'], base64.b64encode(raw_bytes).decode('ascii'))

        # wait --host devbox retries across slice timeout until remote zmx wait completes
        with mock.patch.object(
            ssh_util,
            'run_remote_cmd',
            side_effect=[
                ssh_util.RemoteCmdResult(returncode=124, stderr='rpc timeout', transport='mux', timed_out=True),
                ssh_util.RemoteCmdResult(returncode=0, stdout='', transport='mux'),
            ],
        ) as mock_wait:
            res_wait = _send_sock_rpc(
                sock_local,
                {'op': 'wait', 'target_host': 'devbox', 'target': 'kmux_dev_p2', 'timeout': 10},
            )
        self.assertTrue(res_wait['ok'])
        self.assertEqual(mock_wait.call_count, 2)

    def test_cross_host_ui_ops_require_allow_ops_and_explicit_target_for_close_set_var(self) -> None:
        self._write_cfg(
            '[ctl]\n'
            'allow_ops = ["*"]\n'
            '[ctl.allow_hosts]\n'
            '"devbox.example.com" = ["local"]\n'
        )
        sock_devbox = self._start_srv('devbox.example.com', 'devbox')

        # Cross-host close without explicit target is refused
        res_close_empty = _send_sock_rpc(
            sock_devbox,
            {'op': 'close', 'target_host': 'local', 'caller_session': 'kmux_dev_p2'},
        )
        self.assertFalse(res_close_empty['ok'])
        self.assertIn('explicit target', str(res_close_empty['error']))

        # Cross-host set_var without explicit target is refused
        res_var_empty = _send_sock_rpc(
            sock_devbox,
            {'op': 'set_var', 'target_host': 'local', 'key': 'tab_badge', 'value': '1', 'caller_session': 'kmux_dev_p2'},
        )
        self.assertFalse(res_var_empty['ok'])
        self.assertIn('explicit target', str(res_var_empty['error']))

        # Cross-host set_var with explicit target succeeds
        res_var_ok = _send_sock_rpc(
            sock_devbox,
            {'op': 'set_var', 'target_host': 'local', 'target': 'kmux_main_p1', 'key': 'tab_badge', 'value': '7'},
        )
        self.assertTrue(res_var_ok['ok'])
        self.assertEqual(self.w_local_zmx.user_vars.get('tab_badge'), '7')

        # Cross-host close with explicit non-zmx target closes only that window
        res_close_ok = _send_sock_rpc(
            sock_devbox,
            {'op': 'close', 'target_host': 'local', 'target': 'win:11'},
        )
        self.assertTrue(res_close_ok['ok'])
        self.assertTrue(self.w_local_plain.destroyed)

    def test_cross_host_screenshot_blocks_unauthorized_mixed_tab(self) -> None:
        self._write_cfg(
            '[ctl.allow_hosts]\n'
            '"devbox.example.com" = ["local"]\n'
        )
        sock_devbox = self._start_srv('devbox.example.com', 'devbox')

        def _fake_thumb(os_wid: int, cb: object, **kwargs: object) -> None:
            # 2x2 RGBA pixels
            cb(os_wid, int(kwargs.get('window_id') or 0), b'\xff\x00\x00\xff' * 4, 2, 2)  # type: ignore[operator]

        self.boss.request_thumbnail = _fake_thumb

        # Pure local tab screenshot from devbox succeeds
        res_ok = _send_sock_rpc(
            sock_devbox,
            {'op': 'screenshot', 'target_host': 'local', 'target': 'win:11', 'scope': 'tab'},
        )
        self.assertTrue(res_ok['ok'])
        self.assertEqual(res_ok['mime'], 'image/png')

        # Mixed tab containing unauthorized `other.example.net` pane is rejected for `--tab`
        # Put an unauthorized local window only in t_mixed to target t_mixed specifically
        w_local_mixed = _FakeWindow(12, host='local', session='kmux_main_p2')
        registry.register_pane(12, host='local', ctl_host='local', session='kmux_main_p2')
        self.t_mixed.windows.append(w_local_mixed)
        w_local_mixed.tabref = lambda: self.t_mixed
        self.boss.window_id_map[12] = w_local_mixed

        res_mixed = _send_sock_rpc(
            sock_devbox,
            {'op': 'screenshot', 'target_host': 'local', 'target': 'kmux_main_p2', 'scope': 'tab'},
        )
        self.assertFalse(res_mixed['ok'])
        self.assertIn('mixed-host', str(res_mixed['error']))

        # Pane-scoped screenshot of the allowed local pane inside the mixed tab still succeeds
        res_pane = _send_sock_rpc(
            sock_devbox,
            {'op': 'screenshot', 'target_host': 'local', 'target': 'kmux_main_p2', 'scope': 'pane'},
        )
        self.assertTrue(res_pane['ok'])

    def test_ls_exposes_program_status_and_windows_only_fast_path(self) -> None:
        self._write_cfg(
            '[statusbar.host_aliases]\n'
            '"devbox.example.com" = "devbox"\n'
            '[ctl.allow_hosts]\n'
            '"devbox.example.com" = ["local"]\n'
        )
        sock_devbox = self._start_srv('devbox.example.com', 'devbox')
        sock_local = self._start_srv('local', 'local')

        # Simulate Kitty's ProgramStatus object with most_urgent() + app_for() inheritance
        class _FakeEnum:
            def __init__(self, value: str) -> None:
                self.value = value

        class _FakeProgramStatus:
            def most_urgent(self) -> object:
                return types.SimpleNamespace(
                    id='sub',
                    state=_FakeEnum('blocked'),
                    kind=_FakeEnum('permission'),
                    progress=50,
                    app='',
                    title='Review patch',
                    msg='Approve command?',
                )

            def app_for(self, _rec: object) -> str:
                return 'agent'

        self.w_local_zmx.program_status = _FakeProgramStatus()
        self.w_local_plain.program_status = [
            {'state': 'idle', 'app': 'agent', 'title': 'Existing chat', 'msg': ''},
        ]
        self.w_devbox.program_status = [
            {'state': 'idle', 'app': 'agent', 'title': 'Old title'},
            {'state': 'working', 'app': 'agent', 'title': 'Active task', 'msg': 'Running tests'},
        ]
        self.w_other.program_status = [
            {'state': 'error', 'app': 'agent', 'title': 'Secret error'},
        ]

        # 1) Cross-host bridge `ls` includes program_status on both managed and ad-hoc panes,
        #    and omits it on panes without an active OSC 7501 record.
        fake_local_panes = [
            {
                'ws_id': 'main',
                'ws_name': 'main',
                'tab_idx': 0,
                'tab_title': 'agent',
                'pane_id': 1,
                'session': 'kmux_main_p1',
                'cwd': '/Users/dev/project',
                'shell_pid': 111,
                'fg_cmd': 'agent',
                'fg_pid': 112,
                'live': True,
                'attached': True,
                'is_current': True,
                'is_active_tab': True,
                'is_active_pane': True,
            },
            {
                'ws_id': 'main',
                'ws_name': 'main',
                'tab_idx': 1,
                'tab_title': 'shell',
                'pane_id': 2,
                'session': 'kmux_main_p2',
                'cwd': '/Users/dev/project',
                'shell_pid': 222,
                'fg_cmd': 'zsh',
                'fg_pid': 222,
                'live': True,
                'attached': False,
                'is_current': False,
                'is_active_tab': False,
                'is_active_pane': False,
            },
        ]
        with mock.patch.object(kmux_ctl, 'collect_local_panes', return_value=fake_local_panes):
            res_ls = _send_sock_rpc(sock_devbox, {'op': 'ls', 'target_host': 'local'})
        self.assertTrue(res_ls['ok'])
        by_target = {p['target']: p for p in res_ls['panes']}
        self.assertEqual(
            by_target['kmux_main_p1']['program_status'],
            {
                'id': 'sub',
                'state': 'blocked',
                'kind': 'permission',
                'progress': 50,
                'app': 'agent',
                'title': 'Review patch',
                'msg': 'Approve command?',
            },
        )
        self.assertNotIn('program_status', by_target['kmux_main_p2'])
        self.assertEqual(
            by_target['win:11']['program_status'],
            {
                'id': '',
                'state': 'idle',
                'kind': '',
                'progress': None,
                'app': 'agent',
                'title': 'Existing chat',
                'msg': '',
            },
        )

        # Unset program_status on ad-hoc window omits the key cleanly
        self.w_local_plain.program_status = []
        with mock.patch.object(kmux_ctl, 'collect_local_panes', return_value=fake_local_panes):
            res_ls2 = _send_sock_rpc(sock_devbox, {'op': 'ls', 'target_host': 'local'})
        by_target2 = {p['target']: p for p in res_ls2['panes']}
        self.assertNotIn('program_status', by_target2['win:11'])

        # 2) `windows_only: True` skips remote SSH and local zmx scans and enforces host isolation
        with mock.patch.object(ctl_server, '_collect_remote_host_panes') as mock_remote, \
             mock.patch.object(kmux_ctl, 'collect_local_panes') as mock_local:
            res_win_remote = _send_sock_rpc(sock_devbox, {'op': 'ls', 'windows_only': True})
            res_win_local = _send_sock_rpc(sock_local, {'op': 'ls', 'windows_only': True})
        mock_remote.assert_not_called()
        mock_local.assert_not_called()

        self.assertTrue(res_win_remote['ok'])
        self.assertEqual(res_win_remote['host'], 'devbox.example.com')
        self.assertEqual(res_win_remote['host_alias'], 'devbox')
        rem_wins = res_win_remote['windows']
        self.assertEqual([w['session'] for w in rem_wins], ['kmux_dev_p2'])
        self.assertEqual(
            rem_wins[0]['program_status'],
            {
                'id': '',
                'state': 'working',
                'kind': '',
                'progress': None,
                'app': 'agent',
                'title': 'Active task',
                'msg': 'Running tests',
            },
        )

        self.assertTrue(res_win_local['ok'])
        local_wids = [w['window_id'] for w in res_win_local['windows']]
        self.assertIn(10, local_wids)
        self.assertNotIn(20, local_wids)
        self.assertNotIn(30, local_wids)

        # 3) End-to-end local `kmux ls --all --json --with-status` over live ctl socket
        fake_dev_panes = [
            {
                'ws_id': 'dev',
                'ws_name': 'dev',
                'tab_idx': 0,
                'tab_title': 'agent',
                'pane_id': 2,
                'session': 'kmux_dev_p2',
                'cwd': '/home/dev/repo',
                'shell_pid': 100,
                'fg_cmd': 'agent',
                'fg_pid': 101,
                'live': True,
                'attached': True,
                'is_current': False,
                'is_active_tab': True,
                'is_active_pane': True,
            },
            {
                'ws_id': 'dev',
                'ws_name': 'dev',
                'tab_idx': 1,
                'tab_title': 'shell',
                'pane_id': 3,
                'session': 'kmux_dev_p3',
                'cwd': '/home/dev/repo',
                'shell_pid': 102,
                'fg_cmd': 'zsh',
                'fg_pid': 102,
                'live': True,
                'attached': True,
                'is_current': False,
                'is_active_tab': False,
                'is_active_pane': False,
            },
        ]
        buf = io.StringIO()
        with mock.patch.dict(os.environ, {'KMUX_CTL_SOCK': sock_devbox}, clear=False), \
             mock.patch.object(kmux_ctl, 'collect_local_panes', return_value=fake_dev_panes), \
             mock.patch.object(ctl_server, '_collect_remote_host_panes') as mock_remote2, \
             mock.patch.object(sys, 'stdout', buf):
            rc = kmux_ctl.main(['ls', '--all', '--json', '--with-status'])
        self.assertEqual(rc, 0)
        mock_remote2.assert_not_called()
        out_json = json.loads(buf.getvalue())
        self.assertTrue(out_json['ok'])
        by_sess = {p['session']: p for p in out_json['panes']}
        self.assertEqual(by_sess['kmux_dev_p2']['program_status']['state'], 'working')
        self.assertEqual(by_sess['kmux_dev_p2']['program_status']['title'], 'Active task')
        self.assertEqual(by_sess['kmux_dev_p2']['program_status']['app'], 'agent')
        self.assertNotIn('program_status', by_sess['kmux_dev_p3'])


class CrossHostKmuxCliTests(unittest.TestCase):
    def test_cli_flag_positions_and_rpc_payloads(self) -> None:
        captured_reqs: list[dict[str, object]] = []

        def _fake_rpc(req: dict[str, object], timeout: float = 18.0, **kwargs: object) -> dict[str, object]:
            captured_reqs.append(dict(req))
            op = req.get('op')
            if op == 'hosts':
                return {
                    'ok': True,
                    'caller_host': 'devbox.example.com',
                    'hosts': [
                        {'host': 'local', 'alias': 'local', 'is_current': False, 'windows': 2, 'connected': True, 'allowed_ops': ['capture', 'ls', 'send']},
                    ],
                }
            if op == 'ls':
                return {'ok': True, 'host': 'local', 'panes': [{'ws_name': 'main', 'tab_idx': 0, 'target': 'kmux_main_p1', 'fg_cmd': 'agent', 'attached': True, 'live': True, 'cwd': '/tmp'}]}
            if op == 'capture':
                return {'ok': True, 'output': 'hello from local\n'}
            if op == 'send':
                return {'ok': True, 'bytes': 5}
            if op == 'wait':
                return {'ok': True, 'exit_code': 0}
            return {'ok': True, 'host': 'local', 'kitty_pid': 123, 'windows': 2}

        with mock.patch.object(kmux_ctl, '_rpc_call', side_effect=_fake_rpc):
            # kmux hosts
            buf = io.StringIO()
            with mock.patch.object(sys, 'stdout', buf):
                rc = kmux_ctl.main(['hosts'])
            self.assertEqual(rc, 0)
            self.assertIn('local', buf.getvalue())

            # Global --host before subcommand: kmux --host local ls
            buf = io.StringIO()
            with mock.patch.object(sys, 'stdout', buf):
                rc = kmux_ctl.main(['--host', 'local', 'ls'])
            self.assertEqual(rc, 0)
            self.assertEqual(captured_reqs[-1]['op'], 'ls')
            self.assertEqual(captured_reqs[-1]['target_host'], 'local')
            self.assertIn('kmux_main_p1', buf.getvalue())

            # Subcommand -H after subcommand: kmux capture -H local kmux_main_p1 --lines 20
            buf = io.StringIO()
            with mock.patch.object(sys, 'stdout', buf):
                rc = kmux_ctl.main(['capture', '-H', 'local', 'kmux_main_p1', '--lines', '20'])
            self.assertEqual(rc, 0)
            self.assertEqual(buf.getvalue(), 'hello from local\n')
            self.assertEqual(captured_reqs[-1]['target_host'], 'local')
            self.assertEqual(captured_reqs[-1]['lines'], 20)

            # kmux send --host local kmux_main_p1 --no-enter hello world
            rc = kmux_ctl.main(['send', '--host', 'local', 'kmux_main_p1', '--no-enter', 'hello', 'world'])
            self.assertEqual(rc, 0)
            self.assertEqual(captured_reqs[-1]['op'], 'send')
            self.assertEqual(captured_reqs[-1]['target_host'], 'local')
            self.assertEqual(base64.b64decode(str(captured_reqs[-1]['data_b64'])), b'hello world')

            # kmux send <session> --host local --no-enter hello world (flags between session and text)
            rc = kmux_ctl.main(['send', 'kmux_main_p1', '--host', 'local', '--no-enter', 'hello', 'world'])
            self.assertEqual(rc, 0)
            self.assertEqual(captured_reqs[-1]['target_host'], 'local')
            self.assertEqual(captured_reqs[-1]['target'], 'kmux_main_p1')
            self.assertEqual(base64.b64decode(str(captured_reqs[-1]['data_b64'])), b'hello world')

            # kmux send <session> --host local "pytest -q" (appends \r)
            rc = kmux_ctl.main(['send', 'kmux_main_p1', '--host', 'local', 'pytest -q'])
            self.assertEqual(rc, 0)
            self.assertEqual(captured_reqs[-1]['target_host'], 'local')
            self.assertEqual(base64.b64decode(str(captured_reqs[-1]['data_b64'])), b'pytest -q\r')

            # kmux send honors -- end-of-options so literal flags become text
            rc = kmux_ctl.main(['send', '--host', 'local', 'kmux_main_p1', '--', '--no-enter', 'hello'])
            self.assertEqual(rc, 0)
            self.assertEqual(captured_reqs[-1]['target_host'], 'local')
            self.assertEqual(base64.b64decode(str(captured_reqs[-1]['data_b64'])), b'--no-enter hello\r')

            rc = kmux_ctl.main(['send', '--host', 'local', 'kmux_main_p1', '--no-enter', '--', '-H', 'literal'])
            self.assertEqual(rc, 0)
            self.assertEqual(captured_reqs[-1]['target_host'], 'local')
            self.assertEqual(base64.b64decode(str(captured_reqs[-1]['data_b64'])), b'-H literal')

            # kmux wait --host local kmux_main_p1 --timeout 42
            rc = kmux_ctl.main(['wait', '--host', 'local', 'kmux_main_p1', '--timeout', '42'])
            self.assertEqual(rc, 0)
            self.assertEqual(captured_reqs[-1]['op'], 'wait')
            self.assertEqual(captured_reqs[-1]['timeout'], 42.0)

            # kmux new-tab --host local omits caller's cwd when --cwd not given
            rc = kmux_ctl.main(['new-tab', '--host', 'local', '--title', 'hi'])
            self.assertEqual(rc, 0)
            self.assertEqual(captured_reqs[-1]['cwd'], '')
            self.assertEqual(captured_reqs[-1]['target_host'], 'local')

            # kmux set-var --host local does NOT write to caller's local pane-vars dir
            with mock.patch.object(kmux_ctl, '_persist_pane_var') as mock_persist:
                rc = kmux_ctl.main(['set-var', '--host', 'local', 'tab_badge', '3', '--target', 'kmux_main_p1'])
            self.assertEqual(rc, 0)
            mock_persist.assert_not_called()

    def test_local_ls_zero_rtt_default_and_with_status_graceful_degrade(self) -> None:
        fake_panes = [
            {
                'ws_id': 'w1',
                'ws_name': 'work',
                'tab_idx': 0,
                'tab_title': 'agent',
                'pane_id': 1,
                'session': 'kmux_w1_p1',
                'cwd': '/tmp/repo',
                'shell_pid': 10,
                'fg_cmd': 'agent',
                'fg_pid': 11,
                'live': True,
                'attached': True,
                'is_current': True,
                'is_active_tab': True,
                'is_active_pane': True,
            },
            {
                'ws_id': 'w1',
                'ws_name': 'work',
                'tab_idx': 1,
                'tab_title': 'stopped',
                'pane_id': 2,
                'session': 'kmux_w1_p2',
                'cwd': '/tmp/repo',
                'shell_pid': 0,
                'fg_cmd': '',
                'fg_pid': 0,
                'live': False,
                'attached': False,
                'is_current': False,
                'is_active_tab': False,
                'is_active_pane': False,
            },
        ]

        # 1) Plain `kmux ls --all --json` stays strictly 0-RTT local (never calls _rpc_call)
        buf = io.StringIO()
        with mock.patch.object(kmux_ctl, 'collect_local_panes', side_effect=lambda **kw: [dict(p) for p in fake_panes]), \
             mock.patch.object(kmux_ctl, '_rpc_call', side_effect=AssertionError('must not call RPC')), \
             mock.patch.object(sys, 'stdout', buf):
            rc = kmux_ctl.main(['ls', '--all', '--json'])
        self.assertEqual(rc, 0)
        parsed = json.loads(buf.getvalue())
        self.assertTrue(parsed['ok'])
        self.assertEqual(len(parsed['panes']), 2)
        self.assertNotIn('program_status', parsed['panes'][0])

        # 2) `--with-status` merges live program_status for live panes and skips stopped panes
        rpc_calls: list[dict[str, object]] = []

        def _fake_status_rpc(req: dict[str, object], timeout: float = 18.0, **kwargs: object) -> dict[str, object]:
            rpc_calls.append(dict(req))
            return {
                'ok': True,
                'windows': [
                    {
                        'session': 'kmux_w1_p1',
                        'program_status': {
                            'id': '',
                            'state': 'blocked',
                            'kind': 'question',
                            'progress': None,
                            'app': 'agent',
                            'title': 'Clarify design',
                            'msg': 'Pick option A or B',
                        },
                    },
                    {
                        'session': 'kmux_w1_p2',
                        'program_status': {
                            'id': '',
                            'state': 'idle',
                            'kind': '',
                            'progress': None,
                            'app': 'agent',
                            'title': 'Stale',
                            'msg': '',
                        },
                    },
                ],
            }

        buf_json = io.StringIO()
        with mock.patch.object(kmux_ctl, 'collect_local_panes', side_effect=lambda **kw: [dict(p) for p in fake_panes]), \
             mock.patch.object(kmux_ctl, '_rpc_call', side_effect=_fake_status_rpc), \
             mock.patch.object(sys, 'stdout', buf_json):
            rc = kmux_ctl.main(['ls', '--all', '--json', '--with-status'])
        self.assertEqual(rc, 0)
        self.assertEqual(rpc_calls, [{'op': 'ls', 'windows_only': True}])
        out = json.loads(buf_json.getvalue())
        self.assertEqual(out['panes'][0]['program_status']['state'], 'blocked')
        self.assertEqual(out['panes'][0]['program_status']['kind'], 'question')
        self.assertEqual(out['panes'][0]['program_status']['title'], 'Clarify design')
        self.assertNotIn('program_status', out['panes'][1])

        # Human-readable output includes compact status suffix
        buf_txt = io.StringIO()
        with mock.patch.object(kmux_ctl, 'collect_local_panes', side_effect=lambda **kw: [dict(p) for p in fake_panes]), \
             mock.patch.object(kmux_ctl, '_rpc_call', side_effect=_fake_status_rpc), \
             mock.patch.object(sys, 'stdout', buf_txt):
            rc = kmux_ctl.main(['ls', '--all', '--with-status'])
        self.assertEqual(rc, 0)
        self.assertIn('[blocked:question: Clarify design]', buf_txt.getvalue())

        # 3) Detached / RPC failure gracefully omits program_status with exit 0 and empty stderr
        for bad_rpc in (
            lambda req, **kw: {'ok': False, 'error': 'kmux-ctl socket not found'},
            lambda req, **kw: (_ for _ in ()).throw(OSError('broken pipe')),
        ):
            buf_det = io.StringIO()
            err_det = io.StringIO()
            with mock.patch.object(kmux_ctl, 'collect_local_panes', side_effect=lambda **kw: [dict(p) for p in fake_panes]), \
                 mock.patch.object(kmux_ctl, '_rpc_call', side_effect=bad_rpc), \
                 mock.patch.object(sys, 'stdout', buf_det), \
                 mock.patch.object(sys, 'stderr', err_det):
                rc = kmux_ctl.main(['ls', '--all', '--json', '--with-status'])
            self.assertEqual(rc, 0)
            self.assertEqual(err_det.getvalue(), '')
            det_out = json.loads(buf_det.getvalue())
            self.assertTrue(det_out['ok'])
            self.assertEqual(len(det_out['panes']), 2)
            self.assertNotIn('program_status', det_out['panes'][0])


if __name__ == '__main__':
    unittest.main()
