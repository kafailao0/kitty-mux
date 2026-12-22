"""Tests for ssh_util host validation, ssh_argv construction, config ssh_bin, and CM reset (P0-2c, P0-10, B1-4)."""

from __future__ import annotations

import os
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

_TESTS_DIR = os.path.dirname(os.path.realpath(__file__))
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)
import _bootstrap  # noqa: E402,F401

from kitty_mux import config as mux_config
from kitty_mux import ssh as mux_ssh
from kitty_mux import ssh_util

_PY_BIN = (
    '/usr/bin/python3'
    if (sys.platform == 'darwin' and os.path.exists('/usr/bin/python3'))
    else (shutil.which('python3') or sys.executable)
)


class TestSshUtil(unittest.TestCase):
    def setUp(self) -> None:
        ssh_util.clear_ssh_bin_cache()

    def tearDown(self) -> None:
        ssh_util.clear_ssh_bin_cache()

    def test_validate_host_accepts_valid_hosts(self) -> None:
        for h in ('devbox', 'dev.example.com', 'user@dev-1.example.com', '10.0.0.5', 'fe80::1%eth0', 'local'):
            self.assertEqual(ssh_util.validate_host(h), h)
            self.assertTrue(ssh_util.is_valid_host(h))

    def test_validate_host_rejects_option_injection_newlines_and_traversal(self) -> None:
        bad_hosts = [
            '',
            '   ',
            '-oProxyCommand=evil',
            '--help',
            'host with space',
            'host\n',
            'host\nnewline',
            'host\u2028sep',
            'host;rm -rf /',
            '../etc/passwd',
            'foo/bar',
        ]
        for bad in bad_hosts:
            self.assertFalse(ssh_util.is_valid_host(bad), msg=repr(bad))
            with self.assertRaises(ValueError, msg=repr(bad)):
                ssh_util.validate_host(bad)

    def test_ssh_argv_always_emits_double_dash_before_host(self) -> None:
        argv = ssh_util.ssh_argv(
            'devbox',
            'echo hi',
            ssh_bin='/usr/bin/ssh',
            stdin_null=True,
            disable_tty=True,
            batch_mode=True,
            connect_timeout=3,
            control_master_no=True,
        )
        dd_idx = argv.index('--')
        self.assertEqual(argv[dd_idx + 1], 'devbox')
        self.assertEqual(argv[dd_idx + 2], 'echo hi')
        self.assertEqual(argv[0], '/usr/bin/ssh')

    def test_ssh_argv_rejects_local_and_leading_dash(self) -> None:
        with self.assertRaises(ValueError):
            ssh_util.ssh_argv('local', 'echo hi')
        with self.assertRaises(ValueError):
            ssh_util.ssh_argv('-oProxyCommand=touch /tmp/x', 'echo hi')

    def test_get_ssh_bin_honors_env_and_toml_config_override(self) -> None:
        with mock.patch.dict(os.environ, {'KITTY_MUX_SSH_BIN': '/custom/env/ssh'}):
            ssh_util.clear_ssh_bin_cache()
            self.assertEqual(ssh_util.get_ssh_bin(), '/custom/env/ssh')

        with tempfile.TemporaryDirectory() as td:
            toml_path = os.path.join(td, 'kitty_mux.toml')
            with open(toml_path, 'w', encoding='utf-8') as f:
                f.write('[ssh]\nssh_bin = "/opt/custom/ssh"\n')
            with mock.patch.dict(os.environ, {'KITTY_MUX_SSH_BIN': '', 'KITTY_MUX_CONFIG': toml_path}):
                mux_config.reload_config()
                ssh_util.clear_ssh_bin_cache()
                self.assertEqual(ssh_util.get_ssh_bin(), '/opt/custom/ssh')
        mux_config.reload_config()

    def test_reset_control_masters_scoped_to_requested_hosts_only(self) -> None:
        calls: list[list[str]] = []

        def fake_run(argv, **kwargs):
            calls.append(list(argv))
            res = mock.Mock()
            res.returncode = 0
            return res

        with mock.patch.object(ssh_util, 'parse_ssh_config_hosts', return_value={'hostA', 'hostB', 'hostC'}):
            with mock.patch.object(ssh_util.subprocess, 'run', side_effect=fake_run):
                with mock.patch.object(ssh_util, 'unlink_dead_cm_sockets', return_value=[]) as unlink_mock:
                    closed = ssh_util.reset_ssh_control_masters({'hostA'})
                    self.assertEqual(closed, ['hostA'])
                    self.assertEqual(len(calls), 1)
                    self.assertIn('--', calls[0])
                    self.assertEqual(calls[0][-1], 'hostA')
                    unlink_mock.assert_not_called()

    def test_unlink_dead_cm_sockets_ignores_regular_files_and_live_sockets(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            reg_file = os.path.join(td, 'cm-not-a-socket')
            with open(reg_file, 'w', encoding='utf-8') as f:
                f.write('important')

            dead_sock = os.path.join(td, 'cm-dead')
            s1 = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s1.bind(dead_sock)
            s1.close()

            live_sock = os.path.join(td, 'cm-live')
            s2 = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s2.bind(live_sock)
            s2.listen(1)
            try:
                removed = ssh_util.unlink_dead_cm_sockets(ssh_dir=td)
            finally:
                s2.close()

            self.assertEqual(removed, ['cm-dead'])
            self.assertTrue(os.path.exists(reg_file))
            self.assertTrue(os.path.exists(live_sock))
            self.assertFalse(os.path.exists(dead_sock))

    def test_get_control_master_config_parses_enabled_and_disabled(self) -> None:
        enabled_out = (
            'controlmaster auto\n'
            'controlpath /tmp/cm-test-1\n'
            'controlpersist 600\n'
        )
        with mock.patch.object(ssh_util.subprocess, 'run', return_value=mock.Mock(returncode=0, stdout=enabled_out)):
            cfg = ssh_util.get_control_master_config('devbox', ssh_bin='/usr/bin/ssh')
        self.assertTrue(cfg['enabled'])
        self.assertTrue(cfg['has_persist'])
        self.assertEqual(cfg['control_path'], '/tmp/cm-test-1')

        no_persist_out = 'controlmaster auto\ncontrolpath /tmp/cm-test-2\ncontrolpersist no\n'
        with mock.patch.object(ssh_util.subprocess, 'run', return_value=mock.Mock(returncode=0, stdout=no_persist_out)):
            cfg2 = ssh_util.get_control_master_config('devbox', ssh_bin='/usr/bin/ssh')
        self.assertTrue(cfg2['enabled'])
        self.assertFalse(cfg2['has_persist'])

        disabled_out = 'controlmaster false\ncontrolpath none\ncontrolpersist no\n'
        with mock.patch.object(ssh_util.subprocess, 'run', return_value=mock.Mock(returncode=0, stdout=disabled_out)):
            cfg3 = ssh_util.get_control_master_config('devbox', ssh_bin='/usr/bin/ssh')
        self.assertFalse(cfg3['enabled'])

    def test_ensure_control_master_fast_path_non_mux_and_default_persist(self) -> None:
        mux_ssh._CM_CFG_CACHE.clear()
        with tempfile.TemporaryDirectory() as td, \
             mock.patch.dict(os.environ, {'KITTY_MUX_STATE_DIR': td}):
            # Disabled ControlMaster skips check & bootstrap
            with mock.patch.object(
                ssh_util, 'get_control_master_config',
                return_value={'enabled': False, 'control_master': 'no', 'control_path': '', 'control_persist': 'no', 'has_persist': False},
            ), mock.patch.object(ssh_util, 'is_control_master_alive') as m_alive:
                ok, rc = mux_ssh._ensure_control_master('/usr/bin/ssh', 'nomux', 'p1', 5, [None], [False], [False])
            self.assertEqual((ok, rc), (True, 0))
            m_alive.assert_not_called()

            # Already-alive ControlMaster takes zero-lock fast path
            mux_ssh._CM_CFG_CACHE.clear()
            with mock.patch.object(
                ssh_util, 'get_control_master_config',
                return_value={'enabled': True, 'control_master': 'auto', 'control_path': '/tmp/cm-fast', 'control_persist': '600', 'has_persist': True},
            ), mock.patch.object(ssh_util, 'is_control_master_alive', return_value=True), \
               mock.patch.object(mux_ssh, '_run_child_wait') as m_wait:
                ok, rc = mux_ssh._ensure_control_master('/usr/bin/ssh', 'fastbox', 'p1', 5, [None], [False], [False])
            self.assertEqual((ok, rc), (True, 0))
            m_wait.assert_not_called()

            # When ControlPersist is not set in ssh_config, bootstrap adds ControlPersist=10m
            mux_ssh._CM_CFG_CACHE.clear()
            seen_cmds: list[list[str]] = []
            alive_state = [False]

            def _fake_child_wait(cmd, _ap):
                seen_cmds.append(list(cmd))
                alive_state[0] = True
                return 0

            with mock.patch.object(
                ssh_util, 'get_control_master_config',
                return_value={'enabled': True, 'control_master': 'auto', 'control_path': '/tmp/cm-np', 'control_persist': 'no', 'has_persist': False},
            ), mock.patch.object(ssh_util, 'is_control_master_alive', side_effect=lambda *_a, **_kw: alive_state[0]), \
               mock.patch.object(mux_ssh, '_run_child_wait', side_effect=_fake_child_wait):
                ok, rc = mux_ssh._ensure_control_master('/usr/bin/ssh', 'nopersist', 'p1', 5, [None], [False], [False])
            self.assertEqual((ok, rc), (True, 0))
            self.assertEqual(len(seen_cmds), 1)
            self.assertIn('ControlPersist=10m', seen_cmds[0])
            self.assertEqual(seen_cmds[0][-2:], ['nopersist', 'true'])

    def _write_fake_ssh(self, td: str, *, succeed: bool) -> tuple[str, str, str]:
        fake_ssh = os.path.join(td, 'fake-ssh')
        alive_flag = os.path.join(td, 'cm.alive')
        log_file = os.path.join(td, 'handshakes.log')
        script = f"""#!{_PY_BIN}
import os, sys, time
args = sys.argv[1:]
if '-G' in args:
    print('controlmaster auto')
    print('controlpath {os.path.join(td, "cm-sock")}')
    print('controlpersist 600')
    sys.exit(0)
if '-O' in args and 'check' in args:
    sys.exit(0 if os.path.exists({alive_flag!r}) else 255)
if args and args[-1] == 'true':
    with open({log_file!r}, 'a', encoding='utf-8') as f:
        f.write(f'{{os.getpid()}}\\n')
    time.sleep(0.30)
    if {succeed!r}:
        with open({alive_flag!r}, 'w', encoding='utf-8') as f:
            f.write('1\\n')
        sys.exit(0)
    sys.exit(255)
sys.exit(0)
"""
        with open(fake_ssh, 'w', encoding='utf-8') as f:
            f.write(script)
        os.chmod(fake_ssh, stat.S_IRWXU)
        return (fake_ssh, alive_flag, log_file)

    def test_ensure_control_master_serializes_concurrent_processes_single_handshake(self) -> None:
        pkg_parent = os.path.dirname(os.path.dirname(_TESTS_DIR))
        with tempfile.TemporaryDirectory() as td:
            fake_ssh, _alive, log_file = self._write_fake_ssh(td, succeed=True)
            env = dict(os.environ)
            env['KITTY_MUX_STATE_DIR'] = td
            env['PYTHONPATH'] = pkg_parent
            worker_code = (
                'import sys; '
                f'sys.path.insert(0, {pkg_parent!r}); '
                'from kitty_mux import ssh; '
                f'ok, rc = ssh._ensure_control_master({fake_ssh!r}, "herdhost", sys.argv[1], 5, [None], [False], [False]); '
                'print(f"{ok}:{rc}")'
            )
            procs = [
                subprocess.Popen(
                    [_PY_BIN, '-c', worker_code, f'pane_{i}'],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    env=env,
                )
                for i in range(6)
            ]
            outs = [p.communicate(timeout=10.0) for p in procs]
            for (stdout, stderr), p in zip(outs, procs):
                self.assertEqual(p.returncode, 0, stderr)
                self.assertEqual(stdout.strip(), 'True:0', stderr)
            with open(log_file, encoding='utf-8') as f:
                handshakes = [ln.strip() for ln in f if ln.strip()]
            self.assertEqual(len(handshakes), 1, f'expected exactly 1 handshake, got {handshakes}')

    def test_ensure_control_master_failure_cooldown_blocks_cascading_prompts(self) -> None:
        pkg_parent = os.path.dirname(os.path.dirname(_TESTS_DIR))
        with tempfile.TemporaryDirectory() as td:
            fake_ssh, _alive, log_file = self._write_fake_ssh(td, succeed=False)
            env = dict(os.environ)
            env['KITTY_MUX_STATE_DIR'] = td
            env['PYTHONPATH'] = pkg_parent
            worker_code = (
                'import sys; '
                f'sys.path.insert(0, {pkg_parent!r}); '
                'from kitty_mux import ssh; '
                'ignore = (sys.argv[2] == "1"); '
                f'ok, rc = ssh._ensure_control_master({fake_ssh!r}, "failhost", sys.argv[1], 5, [None], [False], [False], ignore_fail_cooldown=ignore); '
                'print(f"{ok}:{rc}")'
            )
            procs = [
                subprocess.Popen(
                    [_PY_BIN, '-c', worker_code, f'pane_{i}', '0'],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    env=env,
                )
                for i in range(5)
            ]
            outs = [p.communicate(timeout=10.0) for p in procs]
            for (stdout, stderr), p in zip(outs, procs):
                self.assertEqual(p.returncode, 0, stderr)
                self.assertEqual(stdout.strip(), 'False:255', stderr)
            with open(log_file, encoding='utf-8') as f:
                handshakes = [ln.strip() for ln in f if ln.strip()]
            self.assertEqual(len(handshakes), 1, f'expected 1 failed attempt, got {handshakes}')

            # Explicit retry (ignore_fail_cooldown=True) still retries immediately
            r = subprocess.run(
                [_PY_BIN, '-c', worker_code, 'pane_explicit', '1'],
                capture_output=True, text=True, timeout=10.0, env=env, check=False,
            )
            self.assertEqual(r.stdout.strip(), 'False:255', r.stderr)
            with open(log_file, encoding='utf-8') as f:
                handshakes_after = [ln.strip() for ln in f if ln.strip()]
            self.assertEqual(len(handshakes_after), 2)

    def test_mux_only_argv_and_remote_mux_guards(self) -> None:
        from kitty_mux import mux, ssh

        argv = ssh_util.ssh_argv('devbox', 'true', ssh_bin='/usr/bin/ssh', mux_only=True, batch_mode=True)
        self.assertIn('ControlMaster=no', argv)
        self.assertTrue(any(tok.startswith('ProxyCommand=') and tok.endswith('false') for tok in argv), argv)

        cmd = ssh._build_ssh_cmd('/usr/bin/ssh', 'devbox', 'kmux_w1_p1', False, None, 5, mux_only=True)
        self.assertIn('ControlMaster=no', cmd)
        self.assertTrue(any(tok.startswith('ProxyCommand=') and tok.endswith('false') for tok in cmd), cmd)

        cm_enabled = {
            'ok': True, 'enabled': True, 'control_master': 'auto',
            'control_path': '/tmp/cm-devbox', 'control_persist': '600', 'has_persist': True,
        }
        # batch_mode=True / mux_only=True MUST fail fast without invoking ssh when ControlMaster is dead
        with mock.patch.object(ssh_util, 'get_control_master_config_cached', return_value=cm_enabled), \
             mock.patch.object(ssh_util, 'is_control_master_alive', return_value=False), \
             mock.patch.object(mux.subprocess, 'run', side_effect=AssertionError('ssh must not spawn')):
            ok_b, _d_b, err_b = mux._run_remote_mux('devbox', ['save', 'cid'], stdin_payload={}, batch_mode=True)
            self.assertFalse(ok_b)
            self.assertIn('control master offline', err_b)
            rows, err_l = mux.list_workspaces('devbox', mux_only=True)
            self.assertEqual(rows, [])
            self.assertIn('control master offline', str(err_l))

        # Foreground claim/list with ControlMaster enabled serializes via ensure_control_master + attaches mux_only
        seen_cmds: list[list[str]] = []

        def _fake_run(cmd_arg: list[str], **_kw: object) -> object:
            seen_cmds.append(list(cmd_arg))
            return types.SimpleNamespace(returncode=0, stdout='{"ok": true, "workspaces": []}\n', stderr='')

        with mock.patch.object(ssh_util, 'get_control_master_config_cached', return_value=cm_enabled), \
             mock.patch.object(ssh_util, 'ensure_control_master', return_value=(True, 0)) as m_boot, \
             mock.patch.object(mux, 'maybe_wake_host'), \
             mock.patch.object(mux.subprocess, 'run', side_effect=_fake_run):
            rows2, err2 = mux.list_workspaces('devbox', mux_only=False)
        self.assertIsNone(err2)
        self.assertEqual(rows2, [])
        m_boot.assert_called_once()
        self.assertEqual(len(seen_cmds), 1)
        self.assertIn('ControlMaster=no', seen_cmds[0])
        self.assertTrue(any(tok.startswith('ProxyCommand=') and tok.endswith('false') for tok in seen_cmds[0]))

    def test_ssh_util_ensure_control_master_serializes_concurrent_mux_callers(self) -> None:
        pkg_parent = os.path.dirname(os.path.dirname(_TESTS_DIR))
        with tempfile.TemporaryDirectory() as td:
            fake_ssh, _alive, log_file = self._write_fake_ssh(td, succeed=True)
            env = dict(os.environ)
            env['KITTY_MUX_STATE_DIR'] = td
            env['PYTHONPATH'] = pkg_parent
            worker_code = (
                'import sys; '
                f'sys.path.insert(0, {pkg_parent!r}); '
                'from kitty_mux import ssh_util; '
                f'ok, rc = ssh_util.ensure_control_master("muxhost", ssh_bin={fake_ssh!r}, connect_timeout=5); '
                'print(f"{ok}:{rc}")'
            )
            procs = [
                subprocess.Popen(
                    [_PY_BIN, '-c', worker_code],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    env=env,
                )
                for _ in range(4)
            ]
            outs = [p.communicate(timeout=10.0) for p in procs]
            for (stdout, stderr), p in zip(outs, procs):
                self.assertEqual(p.returncode, 0, stderr)
                self.assertEqual(stdout.strip(), 'True:0', stderr)
            with open(log_file, encoding='utf-8') as f:
                handshakes = [ln.strip() for ln in f if ln.strip()]
            self.assertEqual(len(handshakes), 1, f'expected exactly 1 handshake, got {handshakes}')

    def test_quote_remote_arg_and_non_posix_remote_commands(self) -> None:
        import asyncio
        import shlex
        import shutil
        from kitty_mux import mux_bridge, ssh

        def _assert_no_backslash_in_single_quotes(token: str) -> None:
            in_sq = False
            in_dq = False
            i = 0
            while i < len(token):
                ch = token[i]
                if in_sq:
                    self.assertNotEqual(ch, '\\', f'backslash inside single quotes breaks fish: {token!r}')
                    if ch == "'":
                        in_sq = False
                elif in_dq:
                    if ch == '\\':
                        i += 1
                    elif ch == '"':
                        in_dq = False
                else:
                    if ch == "'":
                        in_sq = True
                    elif ch == '"':
                        in_dq = True
                    elif ch == '\\':
                        i += 1
                i += 1
            self.assertFalse(in_sq, f'unclosed single quote: {token!r}')
            self.assertFalse(in_dq, f'unclosed double quote: {token!r}')

        samples = [
            '',
            'plain_token-1.2/3',
            'a b',
            "a'b",
            'a\\b',
            "a\\'b",
            "a'\\b",
            "a\\\\'b",
            'a"b',
            'a\nb',
            'a\\nb',
            '$(id)',
            '$HOME',
            '~',
            '~/dir',
            '=ls',
            '%1',
            '{a,b}',
            '(echo x)',
            '*;?|&><#!^',
            r'''*=*\'*|*=*\"*|*=*\\*)''',
            "APP_FLAG='a\\b'\\''c' app -c",
            '\\',
            "'",
            "a'\\'b",
        ]
        shells = ['/bin/sh']
        fish_bin = shutil.which('fish')
        if fish_bin:
            shells.append(fish_bin)
        for sample in samples:
            quoted = ssh_util.quote_remote_arg(sample)
            _assert_no_backslash_in_single_quotes(quoted)
            self.assertEqual(shlex.split(quoted), [sample], f'shlex mismatch for {sample!r} -> {quoted!r}')
            for sh_bin in shells:
                res = subprocess.run(
                    [sh_bin],
                    input=f'printf "%s" {quoted}',
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(res.returncode, 0, f'{sh_bin} failed on {sample!r}: {res.stderr}')
                self.assertEqual(res.stdout, sample, f'{sh_bin} decoded mismatch for {sample!r}')

        # ssh._build_ssh_cmd must never emit backslashes inside single quotes (regression for fish + posix wrapper).
        cmd = ssh._build_ssh_cmd(
            '/usr/bin/ssh',
            'devbox',
            'kmux_w1_p1',
            False,
            "/srv/it's\\app",
            5,
            ws_id='w1',
            resurrect_cmd="APP_FLAG='a\\b'\\''c' app -c",
        )
        remote_cmdline = cmd[-1]
        _assert_no_backslash_in_single_quotes(remote_cmdline)
        parts = shlex.split(remote_cmdline)
        self.assertEqual(parts[0], 'env')
        self.assertIn("KMUX_TARGET_DIR=/srv/it's\\app", parts)
        self.assertIn("KMUX_RESURRECT_CMD=APP_FLAG='a\\b'\\''c' app -c", parts)
        sh_idx = parts.index('-c')
        self.assertEqual(parts[sh_idx - 1], 'sh')
        # The decoded inner script must itself be valid POSIX sh syntax.
        chk = subprocess.run(['/bin/sh', '-n', '-c', parts[sh_idx + 1]], capture_output=True, text=True, check=False)
        self.assertEqual(chk.returncode, 0, chk.stderr)
        if fish_bin:
            fchk = subprocess.run([fish_bin, '-n'], input=remote_cmdline, capture_output=True, text=True, check=False)
            self.assertEqual(fchk.returncode, 0, fchk.stderr)

        # mux_bridge.HostTunnel._build_tunnel_argv must wrap REMOTE_RELAY_SH inside `sh -c ...`.
        with tempfile.TemporaryDirectory() as td:
            bridge = mux_bridge.MuxBridge(os.path.join(td, 'b.sock'))

            async def _build() -> list[str]:
                argv, _, _ = mux_bridge.HostTunnel(bridge, 'devbox')._build_tunnel_argv(force_no_cm=False)
                return argv

            tunnel_argv = asyncio.run(_build())
        relay_cmdline = tunnel_argv[-1]
        self.assertTrue(relay_cmdline.startswith('sh -c '), relay_cmdline)
        _assert_no_backslash_in_single_quotes(relay_cmdline)
        self.assertEqual(shlex.split(relay_cmdline), ['sh', '-c', mux_bridge.REMOTE_RELAY_SH])
        if fish_bin:
            fchk2 = subprocess.run([fish_bin, '-n'], input=relay_cmdline, capture_output=True, text=True, check=False)
            self.assertEqual(fchk2.returncode, 0, fchk2.stderr)

        # run_remote_cmd SSH fallback wraps string commands in `sh -c` and uses portable quoting for argv.
        seen: list[list[str]] = []

        def _fake_run(argv: list[str], **_kw: object) -> object:
            seen.append(list(argv))
            return types.SimpleNamespace(returncode=0, stdout='ok', stderr='')

        with mock.patch.object(mux_bridge, 'rpc_call', return_value=(False, None, 'tunnel_not_connected')), \
             mock.patch.object(ssh_util, 'is_control_master_alive', return_value=True), \
             mock.patch.object(ssh_util.subprocess, 'run', side_effect=_fake_run):
            ssh_util.run_remote_cmd('devbox', 'export X="${X:-1}"; echo "$X"')
            ssh_util.run_remote_cmd('devbox', ['printf', '%s', "a\\'b"])
        self.assertEqual(len(seen), 2)
        self.assertEqual(shlex.split(seen[0][-1]), ['sh', '-c', 'export X="${X:-1}"; echo "$X"'])
        _assert_no_backslash_in_single_quotes(seen[0][-1])
        self.assertEqual(shlex.split(seen[1][-1]), ['printf', '%s', "a\\'b"])
        _assert_no_backslash_in_single_quotes(seen[1][-1])


if __name__ == '__main__':
    unittest.main()
