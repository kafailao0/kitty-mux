"""Tests for startup resilience fixes:
1. POSIX PATH bootstrap for resurrected/exec commands under minimal GUI/non-login PATH.
2. On-demand Wake-on-LAN (startup auto-reattach, recovery, and managed panes never auto-wake).
3. Actionable SSH ControlMaster bootstrap error capture and plugin host-prep hooks.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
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

from kitty_mux import actions_workspace
from kitty_mux import manifest
from kitty_mux import mux
from kitty_mux import mux_attach
from kitty_mux import plugins as mux_plugins
from kitty_mux import registry
from kitty_mux import remote_context
from kitty_mux import ssh as mux_ssh
from kitty_mux import ssh_util
from kitty_mux import ws_sync
from kitty_mux import zmx

_PY_BIN = (
    '/usr/bin/python3'
    if (sys.platform == 'darwin' and os.path.exists('/usr/bin/python3'))
    else (shutil.which('python3') or sys.executable)
)


class _FakeBoss:
    def __init__(self) -> None:
        self.os_window_map: dict[int, Any] = {1: types.SimpleNamespace(os_window_id=1, tabs=[])}
        self.active_tab_manager = self.os_window_map[1]
        self.active_window = None
        self.window_id_map: dict[int, Any] = {}
        self.all_windows: list[Any] = []


class TestResurrectPathBootstrap(unittest.TestCase):
    def test_posix_wrapper_bootstraps_home_local_bin_and_preserves_quoting(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fake_home = os.path.join(td, 'home')
            local_bin = os.path.join(fake_home, '.local', 'bin')
            os.makedirs(local_bin, exist_ok=True)
            out_json = os.path.join(td, 'out.json')
            pwn_file = os.path.join(td, 'pwned')
            tool = os.path.join(local_bin, 'fake_agent')
            with open(tool, 'w', encoding='utf-8') as f:
                f.write(
                    f'#!{_PY_BIN}\n'
                    'import json, sys\n'
                    f'open({out_json!r}, "w", encoding="utf-8").write(json.dumps(sys.argv[1:]))\n'
                )
            os.chmod(tool, stat.S_IRWXU)

            wrapper = zmx.build_posix_wrapper_cmd(for_resurrect=False)
            resurrect_cmd = f"fake_agent -c 'x\\' '; touch {pwn_file} #'"
            clean_env = {
                'HOME': fake_home,
                'PATH': '/usr/bin:/bin:/usr/sbin:/sbin',
                'SHELL': '/bin/sh',
            }
            res = subprocess.run(
                ['/bin/sh', '-c', wrapper, '_', resurrect_cmd],
                env=clean_env,
                capture_output=True,
                text=True,
                timeout=10.0,
                check=False,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertFalse(os.path.exists(pwn_file))
            with open(out_json, encoding='utf-8') as f:
                self.assertEqual(json.load(f), ['-c', 'x\\', f'; touch {pwn_file} #'])

    def test_posix_wrapper_falls_back_to_login_shell_path_for_custom_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fake_home = os.path.join(td, 'home')
            custom_bin = os.path.join(td, 'custom-tool-dir')
            os.makedirs(fake_home, exist_ok=True)
            os.makedirs(custom_bin, exist_ok=True)

            tool = os.path.join(custom_bin, 'my_custom_agent')
            with open(tool, 'w', encoding='utf-8') as f:
                f.write('#!/bin/sh\necho "ran:$*"\n')
            os.chmod(tool, stat.S_IRWXU)

            fake_shell = os.path.join(td, 'fake-zsh')
            with open(fake_shell, 'w', encoding='utf-8') as f:
                f.write(
                    '#!/bin/sh\n'
                    f'printf "motd noise\\n__KMUX_PATH__{custom_bin}:/usr/bin:/bin\\n"\n'
                )
            os.chmod(fake_shell, stat.S_IRWXU)

            wrapper = zmx.build_posix_wrapper_cmd(for_resurrect=False)
            clean_env = {
                'HOME': fake_home,
                'PATH': '/usr/bin:/bin',
                'SHELL': fake_shell,
            }
            res = subprocess.run(
                ['/bin/sh', '-c', wrapper, '_', 'my_custom_agent --continue'],
                env=clean_env,
                capture_output=True,
                text=True,
                timeout=10.0,
                check=False,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(res.stdout.strip(), 'ran:--continue')

    def test_local_zmx_env_enriches_minimal_path_preserving_prefix(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fake_home = os.path.join(td, 'home')
            local_bin = os.path.join(fake_home, '.local', 'bin')
            os.makedirs(local_bin, exist_ok=True)
            with mock.patch.dict(os.environ, {'HOME': fake_home, 'PATH': '/custom/first:/usr/bin:/bin'}):
                env = zmx.local_zmx_env()
            parts = env['PATH'].split(os.pathsep)
            self.assertEqual(parts[0], '/custom/first')
            self.assertIn(local_bin, parts)


class TestOnDemandWakeOnLan(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self._env_patch = mock.patch.dict(os.environ, {'KITTY_MUX_STATE_DIR': self._td.name})
        self._env_patch.start()
        registry.reset_for_tests()
        ws_sync.reset_for_tests()

    def tearDown(self) -> None:
        ws_sync.reset_for_tests()
        registry.reset_for_tests()
        self._env_patch.stop()
        self._td.cleanup()

    def test_auto_reattach_skips_sleeping_wol_host_silently_without_waking(self) -> None:
        ws_sync._write_desired_open_workspaces([
            {'host': 'sleepbox', 'ws_id': 'w1', 'ws_name': 'main', 'os_window_group': 1},
        ])
        boss = _FakeBoss()
        with mock.patch.object(mux, 'is_wol_host', return_value=True), \
             mock.patch.object(mux, 'is_wol_host_awake', return_value=False), \
             mock.patch.object(mux, 'claim_workspace', side_effect=AssertionError('must not claim sleeping WoL host')), \
             mock.patch.object(mux, 'maybe_wake_host', side_effect=AssertionError('must not wake')), \
             mock.patch.object(ws_sync.plugins, 'notify') as m_notify, \
             mock.patch.object(ws_sync.mainthread, 'run_async', side_effect=lambda fn, cb, **_kw: cb(fn(), None)):
            ws_sync.begin_startup_auto_reattach(boss)

        m_notify.assert_not_called()
        # Preserved in desired set, but marked done so it does not keep retrying/spamming
        self.assertEqual(ws_sync.pending_reattach_count(), 1)
        self.assertEqual(ws_sync.process_auto_reattach_tick(boss, now=99999.0), 0)
        saved = ws_sync._read_desired_open_workspaces()
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0]['host'], 'sleepbox')

    def test_auto_reattach_claims_awake_wol_host_with_allow_wake_false(self) -> None:
        ws_sync._write_desired_open_workspaces([
            {'host': 'awakebox', 'ws_id': 'w1', 'ws_name': 'main', 'os_window_group': 1},
        ])
        boss = _FakeBoss()
        claim_calls: list[dict[str, Any]] = []

        def _fake_claim(h: str, wid: str, **kw: Any) -> tuple[dict[str, Any] | None, str | None]:
            claim_calls.append({'host': h, 'ws_id': wid, **kw})
            return (None, 'transient')

        with mock.patch.object(mux, 'is_wol_host', return_value=True), \
             mock.patch.object(mux, 'is_wol_host_awake', return_value=True), \
             mock.patch.object(mux, 'claim_workspace', side_effect=_fake_claim), \
             mock.patch.object(ws_sync.plugins, 'notify'), \
             mock.patch.object(ws_sync.mainthread, 'run_async', side_effect=lambda fn, cb, **_kw: cb(fn(), None)):
            ws_sync.begin_startup_auto_reattach(boss)

        self.assertEqual(len(claim_calls), 1)
        self.assertFalse(claim_calls[0]['allow_wake'])

    def test_managed_pane_args_and_ssh_no_auto_wake_flag(self) -> None:
        remote_argv = manifest.build_managed_pane_launch_args('sleepbox', 'kmux_w1_p1', ws_id='w1')
        local_argv = manifest.build_managed_pane_launch_args('local', 'kmux_w1_p1', ws_id='w1')
        self.assertIn('--no-auto-wake', remote_argv)
        self.assertNotIn('--no-auto-wake', local_argv)

        py_idx = next(i for i, tok in enumerate(remote_argv) if tok.endswith(('ssh.py', 'mux_attach.py')))
        parsed_rc = remote_context.parse_ssh_py_argv(remote_argv[py_idx + 1 :])
        self.assertEqual(parsed_rc['host'], 'sleepbox')
        self.assertEqual(parsed_rc['session'], 'kmux_w1_p1')

        parsed_ma = mux_attach._parse_cli(remote_argv[py_idx + 1 :])
        self.assertEqual(parsed_ma['host'], 'sleepbox')
        self.assertEqual(parsed_ma['session'], 'kmux_w1_p1')

        # `# wol-auto no` parses to auto_wake=False
        ssh_cfg = os.path.join(self._td.name, 'ssh_config')
        with open(ssh_cfg, 'w', encoding='utf-8') as f:
            f.write(
                'Host sleepbox\n'
                '    HostName sleepbox.local\n'
                '    # wol-mac 11:22:33:44:55:66\n'
                '    # wol-ip 192.168.1.50\n'
                '    # wol-auto no\n'
            )
        wol_cfg = mux_ssh._load_wol_config('sleepbox', config_path=ssh_cfg)
        self.assertIsNotNone(wol_cfg)
        self.assertFalse(wol_cfg['auto_wake'])

        # run_loop(..., auto_wake=False) must NOT call _maybe_wake_host on initial connect
        with mock.patch.object(mux_ssh, '_load_wol_config', return_value={'mac': '11:22:33:44:55:66', 'ip': '192.168.1.50', 'port': 22, 'auto_wake': True}), \
             mock.patch.object(mux_ssh, '_maybe_wake_host', side_effect=AssertionError('must not auto-wake')), \
             mock.patch.object(mux_ssh, '_ensure_control_master', return_value=(False, 255)):
            rc = mux_ssh.run_loop('sleepbox', session='main', once=True, auto_wake=False)
        self.assertEqual(rc, 255)


class TestBootstrapErrorAndHostPrepHooks(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self._env_patch = mock.patch.dict(os.environ, {'KITTY_MUX_STATE_DIR': self._td.name})
        self._env_patch.start()
        registry.reset_for_tests()
        ws_sync.reset_for_tests()
        with ssh_util._BOOTSTRAP_ERR_LOCK:
            ssh_util._LAST_BOOTSTRAP_ERR.clear()

    def tearDown(self) -> None:
        ws_sync.reset_for_tests()
        registry.reset_for_tests()
        with ssh_util._BOOTSTRAP_ERR_LOCK:
            ssh_util._LAST_BOOTSTRAP_ERR.clear()
        self._env_patch.stop()
        self._td.cleanup()

    def test_extract_concise_ssh_error_strips_log_prefix_and_prioritizes_auth(self) -> None:
        raw = (
            'debug1: Local version string SSH-2.0-OpenSSH_10.6\n'
            'E0102 12:34:56.789012       1 proxy.go:42] Proxy error: '
            'SSO session expired; please re-authenticate\n'
            'kex_exchange_identification: Connection closed by remote host\n'
            'Connection closed by UNKNOWN port 65535\n'
        )
        msg = ssh_util._extract_concise_ssh_error(raw)
        self.assertIn('Proxy error: SSO session expired', msg)
        self.assertNotIn('E0102', msg)
        self.assertNotIn('UNKNOWN port 65535', msg)

    def test_ensure_control_master_captures_stderr_and_surfaces_in_remote_mux(self) -> None:
        fake_ssh = os.path.join(self._td.name, 'fake-ssh-auth')
        script = f"""#!{_PY_BIN}
