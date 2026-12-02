"""Unit tests for generic detached-FUSE `/proc/<pid>/cwd` mountpoint recovery."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest

_TESTS_DIR = os.path.dirname(os.path.realpath(__file__))
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)
import _bootstrap  # noqa: E402,F401

from kitty_mux import kmux_ctl
from kitty_mux import kmux_tree
from kitty_mux import remote_context
from kitty_mux import telemetry


class DetachedFuseCwdTests(unittest.TestCase):
    def test_read_fuse_mountpoints_filters_non_fuse_and_unescapes(self) -> None:
        with tempfile.NamedTemporaryFile('w', encoding='utf-8', delete=False) as tf:
            tf.write(
                '/dev/sda1 / ext4 rw 0 0\n'
                'fusectl /sys/fs/fuse/connections fusectl rw 0 0\n'
                'nfsserver:/export /mnt/nfs nfs4 rw 0 0\n'
                'myfs /srv/trees fuse.myfs rw,nosuid 0 0\n'
                'plain /mnt/my\\040mount fuse rw 0 0\n'
                'rootfuse / fuse.root rw 0 0\n'
            )
            mounts_path = tf.name
        try:
            expected = ('/srv/trees', '/mnt/my mount')
            self.assertEqual(remote_context.read_fuse_mountpoints(mounts_path), expected)
            self.assertEqual(kmux_ctl._read_fuse_mountpoints(mounts_path), expected)
        finally:
            os.unlink(mounts_path)

    def test_resolve_detached_fuse_cwd_reprefixes_only_missing_non_deleted_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mount_root = os.path.join(tmp, 'srv', 'trees')
            target = os.path.join(mount_root, 'ws', 'alice', 'feat1', 'repo')
            existing = os.path.join(tmp, 'real', 'dir')
            os.makedirs(target)
            os.makedirs(existing)

            # Detached mount-relative path is recovered via FUSE mountpoint prefix.
            self.assertEqual(
                remote_context.resolve_detached_fuse_cwd('/ws/alice/feat1/repo', fuse_mounts=(mount_root,)),
                target,
            )
            # Existing directories are never altered.
            self.assertEqual(
                remote_context.resolve_detached_fuse_cwd(existing, fuse_mounts=(mount_root,)),
                existing,
            )
            # Deleted directories stay untouched.
            deleted = '/ws/alice/feat1/repo (deleted)'
            self.assertEqual(
                remote_context.resolve_detached_fuse_cwd(deleted, fuse_mounts=(mount_root,)),
                deleted,
            )
            # Unmatched nonexistent paths stay untouched.
            missing = '/does/not/exist/anywhere'
            self.assertEqual(
                remote_context.resolve_detached_fuse_cwd(missing, fuse_mounts=(mount_root,)),
                missing,
            )

    def test_remote_fix_detached_cwd_sh_recovers_path_and_has_no_single_quotes(self) -> None:
        self.assertNotIn("'", remote_context.REMOTE_FIX_DETACHED_CWD_SH)
        with tempfile.TemporaryDirectory() as tmp:
            mount_root = os.path.join(tmp, 'mnt', 'my fuse')
            rel = '/ws/bob/alpha/repo'
            full = f'{mount_root}{rel}'
            existing = os.path.join(tmp, 'already_here')
            os.makedirs(full)
            os.makedirs(existing)

            mounts_file = os.path.join(tmp, 'mounts')
            escaped_mp = mount_root.replace(' ', '\\040')
            with open(mounts_file, 'w', encoding='utf-8') as f:
                f.write(
                    'fusectl /sys/fs/fuse/connections fusectl rw 0 0\n'
                    f'myfs {escaped_mp} fuse.myfs rw 0 0\n'
                )

            script = (
                remote_context.REMOTE_FIX_DETACHED_CWD_SH
                + f'_fix_cwd "{rel}"; printf "A=%s\\n" "$_rcwd"; '
                + f'_fix_cwd "{existing}"; printf "B=%s\\n" "$_rcwd"; '
                + f'_fix_cwd "{rel} (deleted)"; printf "C=%s\\n" "$_rcwd"; '
                + '_fix_cwd "/no/such/path"; printf "D=%s\\n" "$_rcwd"'
            )
            env = dict(os.environ, KMUX_PROC_MOUNTS=mounts_file)
            res = subprocess.run(['sh', '-c', script], env=env, capture_output=True, text=True, check=True)
            lines = dict(line.split('=', 1) for line in res.stdout.splitlines() if '=' in line)
            self.assertEqual(lines['A'], full)
            self.assertEqual(lines['B'], existing)
            self.assertEqual(lines['C'], f'{rel} (deleted)')
            self.assertEqual(lines['D'], '/no/such/path')

    def test_remote_probe_commands_pass_sh_syntax_check(self) -> None:
        for cmd in (telemetry._build_metrics_probe_cmd(), kmux_tree._REMOTE_CWD_PROBE_CMD):
            res = subprocess.run(['sh', '-n', '-c', cmd], capture_output=True, text=True, check=False)
            self.assertEqual(res.returncode, 0, msg=res.stderr)


if __name__ == '__main__':
    unittest.main()
