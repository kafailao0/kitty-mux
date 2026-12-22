"""Pure unit tests for [resurrect].preserve_env parsing, quoting, and PATH bootstrap."""

from __future__ import annotations

import base64
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

_TESTS_DIR = os.path.dirname(os.path.realpath(__file__))
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)
import _bootstrap  # noqa: E402,F401

from kitty_mux import config as mux_config
from kitty_mux import telemetry
from kitty_mux import zmx


class TestResurrectPreserveEnv(unittest.TestCase):
    def test_get_preserve_env_validates_and_deduplicates(self) -> None:
        cfg = {
            'resurrect': {
                'enabled': True,
                'preserve_env': ['MY_APP*', ' MY_APP* ', 'EXACT', 'BAD PAT', 'BAD=1', 'x\ny', '', 42],
            }
        }
        self.assertEqual(mux_config.get_resurrect_preserve_env(cfg), ('MY_APP*', 'EXACT'))
        self.assertEqual(
            mux_config.get_resurrect_preserve_env({'resurrect': {'enabled': False, 'preserve_env': ['MY_APP*']}}),
            (),
        )
        self.assertEqual(mux_config.get_resurrect_preserve_env({'resurrect': {}}), ())

    def test_resolve_resurrect_and_prefill_prepend_quoted_env(self) -> None:
        cfg = {
            'resurrect': {
                'enabled': True,
                'prefill_unlisted': True,
                'preserve_env': ['MY_APP*'],
                'commands': ['aider'],
                'overrides': {'re:--mode=dev': 'mytool -c'},
            }
        }
        env = {
            'MY_APP_B': '2',
            'MY_APP_A': "a'b; touch /tmp/nope",
            'MY_APP_EMPTY': '',
            'MY_APP_CTL': 'bad\nline',
            '1INVALID': 'x',
            'OTHER_SECRET': 'hidden',
        }
        with mock.patch.object(mux_config, 'load_config', return_value=cfg):
            res = mux_config.resolve_resurrect_command(
                'cli', '/opt/cli --mode=dev', argv=['/opt/cli', '--mode=dev'], env=env
            )
            self.assertEqual(
                res,
                "MY_APP_A='a'\"'\"'b; touch /tmp/nope' MY_APP_B=2 MY_APP_EMPTY='' mytool -c",
            )
            # Prefill gets the same sanitized prefix
            pf = mux_config.resolve_prefill_command('custom', 'custom --flag', env={'MY_APP_X': '1', 'SECRET': 'no'})
            self.assertEqual(pf, 'MY_APP_X=1 custom --flag')
            # Oversized combined command (>1024) drops prefix rather than truncating mid-quote
            big_env = {'MY_APP_1': 'a' * 400, 'MY_APP_2': 'b' * 400, 'MY_APP_3': 'c' * 400}
            self.assertEqual(mux_config.resolve_resurrect_command('aider', 'aider', argv=['aider'], env=big_env), 'aider')

    def test_telemetry_parse_diff_probe_and_sig(self) -> None:
        raw_env = b'MY_APP_A=1\x00MY_APP_SHARED=on\x00SECRET=tok\x001BAD=x\x00MY_APP_CTL=a\nb\x00'
        fg = telemetry._parse_nul_environ_bytes(raw_env, ('MY_APP*',))
        base = telemetry._parse_nul_environ_bytes(b'MY_APP_SHARED=on\x00', ('MY_APP*',))
        self.assertEqual(telemetry._diff_proc_env(fg, base, require_base=True), {'MY_APP_A': '1'})
        self.assertEqual(telemetry._diff_proc_env(fg, None, require_base=True), {})
        self.assertEqual(telemetry._diff_proc_env(fg, None, require_base=False), {'MY_APP_A': '1', 'MY_APP_SHARED': 'on'})

        probe_plain = telemetry._build_metrics_probe_cmd()
        self.assertNotIn('--env-b64', probe_plain)
        probe_env = telemetry._build_metrics_probe_cmd(('MY_APP*',))
        expected_b64 = base64.b64encode(json.dumps(['MY_APP*'], separators=(',', ':')).encode()).decode()
        self.assertIn(f'--env-b64 {expected_b64} ', probe_env)

        out = (
            'LOAD 0.50\nNCPU 4\nMEM 20\nDISK 10\n'
            'SESS_CMD_JSON kmux_w1_p1 {"comm":"tool","argv":["tool"],"env":{"MY_APP_A":"1","BAD=K":"2","CTL":"x\\ny"}}\n'
        )
        m1 = telemetry._parse_host_metrics_output('devbox', out)
        assert m1 is not None
        self.assertEqual(m1['session_cmd_envs'], {'kmux_w1_p1': {'MY_APP_A': '1'}})

        m2 = dict(m1, session_cmd_envs={'kmux_w1_p1': {'MY_APP_A': '2'}})
        self.assertNotEqual(telemetry._metrics_sig(m1), telemetry._metrics_sig(m2))

    def test_posix_wrapper_bootstraps_path_with_leading_env_assignments(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fake_home = os.path.join(td, 'home')
            custom_bin = os.path.join(td, 'custom-bin')
            os.makedirs(fake_home)
            os.makedirs(custom_bin)

            tool = os.path.join(custom_bin, 'my_env_tool')
            with open(tool, 'w', encoding='utf-8') as f:
                f.write('#!/bin/sh\nprintf "%s|%s|%s\\n" "$MY_APP_A" "$MY_APP_B" "$*"\n')
            os.chmod(tool, stat.S_IRWXU)

            fake_shell = os.path.join(td, 'fake-sh')
            with open(fake_shell, 'w', encoding='utf-8') as f:
                f.write(f'#!/bin/sh\nprintf "__KMUX_PATH__{custom_bin}:/usr/bin:/bin\\n"\n')
            os.chmod(fake_shell, stat.S_IRWXU)

            wrapper = zmx.build_posix_wrapper_cmd(for_resurrect=False)
            clean_env = {'HOME': fake_home, 'PATH': '/usr/bin:/bin', 'SHELL': fake_shell}

            # Unquoted env assignments
            r1 = subprocess.run(
                ['/bin/sh', '-c', wrapper, '_', 'MY_APP_A=1 MY_APP_B=on my_env_tool -c'],
                env=clean_env,
                capture_output=True,
                text=True,
                timeout=10.0,
                check=False,
            )
            self.assertEqual(r1.returncode, 0, r1.stderr)
            self.assertEqual(r1.stdout.strip(), '1|on|-c')

            # Quoted env value containing spaces and a single quote
            r2 = subprocess.run(
                ['/bin/sh', '-c', wrapper, '_', "MY_APP_A='hi there' MY_APP_B='x'\"'\"'y' my_env_tool -c"],
                env=clean_env,
                capture_output=True,
                text=True,
                timeout=10.0,
                check=False,
            )
            self.assertEqual(r2.returncode, 0, r2.stderr)
            self.assertEqual(r2.stdout.strip(), "hi there|x'y|-c")


if __name__ == '__main__':
    unittest.main()
