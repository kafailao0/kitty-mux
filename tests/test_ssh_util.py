"""Tests for ssh_util host validation, ssh_argv construction, config ssh_bin, and CM reset (P0-2c, P0-10, B1-4)."""

from __future__ import annotations

import os
import socket
import sys
import tempfile
import unittest
from unittest import mock

_REPO_PARENT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
if _REPO_PARENT not in sys.path:
    sys.path.insert(0, _REPO_PARENT)

from kitty_mux import config as mux_config
from kitty_mux import ssh_util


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


if __name__ == '__main__':
    unittest.main()
