"""Hermetic unit tests for prebuilt kmux-relay release installation and GitHub workflows."""

from __future__ import annotations

import hashlib
import io
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import urllib.error

_TESTS_DIR = os.path.dirname(os.path.realpath(__file__))
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)
import _bootstrap  # noqa: E402

REPO_DIR = _bootstrap.ensure_local_kitty_mux()

from kitty_mux import kmux  # noqa: E402


class TestKmuxRelayReleaseHelpers(unittest.TestCase):
    def test_kmux_relay_version_reads_repo_cargo_toml(self) -> None:
        relay_dir = os.path.join(REPO_DIR, 'native', 'kmux-relay')
        ver = kmux._kmux_relay_version(relay_dir)
        self.assertRegex(ver, r'^\d+\.\d+\.\d+')

    def test_kmux_relay_version_ignores_dependency_version(self) -> None:
        with tempfile.TemporaryDirectory(prefix='kmux-cargo-') as td:
            with open(os.path.join(td, 'Cargo.toml'), 'w', encoding='utf-8') as f:
                f.write(
                    '[dependencies]\n'
                    'foo = "9.9.9"\n'
                    'version = "8.8.8"\n'
                    '\n'
                    '[package]\n'
                    'name = "kmux-relay"\n'
                    '# version = "0.0.1"\n'
                    'version = "1.2.3"\n'
                )
            self.assertEqual(kmux._kmux_relay_version(td), '1.2.3')

    def test_asset_name_platform_mapping(self) -> None:
        self.assertEqual(kmux._kmux_relay_asset_name('Linux', 'x86_64'), 'kmux-relay-linux-x86_64')
        self.assertEqual(kmux._kmux_relay_asset_name('Linux', 'amd64'), 'kmux-relay-linux-x86_64')
        self.assertEqual(kmux._kmux_relay_asset_name('Linux', 'aarch64'), 'kmux-relay-linux-aarch64')
        self.assertEqual(kmux._kmux_relay_asset_name('linux', 'arm64'), 'kmux-relay-linux-aarch64')
        self.assertEqual(kmux._kmux_relay_asset_name('Darwin', 'arm64'), '')
        self.assertEqual(kmux._kmux_relay_asset_name('Linux', 'riscv64'), '')

    def test_parse_sha256sums(self) -> None:
        h1 = 'a' * 64
        h2 = 'B' * 64
        text = (
            '# checksums\n'
            f'{h1}  kmux-relay-linux-x86_64\n'
            f'{h2} *./dist/kmux-relay-linux-aarch64\n'
            'deadbeef  kmux-relay-linux-invalid\n'
            'not-a-valid-line\n'
        )
        parsed = kmux._parse_sha256sums(text)
        self.assertEqual(
            parsed,
            {
                'kmux-relay-linux-x86_64': h1,
                'kmux-relay-linux-aarch64': h2.lower(),
            },
        )

    def test_release_base_urls_default_and_override(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(kmux._KMUX_RELAY_RELEASE_BASE_ENV, None)
            self.assertEqual(
                kmux._release_base_urls('0.2.0'),
                [f'https://github.com/{kmux.KMUX_RELAY_GITHUB_REPO}/releases/download/kmux-relay-v0.2.0'],
            )
            self.assertEqual(
                kmux._release_base_urls(''),
                [f'https://github.com/{kmux.KMUX_RELAY_GITHUB_REPO}/releases/latest/download'],
            )
        with mock.patch.dict(
            os.environ,
            {kmux._KMUX_RELAY_RELEASE_BASE_ENV: 'https://mirror.example.com/releases/'},
            clear=False,
        ):
            self.assertEqual(
                kmux._release_base_urls('0.2.0'),
                ['https://mirror.example.com/releases'],
            )


class TestDownloadAndInstallPrebuiltRelay(unittest.TestCase):
    def _make_release_dir(self, td: str, assets: dict[str, bytes], *, corrupt_sum: bool = False) -> str:
        lines: list[str] = []
        for name, raw in assets.items():
            with open(os.path.join(td, name), 'wb') as f:
                f.write(raw)
            digest = hashlib.sha256(raw).hexdigest()
            if corrupt_sum:
                digest = ('0' if digest[0] != '0' else '1') + digest[1:]
            lines.append(f'{digest}  {name}')
        with open(os.path.join(td, 'SHA256SUMS.txt'), 'w', encoding='utf-8') as f:
            f.write('\n'.join(lines) + '\n')
        return pathlib.Path(td).as_uri()

    def test_download_prebuilt_verifies_sha256_ok(self) -> None:
        fake_bin = b'\x7fELFfake-static-kmux-relay-x86_64'
        with tempfile.TemporaryDirectory(prefix='kmux-rel-') as td:
            base_url = self._make_release_dir(td, {'kmux-relay-linux-x86_64': fake_bin})
            with mock.patch.dict(os.environ, {kmux._KMUX_RELAY_RELEASE_BASE_ENV: base_url}, clear=False):
                data, asset, detail = kmux._download_prebuilt_kmux_relay('Linux', 'x86_64', '0.2.0')
        self.assertEqual(data, fake_bin)
        self.assertEqual(asset, 'kmux-relay-linux-x86_64')
        self.assertTrue(detail.endswith('/kmux-relay-linux-x86_64'))

    def test_download_prebuilt_fails_closed_on_sha256_mismatch(self) -> None:
        fake_bin = b'\x7fELFtampered-binary'
        with tempfile.TemporaryDirectory(prefix='kmux-rel-') as td:
            base_url = self._make_release_dir(td, {'kmux-relay-linux-aarch64': fake_bin}, corrupt_sum=True)
            with mock.patch.dict(os.environ, {kmux._KMUX_RELAY_RELEASE_BASE_ENV: base_url}, clear=False):
                data, asset, detail = kmux._download_prebuilt_kmux_relay('Linux', 'aarch64', '0.2.0')
        self.assertIsNone(data)
        self.assertEqual(asset, 'kmux-relay-linux-aarch64')
        self.assertIn('SHA-256 mismatch', detail)

    def test_download_prebuilt_fails_closed_when_asset_missing_from_sums(self) -> None:
        with tempfile.TemporaryDirectory(prefix='kmux-rel-') as td:
            base_url = self._make_release_dir(td, {'kmux-relay-linux-x86_64': b'\x7fELFonly-x86'})
            with mock.patch.dict(os.environ, {kmux._KMUX_RELAY_RELEASE_BASE_ENV: base_url}, clear=False):
                data, asset, detail = kmux._download_prebuilt_kmux_relay('Linux', 'aarch64', '0.2.0')
        self.assertIsNone(data)
        self.assertEqual(asset, 'kmux-relay-linux-aarch64')
        self.assertIn('not listed', detail)

    def test_download_prebuilt_handles_http_404(self) -> None:
        err = urllib.error.HTTPError('https://example.com/SHA256SUMS.txt', 404, 'Not Found', {}, None)
        with mock.patch.object(kmux, '_fetch_url_bytes', side_effect=err):
            data, asset, detail = kmux._download_prebuilt_kmux_relay('Linux', 'x86_64', '0.2.0')
        self.assertIsNone(data)
        self.assertEqual(asset, 'kmux-relay-linux-x86_64')
        self.assertIn('HTTP 404', detail)

    def test_download_prebuilt_skips_unsupported_platform_without_network(self) -> None:
        with mock.patch.object(kmux, '_fetch_url_bytes') as m_fetch:
            data, asset, detail = kmux._download_prebuilt_kmux_relay('Darwin', 'arm64', '0.2.0')
        self.assertIsNone(data)
        self.assertEqual(asset, '')
        self.assertIn('no prebuilt release', detail)
        m_fetch.assert_not_called()

    def test_cmd_install_mux_prefers_prebuilt_and_streams_over_ssh(self) -> None:
        fake_bin = b'\x7fELFverified-static-binary'
        ssh_calls: list[tuple[list[str], bytes | None]] = []

        def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
            ssh_calls.append((cmd, kwargs.get('input')))  # type: ignore[arg-type]
            return subprocess.CompletedProcess(cmd, 0, b'kmux-relay 0.2.0 (proto 2)\n', b'')

        with tempfile.TemporaryDirectory(prefix='kmux-rel-') as td:
            base_url = self._make_release_dir(td, {'kmux-relay-linux-aarch64': fake_bin})
            stdout_buf = io.StringIO()
            with mock.patch.dict(os.environ, {kmux._KMUX_RELAY_RELEASE_BASE_ENV: base_url}, clear=False), \
                 mock.patch.object(kmux, '_probe_remote_platform', return_value=('Linux', 'aarch64', '')), \
                 mock.patch.object(kmux.subprocess, 'run', side_effect=fake_run), \
                 mock.patch.object(kmux, '_install_kmux_relay_from_source') as m_src, \
                 mock.patch.object(sys, 'stdout', stdout_buf):
                kmux.cmd_install_mux('devbox')

        m_src.assert_not_called()
        self.assertEqual(len(ssh_calls), 1)
        cmd, stdin_bytes = ssh_calls[0]
        self.assertEqual(stdin_bytes, fake_bin)
        self.assertIn('devbox', cmd)
        self.assertIn('kmux-relay', ' '.join(cmd))
        self.assertIn('Installed prebuilt kmux-relay (kmux-relay-linux-aarch64) on devbox', stdout_buf.getvalue())
        self.assertIn('kmux-relay 0.2.0 (proto 2)', stdout_buf.getvalue())

    def test_cmd_install_mux_falls_back_to_source_when_prebuilt_unavailable(self) -> None:
        stderr_buf = io.StringIO()
        with mock.patch.object(kmux, '_probe_remote_platform', return_value=('Linux', 'x86_64', '')), \
             mock.patch.object(kmux, '_download_prebuilt_kmux_relay', return_value=(None, 'kmux-relay-linux-x86_64', 'HTTP 404')), \
             mock.patch.object(kmux, '_install_kmux_relay_from_source') as m_src, \
             mock.patch.object(sys, 'stderr', stderr_buf):
            kmux.cmd_install_mux('devbox')

        m_src.assert_called_once()
        self.assertIn('falling back to remote cargo build', stderr_buf.getvalue())

    def test_cmd_install_mux_from_source_skips_probe_and_download(self) -> None:
        with mock.patch.object(kmux, '_probe_remote_platform') as m_probe, \
             mock.patch.object(kmux, '_download_prebuilt_kmux_relay') as m_dl, \
             mock.patch.object(kmux, '_install_kmux_relay_from_source') as m_src:
            kmux.cmd_install_mux('devbox', from_source=True)

        m_probe.assert_not_called()
        m_dl.assert_not_called()
        m_src.assert_called_once()

    def test_cmd_install_mux_fails_fast_when_ssh_probe_fails(self) -> None:
        stderr_buf = io.StringIO()
        with mock.patch.object(kmux, '_probe_remote_platform', return_value=('', '', 'Connection timed out')), \
             mock.patch.object(kmux, '_install_kmux_relay_from_source') as m_src, \
             mock.patch.object(sys, 'stderr', stderr_buf):
            with self.assertRaises(SystemExit) as cm:
                kmux.cmd_install_mux('devbox')

        self.assertEqual(cm.exception.code, 1)
        m_src.assert_not_called()
        self.assertIn('Connection timed out', stderr_buf.getvalue())

    def test_cmd_install_mux_local_host_noops(self) -> None:
        stdout_buf = io.StringIO()
        with mock.patch.object(kmux, '_probe_remote_platform') as m_probe, \
             mock.patch.object(sys, 'stdout', stdout_buf):
            kmux.cmd_install_mux('local')
        m_probe.assert_not_called()
        self.assertIn('local zmx', stdout_buf.getvalue())

    def test_cli_parses_install_mux_from_source_flag(self) -> None:
        with mock.patch.object(sys, 'argv', ['kmux-ui', 'devbox', 'install-mux', '--from-source']), \
             mock.patch.object(kmux, 'cmd_install_mux') as m_inst:
            kmux.main()
        m_inst.assert_called_once_with('devbox', from_source=True)

        with mock.patch.object(sys, 'argv', ['kmux-ui', 'devbox', 'install-mux']), \
             mock.patch.object(kmux, 'cmd_install_mux') as m_inst:
            kmux.main()
        m_inst.assert_called_once_with('devbox', from_source=False)


class TestGitHubWorkflowFiles(unittest.TestCase):
    def test_release_workflow_covers_static_musl_targets_and_checksums(self) -> None:
        wf_path = os.path.join(REPO_DIR, '.github', 'workflows', 'release-kmux-relay.yml')
        self.assertTrue(os.path.isfile(wf_path))
        with open(wf_path, encoding='utf-8') as f:
            txt = f.read()
        self.assertIn('kmux-relay-v*', txt)
        self.assertIn('workflow_dispatch', txt)
        self.assertIn('x86_64-unknown-linux-musl', txt)
        self.assertIn('aarch64-unknown-linux-musl', txt)
        self.assertIn('kmux-relay-linux-x86_64', txt)
        self.assertIn('kmux-relay-linux-aarch64', txt)
        self.assertIn('SHA256SUMS.txt', txt)
        self.assertIn('+crt-static', txt)
        self.assertNotIn('--locked', txt)

    def test_ci_workflow_runs_python_and_rust_tests(self) -> None:
        ci_path = os.path.join(REPO_DIR, '.github', 'workflows', 'ci.yml')
        self.assertTrue(os.path.isfile(ci_path))
        with open(ci_path, encoding='utf-8') as f:
            txt = f.read()
        self.assertIn('path: kitty_mux', txt)
        self.assertIn('unittest discover -s tests -t tests', txt)
        self.assertIn('cargo test', txt)


if __name__ == '__main__':
    unittest.main()