import sys
args = sys.argv[1:]
if '-G' in args:
    print('controlmaster auto')
    print('controlpath {os.path.join(self._td.name, "cm-sock")}')
    print('controlpersist 600')
    sys.exit(0)
if '-O' in args and 'check' in args:
    sys.exit(255)
sys.stderr.write('E0102 12:34:56.789012 1 proxy.go:42] Proxy error: SSO session expired\\n')
sys.stderr.write('Connection closed by UNKNOWN port 65535\\n')
sys.exit(255)
"""
        with open(fake_ssh, 'w', encoding='utf-8') as f:
            f.write(script)
        os.chmod(fake_ssh, stat.S_IRWXU)

        ssh_util.clear_ssh_bin_cache()
        with mock.patch.dict(os.environ, {'KITTY_MUX_SSH_BIN': fake_ssh}):
            ssh_util.clear_ssh_bin_cache()
            with ssh_util._CM_CFG_LOCK:
                ssh_util._CM_CFG_CACHE.clear()
            ok, rc = ssh_util.ensure_control_master('authbox.example.com', ssh_bin=fake_ssh, connect_timeout=4)
            self.assertEqual((ok, rc), (False, 255))
            err = ssh_util.get_last_bootstrap_error('authbox.example.com')
            self.assertIn('SSO session expired', err)

            # Persisted in fail stamp so another process (e.g. kmux popup) sees the same error
            with ssh_util._BOOTSTRAP_ERR_LOCK:
                ssh_util._LAST_BOOTSTRAP_ERR.clear()
            err_from_disk = ssh_util.get_last_bootstrap_error('authbox.example.com')
            self.assertIn('SSO session expired', err_from_disk)

            # _run_remote_mux surfaces the real error instead of generic 'control master bootstrap failed'
            ok_m, _data_m, err_m = mux._run_remote_mux('authbox.example.com', ['list'], allow_wake=False)
            self.assertFalse(ok_m)
            self.assertIn('SSO session expired', err_m)
        ssh_util.clear_ssh_bin_cache()

    def test_ws_sync_calls_prepare_host_once_per_host_handles_cancel_and_resume(self) -> None:
        ws_sync._write_desired_open_workspaces([
            {'host': 'authhost', 'ws_id': 'w1', 'ws_name': 'dev', 'os_window_group': 1},
            {'host': 'authhost', 'ws_id': 'w2', 'ws_name': 'api', 'os_window_group': 1},
        ])
        boss = _FakeBoss()
        prep_cbs: list[Any] = []

        def _fake_prep(_boss: Any, host: str, on_ready: Any, **_kw: Any) -> bool:
            self.assertEqual(host, 'authhost')
            prep_cbs.append(on_ready)
            return True

        claimed: list[str] = []

        def _fake_claim(_h: str, wid: str, **_kw: Any) -> tuple[dict[str, Any] | None, str | None]:
            claimed.append(wid)
            return (None, 'not ready')

        with mock.patch.object(ws_sync.plugins, 'prepare_host_before_resurrect', side_effect=_fake_prep), \
             mock.patch.object(mux, 'is_wol_host', return_value=False), \
             mock.patch.object(mux, 'claim_workspace', side_effect=_fake_claim), \
             mock.patch.object(ws_sync.plugins, 'notify'), \
             mock.patch.object(ws_sync.mainthread, 'run_async', side_effect=lambda fn, cb, **_kw: cb(fn(), None)):
            ws_sync.begin_startup_auto_reattach(boss)
            # Coalesced: only 1 prepare call for 2 workspaces on the same host
            self.assertEqual(len(prep_cbs), 1)
            # Subsequent tick while preparing must NOT re-trigger prepare
            ws_sync.process_auto_reattach_tick(boss, now=99999.0)
            self.assertEqual(len(prep_cbs), 1)

            # User cancels auth -> workspaces paused cleanly without calling claim or re-popping
            prep_cbs[0](False)
            self.assertEqual(claimed, [])
            ws_sync.process_auto_reattach_tick(boss, now=99999.0)
            self.assertEqual(len(prep_cbs), 1)

            # Later, after auth succeeds, resume_host_auto_reattach skips re-prepare and claims both!
            resumed = ws_sync.resume_host_auto_reattach(boss, 'authhost', skip_prepare=True)
            self.assertEqual(resumed, 2)
            self.assertEqual(len(prep_cbs), 1)
            self.assertEqual(sorted(claimed), ['w1', 'w2'])

    def test_prepare_host_and_new_workspace_actions_wire_plugin_hook(self) -> None:
        boss = _FakeBoss()
        # only_if_handled=True is a silent no-op when no plugin claims the host
        called: list[bool] = []
        with mock.patch.object(mux_plugins, 'get_plugins', return_value=[]):
            handled = mux_plugins.prepare_host_before_resurrect(
                boss, 'plainhost', lambda ok: called.append(ok), only_if_handled=True
            )
        self.assertFalse(handled)
        self.assertEqual(called, [])

        # handle_new_workspace waits for prepare_host_before_resurrect
        prep_calls: list[str] = []

        def _cancel_prep(_b: Any, host: str, on_ready: Any, **_kw: Any) -> bool:
            prep_calls.append(host)
            on_ready(False)
            return True

        with mock.patch.object(actions_workspace.mux_plugins, 'prepare_host_before_resurrect', side_effect=_cancel_prep), \
             mock.patch.object(actions_workspace.shpool_mux, 'create_workspace', side_effect=AssertionError('must wait for prep')):
            actions_workspace.handle_new_workspace(['kitten', 'new_workspace', 'authhost', 'dev'], 1, boss, None, None)
        self.assertEqual(prep_calls, ['authhost'])

    def test_prepare_host_before_resurrect_supports_local_in_plugins_ws_sync_and_actions(self) -> None:
        boss = _FakeBoss()
        seen_hosts: list[str] = []
        held_cbs: list[Any] = []

        class _LocalPrepPlugin:
            __name__ = 'local_prep_test'

            @staticmethod
            def on_before_resurrect(_b: Any, host: str, on_ready: Any) -> bool:
                seen_hosts.append(host)
                if host == 'local':
                    held_cbs.append(on_ready)
                    return True
                return False

        # plugins.prepare_host_before_resurrect normalizes LOCAL -> local and invokes plugin
        with mock.patch.object(mux_plugins, 'get_plugins', return_value=[_LocalPrepPlugin]):
            deferred = mux_plugins.prepare_host_before_resurrect(boss, 'LOCAL', lambda _ok: None)
        self.assertTrue(deferred)
        self.assertEqual(seen_hosts, ['local'])
        self.assertEqual(len(held_cbs), 1)
        held_cbs.clear()
        seen_hosts.clear()

        # ws_sync invokes prepare_host_before_resurrect for local workspaces too (does not bypass local)
        ws_sync._write_desired_open_workspaces([
            {'host': 'local', 'ws_id': 'wloc', 'ws_name': 'main', 'os_window_group': 1},
        ])
        claimed: list[str] = []

        def _fake_claim(_h: str, wid: str, **_kw: Any) -> tuple[dict[str, Any] | None, str | None]:
            claimed.append(wid)
            return (None, 'not ready')

        with mock.patch.object(mux_plugins, 'get_plugins', return_value=[_LocalPrepPlugin]), \
             mock.patch.object(mux, 'claim_workspace', side_effect=_fake_claim), \
             mock.patch.object(ws_sync.plugins, 'notify'), \
             mock.patch.object(ws_sync.mainthread, 'run_async', side_effect=lambda fn, cb, **_kw: cb(fn(), None)):
            ws_sync.begin_startup_auto_reattach(boss)
            self.assertEqual(seen_hosts, ['local'])
            self.assertEqual(len(held_cbs), 1)
            self.assertEqual(claimed, [])

            # Completing local prep unblocks claim_workspace
            held_cbs[0](True)
            self.assertEqual(claimed, ['wloc'])

        # actions_workspace.handle_prepare_host routes local through prepare_host_before_resurrect
        seen_hosts.clear()
        held_cbs.clear()
        with mock.patch.object(mux_plugins, 'get_plugins', return_value=[_LocalPrepPlugin]):
            actions_workspace.handle_prepare_host(['kitten', 'prepare_host', 'local'], 1, boss, None, None)
        self.assertEqual(seen_hosts, ['local'])
        self.assertEqual(len(held_cbs), 1)

    def test_ssh_local_loop_checks_cwd_traversability(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            good_dir = os.path.join(td, 'good')
            blocked_dir = os.path.join(td, 'blocked')
            os.makedirs(good_dir)
            os.makedirs(blocked_dir)

            seen_cwds: list[str | None] = []

            def _fake_run_child(_cmd: list[str], _ap: Any, *, env: Any = None, cwd: str | None = None) -> int:
                seen_cwds.append(cwd)
                return 0

            fake_list = types.SimpleNamespace(returncode=0, stdout='')
            orig_access = os.access
            with mock.patch.object(mux_ssh, '_find_local_zmx', return_value='/usr/bin/true'), \
                 mock.patch.object(mux_ssh.subprocess, 'run', return_value=fake_list), \
                 mock.patch.object(mux_ssh, '_notify_kitty_attach'), \
                 mock.patch.object(mux_ssh, '_replay_local_pane_vars'), \
                 mock.patch.object(mux_ssh, '_restore_tty_state'), \
                 mock.patch.object(mux_ssh, '_check_takeover_on_exit', return_value=False), \
                 mock.patch.object(mux_ssh, '_clear_kitty_remote'), \
                 mock.patch.object(mux_ssh, '_run_child_wait', side_effect=_fake_run_child), \
                 mock.patch.object(
                     mux_ssh.os,
                     'access',
                     side_effect=lambda p, m: False if p == blocked_dir else orig_access(p, m),
                 ):
                mux_ssh._run_local_loop(session='kmux_w1_p1', remote_dir=good_dir)
                mux_ssh._run_local_loop(session='kmux_w1_p1', remote_dir=blocked_dir)
                mux_ssh._run_local_loop(session='kmux_w1_p1', remote_dir=os.path.join(td, 'missing'))

            self.assertEqual(seen_cwds, [good_dir, None, None])


if __name__ == '__main__':
    unittest.main()
