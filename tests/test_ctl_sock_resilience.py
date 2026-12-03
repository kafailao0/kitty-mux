"""Unit tests for fail-closed kmux-ctl socket cleanup, fallback discovery, and telemetry self-healing."""

from __future__ import annotations

import os
import shlex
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

from kitty_mux import kmux_ctl
from kitty_mux import paths
from kitty_mux import ssh as mux_ssh
from kitty_mux import telemetry


def _extract_cleanup_snippet(ctl_dir: str) -> str:
    with mock.patch.object(mux_ssh, '_resolve_local_ctl_sock', return_value=('/tmp/fake-ctl.sock', '1234')):
        cmd = mux_ssh._build_ssh_cmd(
            '/usr/bin/ssh', 'devbox', 'kmux_w1_p1', False, None, 5,
            remote_ctl_dir=ctl_dir,
        )
    remote_arg = cmd[-1]
    sh_c_idx = remote_arg.index(' sh -c ')
    remote_script = shlex.split(remote_arg[sh_c_idx + len(' sh -c '):])[0]
    start = remote_script.index('_kmux_sock_live()')
    end = remote_script.index('trap _kmux_ctl_cleanup EXIT HUP INT TERM;') + len('trap _kmux_ctl_cleanup EXIT HUP INT TERM;')
    return remote_script[start:end]


class CtlSocketCleanupTrapTests(unittest.TestCase):
    def test_cleanup_preserves_live_socket_prunes_dead_and_heals_dangling_symlink(self) -> None:
        with tempfile.TemporaryDirectory(prefix='km-', dir='/tmp') as tmp:
            ctl_dir = os.path.join(tmp, 'ctl')
            run_dir = os.path.join(tmp, 'run')
            os.makedirs(ctl_dir, mode=0o700)
            os.makedirs(run_dir, mode=0o700)

            own_sock = os.path.join(ctl_dir, 'kmux-ctl-1-own.sock')
            live_sock = os.path.join(ctl_dir, 'kmux-ctl-1-live.sock')
            dead_sock = os.path.join(ctl_dir, 'kmux-ctl-1-dead.sock')

            srv_own = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv_live = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv_dead = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                srv_own.bind(own_sock)
                srv_own.listen(2)
                srv_live.bind(live_sock)
                srv_live.listen(2)
                srv_dead.bind(dead_sock)
                srv_dead.listen(2)
                srv_dead.close()  # dead_sock remains on disk -> ECONNREFUSED

                ctl_link = os.path.join(ctl_dir, 'kmux-ctl.sock')
                run_link = os.path.join(run_dir, 'kmux-ctl.sock')
                os.symlink(own_sock, ctl_link)
                # Simulate an already-dangling symlink pointing to a previously deleted socket
                os.symlink(os.path.join(ctl_dir, 'kmux-ctl-1-gone.sock'), run_link)

                snippet = _extract_cleanup_snippet(ctl_dir)
                script = (
                    f'CTL_DIR={shlex.quote(ctl_dir)}; '
                    f'HOME_CTL_DIR={shlex.quote(ctl_dir)}; '
                    f'RUN_DIR={shlex.quote(run_dir)}; '
                    f'CTL_SOCK_ABS={shlex.quote(own_sock)}; '
                    f'{snippet} '
                    'kill -HUP $$'
                )
                subprocess.run(['sh', '-c', script], check=False)

                self.assertFalse(os.path.exists(own_sock))
                self.assertFalse(os.path.exists(dead_sock))
                self.assertTrue(os.path.exists(live_sock))
                self.assertEqual(os.readlink(ctl_link), live_sock)
                self.assertEqual(os.readlink(run_link), live_sock)
            finally:
                srv_own.close()
                srv_live.close()

    def test_cleanup_never_deletes_peer_socket_when_probe_is_indeterminate(self) -> None:
        with tempfile.TemporaryDirectory(prefix='km-', dir='/tmp') as tmp:
            ctl_dir = os.path.join(tmp, 'ctl')
            os.makedirs(ctl_dir, mode=0o700)

            own_sock = os.path.join(ctl_dir, 'kmux-ctl-1-own.sock')
            peer_sock = os.path.join(ctl_dir, 'kmux-ctl-1-peer.sock')

            srv_own = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv_peer = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                srv_own.bind(own_sock)
                srv_own.listen(2)
                srv_peer.bind(peer_sock)
                srv_peer.listen(2)

                ctl_link = os.path.join(ctl_dir, 'kmux-ctl.sock')
                os.symlink(own_sock, ctl_link)

                snippet = _extract_cleanup_snippet(ctl_dir)
                # Override _kmux_sock_live to simulate python3 killed by SIGHUP (rc=129)
                script = (
                    f'CTL_DIR={shlex.quote(ctl_dir)}; '
                    f'HOME_CTL_DIR={shlex.quote(ctl_dir)}; '
                    'RUN_DIR=/nonexistent; '
                    f'CTL_SOCK_ABS={shlex.quote(own_sock)}; '
                    f'{snippet} '
                    '_kmux_sock_live() { return 129; }; '
                    'exit 0'
                )
                subprocess.run(['sh', '-c', script], check=False)

                self.assertFalse(os.path.exists(own_sock))
                self.assertTrue(os.path.exists(peer_sock))
                self.assertEqual(os.readlink(ctl_link), peer_sock)
            finally:
                srv_own.close()
                srv_peer.close()


class CtlSocketDiscoveryAndSelfHealTests(unittest.TestCase):
    def setUp(self) -> None:
        with telemetry._LOCK:
            telemetry._CTL_HEAL_LAST_TS.clear()

    def tearDown(self) -> None:
        with telemetry._LOCK:
            telemetry._CTL_HEAL_LAST_TS.clear()

    def test_kmux_ctl_falls_back_to_newest_socket_when_symlink_dangling(self) -> None:
        with tempfile.TemporaryDirectory(prefix='km-', dir='/tmp') as tmp:
            ctl_dir = os.path.join(tmp, '.local', 'state', 'kitty-mux', 'ctl')
            os.makedirs(ctl_dir, mode=0o700)
            old_sock = os.path.join(ctl_dir, 'kmux-ctl-1-old.sock')
            new_sock = os.path.join(ctl_dir, 'kmux-ctl-1-new.sock')
            non_sock = os.path.join(ctl_dir, 'kmux-ctl-1-regular.sock')
            with open(non_sock, 'w', encoding='utf-8') as f:
                f.write('not a socket')

            s1 = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s2 = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                s1.bind(old_sock)
                s1.listen(1)
                s2.bind(new_sock)
                s2.listen(1)
                os.utime(old_sock, (1000, 1000))
                os.utime(new_sock, (2000, 2000))
                # Dangling primary symlink
                os.symlink(os.path.join(ctl_dir, 'kmux-ctl-1-deleted.sock'), os.path.join(ctl_dir, 'kmux-ctl.sock'))

                env = {
                    'HOME': tmp,
                    'KMUX_CTL_SOCK': '',
                    'XDG_RUNTIME_DIR': os.path.join(tmp, 'empty-run'),
                    'KITTY_MUX_STATE_DIR': os.path.join(tmp, 'empty-state'),
                    'KITTY_PID': '',
                    'KITTY_LISTEN_ON': '',
                }
                with mock.patch.dict(os.environ, env):
                    cands = kmux_ctl._candidate_ctl_socks()
                self.assertEqual(cands, [new_sock, old_sock])
            finally:
                s1.close()
                s2.close()

    def test_metrics_probe_parses_ctl_sock_and_passes_sh_syntax(self) -> None:
        probe = telemetry._build_metrics_probe_cmd()
        syn = subprocess.run(['sh', '-n', '-c', probe], capture_output=True, text=True, check=False)
        self.assertEqual(syn.returncode, 0, msg=syn.stderr)

        m0 = telemetry._parse_host_metrics_output('devbox', 'LOAD 0.2\nNCPU 4\nMEM 20\nDISK 10\nCTL_SOCK 0\n')
        self.assertIsNotNone(m0)
        self.assertFalse(m0['ctl_sock_ok'])

        m1 = telemetry._parse_host_metrics_output('devbox', 'LOAD 0.2\nNCPU 4\nMEM 20\nDISK 10\nCTL_SOCK 1\n')
        self.assertIsNotNone(m1)
        self.assertTrue(m1['ctl_sock_ok'])

    def test_maybe_heal_remote_ctl_sock_forwards_links_and_enforces_cooldown(self) -> None:
        with tempfile.TemporaryDirectory(prefix='km-', dir='/tmp') as tmp:
            host = 'devbox.internal.example'
            local_sock = os.path.join(tmp, f'kmux-ctl-{os.getpid()}-{paths.safe_host_slug(host)}.sock')
            with open(local_sock, 'w', encoding='utf-8') as f:
                f.write('')
            stamp = os.path.join(tmp, f'ctl-dir-{paths.safe_host_slug(host)}.ok')
            with open(stamp, 'w', encoding='utf-8') as f:
                f.write('/home/alice/.local/state/kitty-mux/ctl\n')

            ok_res = types.SimpleNamespace(returncode=0, stdout='', stderr='')
            with (
                mock.patch.dict(os.environ, {'KITTY_MUX_STATE_DIR': tmp}),
                mock.patch.object(telemetry, 'is_control_master_alive', return_value=True),
                mock.patch.object(telemetry.subprocess, 'run', return_value=ok_res) as mock_run,
            ):
                self.assertTrue(telemetry._maybe_heal_remote_ctl_sock(host, now=1.0))
                self.assertEqual(mock_run.call_count, 2)
                fwd_argv = mock_run.call_args_list[0][0][0]
                self.assertIn('-O', fwd_argv)
                self.assertIn('forward', fwd_argv)
                self.assertIn('-R', fwd_argv)
                r_spec = fwd_argv[fwd_argv.index('-R') + 1]
                self.assertTrue(r_spec.startswith('/home/alice/.local/state/kitty-mux/ctl/kmux-ctl-'))
                self.assertTrue(r_spec.endswith(f':{local_sock}'))

                lnk_argv = mock_run.call_args_list[1][0][0]
                self.assertIn('ControlMaster=no', lnk_argv)

                # Within cooldown window -> skipped without calling ssh again
                self.assertFalse(telemetry._maybe_heal_remote_ctl_sock(host, now=10.0))
                self.assertEqual(mock_run.call_count, 2)

                # Past cooldown window -> allowed again
                self.assertTrue(telemetry._maybe_heal_remote_ctl_sock(host, now=20.0))
                self.assertEqual(mock_run.call_count, 4)

    def test_cleanup_prefers_newest_ping_live_socket_over_half_open_lex_greater_zombie(self) -> None:
        with tempfile.TemporaryDirectory(prefix='km-', dir='/tmp') as tmp:
            ctl_dir = os.path.join(tmp, 'ctl')
            os.makedirs(ctl_dir, mode=0o700)

            own_sock = os.path.join(ctl_dir, 'kmux-ctl-1-own.sock')
            # Lexicographically earlier ('aaa'), newer mtime, actually replies to ping
            live_sock = os.path.join(ctl_dir, 'kmux-ctl-1-aaa.sock')
            # Lexicographically later ('zzz'), older mtime, accepts connect() but hangs forever (half-open)
            zombie_sock = os.path.join(ctl_dir, 'kmux-ctl-1-zzz.sock')

            srv_own = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv_live = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv_zombie = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            stop_evt = threading.Event()
            try:
                srv_own.bind(own_sock)
                srv_own.listen(2)
                srv_live.bind(live_sock)
                srv_live.listen(4)
                srv_live.settimeout(0.1)
                srv_zombie.bind(zombie_sock)
                srv_zombie.listen(4)
                os.utime(zombie_sock, (1000, 1000))
                os.utime(live_sock, (2000, 2000))

                def _serve() -> None:
                    while not stop_evt.is_set():
                        try:
                            conn, _ = srv_live.accept()
                        except OSError:
                            continue
                        try:
                            conn.settimeout(0.2)
                            conn.recv(512)
                            conn.sendall(b'{"ok":true,"host":"devbox"}\n')
                        except OSError:
                            pass
                        finally:
                            conn.close()

                thr = threading.Thread(target=_serve, daemon=True)
                thr.start()

                ctl_link = os.path.join(ctl_dir, 'kmux-ctl.sock')
                # Pre-point symlink to the half-open zombie socket to verify auto-relink too
                os.symlink(zombie_sock, ctl_link)

                snippet = _extract_cleanup_snippet(ctl_dir)
                script = (
                    f'CTL_DIR={shlex.quote(ctl_dir)}; '
                    f'HOME_CTL_DIR={shlex.quote(ctl_dir)}; '
                    'RUN_DIR=/nonexistent; '
                    f'CTL_SOCK_ABS={shlex.quote(own_sock)}; '
                    f'{snippet} '
                    'exit 0'
                )
                subprocess.run(['sh', '-c', script], check=False)

                self.assertFalse(os.path.exists(own_sock))
                # Half-open zombie is never blindly unlinked, but symlink heals to live_sock!
                self.assertTrue(os.path.exists(zombie_sock))
                self.assertTrue(os.path.exists(live_sock))
                self.assertEqual(os.readlink(ctl_link), live_sock)
            finally:
                stop_evt.set()
                srv_own.close()
                srv_live.close()
                srv_zombie.close()

    def test_kmux_ctl_rpc_failover_on_half_open_timeout_only_for_idempotent_ops(self) -> None:
        with tempfile.TemporaryDirectory(prefix='km-', dir='/tmp') as tmp:
            ctl_dir = os.path.join(tmp, '.local', 'state', 'kitty-mux', 'ctl')
            os.makedirs(ctl_dir, mode=0o700)
            zombie_sock = os.path.join(ctl_dir, 'kmux-ctl-1-zombie.sock')
            live_sock = os.path.join(ctl_dir, 'kmux-ctl-1-live.sock')

            srv_zombie = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv_live = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            stop_evt = threading.Event()
            try:
                srv_zombie.bind(zombie_sock)
                srv_zombie.listen(4)
                srv_live.bind(live_sock)
                srv_live.listen(4)
                srv_live.settimeout(0.1)
                os.utime(zombie_sock, (1000, 1000))
                os.utime(live_sock, (2000, 2000))
                # Primary symlink points to the half-open zombie socket
                os.symlink(zombie_sock, os.path.join(ctl_dir, 'kmux-ctl.sock'))

                def _serve() -> None:
                    while not stop_evt.is_set():
                        try:
                            conn, _ = srv_live.accept()
                        except OSError:
                            continue
                        try:
                            conn.settimeout(0.2)
                            conn.recv(1024)
                            conn.sendall(b'{"ok":true,"host":"devbox"}\n')
                        except OSError:
                            pass
                        finally:
                            conn.close()

                threading.Thread(target=_serve, daemon=True).start()

                env = {
                    'HOME': tmp,
                    'KMUX_CTL_SOCK': '',
                    'XDG_RUNTIME_DIR': os.path.join(tmp, 'no-run'),
                    'KITTY_MUX_STATE_DIR': os.path.join(tmp, 'no-state'),
                    'KITTY_PID': '',
                    'KITTY_LISTEN_ON': '',
                }
                with mock.patch.dict(os.environ, env):
                    # Idempotent ping/set_var fails over from half-open zombie to live_sock
                    res_ping = kmux_ctl._rpc_call({'op': 'ping'}, timeout=0.25)
                    self.assertTrue(res_ping.get('ok'), res_ping)
                    res_sv = kmux_ctl._rpc_call({'op': 'set_var', 'key': 'pin_badge', 'value': ''}, timeout=0.25)
                    self.assertTrue(res_sv.get('ok'), res_sv)
                    # Non-idempotent new_tab does NOT retry after post-send timeout (D-4)
                    res_nt = kmux_ctl._rpc_call({'op': 'new_tab'}, timeout=0.2)
                    self.assertFalse(res_nt.get('ok'), res_nt)
            finally:
                stop_evt.set()
                srv_zombie.close()
                srv_live.close()


if __name__ == '__main__':
    unittest.main()
