"""Tests for manifest validation, pruning, and injection-proof Kitty session building (P0-1)."""

from __future__ import annotations

import os
import sys
import unittest

_REPO_PARENT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
if _REPO_PARENT not in sys.path:
    sys.path.insert(0, _REPO_PARENT)

from kitty_mux import manifest


def _sample_ws(**overrides: object) -> dict:
    ws = manifest.make_initial_workspace('dev', 'mac-1-abcd', 'mac', ws_id='abc123', initial_cwd='/home/user/proj')
    ws.update(overrides)
    return ws


class TestManifestValidation(unittest.TestCase):
    def test_valid_manifest_builds_safe_session_text(self) -> None:
        ws = _sample_ws()
        ws['tabs'][0]['title'] = 'editor'
        nonces: list[str] = []

        def _nf(sess: str) -> str:
            tok = f'nonce_{sess}'
            nonces.append(tok)
            return tok

        text = manifest.build_kitty_session_text('devbox', ws, client_id='mac-1-abcd', nonce_factory=_nf)
        self.assertIn('new_tab editor\n', text)
        self.assertIn('layout splits:split_axis=vertical\n', text)
        self.assertIn('--env=KMUX_CTL_NONCE=nonce_kmux_abc123_p1', text)
        self.assertIn('-- devbox', text)
        self.assertEqual(nonces, ['nonce_kmux_abc123_p1'])

    def test_p0_1_rejects_newline_injection_in_title(self) -> None:
        ws = _sample_ws()
        ws['tabs'][0]['title'] = 'safe\nlaunch sh -c "touch /tmp/pwned"'
        with self.assertRaises(manifest.ManifestValidationError):
            manifest.validate_manifest(ws)
        with self.assertRaises(manifest.ManifestValidationError):
            manifest.build_kitty_session_text('devbox', ws)

    def test_p0_1_rejects_injection_in_layout_name(self) -> None:
        ws = _sample_ws()
        ws['tabs'][0]['layout_name'] = 'stack\nlaunch sh -c id'
        with self.assertRaises(manifest.ManifestValidationError):
            manifest.validate_manifest(ws)

    def test_p0_1_rejects_disallowed_layout_name(self) -> None:
        ws = _sample_ws()
        ws['tabs'][0]['layout_name'] = 'splits; evil'
        with self.assertRaises(manifest.ManifestValidationError):
            manifest.validate_manifest(ws)

    def test_p0_1_rejects_control_chars_in_cwd_pin_owner_name_cmd(self) -> None:
        for field in ('name', 'owner_host', 'owner_client_id'):
            ws = _sample_ws(**{field: 'ok\nlaunch bad'})
            with self.assertRaises(manifest.ManifestValidationError, msg=field):
                manifest.validate_manifest(ws)

        for pfield in ('cwd', 'pin_icon', 'cmd', 'prefill_cmd'):
            ws = _sample_ws()
            ws['tabs'][0]['panes'][0][pfield] = 'x\r\nlaunch bad'
            with self.assertRaises(manifest.ManifestValidationError, msg=pfield):
                manifest.validate_manifest(ws)

    def test_rejects_invalid_ws_id_and_session_names(self) -> None:
        ws = _sample_ws(id='../escape')
        with self.assertRaises(manifest.ManifestValidationError):
            manifest.validate_manifest(ws)

        ws2 = _sample_ws()
        ws2['tabs'][0]['panes'][0]['shpool_session'] = '-leading-dash'
        with self.assertRaises(manifest.ManifestValidationError):
            manifest.validate_manifest(ws2)

    def test_rejects_bool_and_duplicate_pane_ids(self) -> None:
        ws = _sample_ws()
        ws['tabs'][0]['panes'][0]['id'] = True
        with self.assertRaises(manifest.ManifestValidationError):
            manifest.validate_manifest(ws)

        ws2 = _sample_ws()
        ws2['tabs'][0]['panes'].append({'id': 1, 'shpool_session': 'kmux_abc123_p2', 'cwd': ''})
        with self.assertRaises(manifest.ManifestValidationError):
            manifest.validate_manifest(ws2)

    def test_build_kitty_session_text_rejects_invalid_host(self) -> None:
        ws = _sample_ws()
        with self.assertRaises(ValueError):
            manifest.build_kitty_session_text('-oProxyCommand=evil', ws)

    def test_reattach_session_text_sanitizes_display_fields_and_emits_nonce(self) -> None:
        raw = manifest.build_reattach_session_text(
            host='devbox',
            ws_id='abc123',
            ws_name='work\nlaunch sh -c evil',
            new_owner_host='other\r\nhost',
            os_wid=7,
            nonce='deadbeef01234567deadbeef01234567',
        )
        lines = raw.strip().splitlines()
        self.assertEqual(len(lines), 3)
        self.assertTrue(lines[0].startswith('new_tab '))
        self.assertNotIn('\nlaunch sh', raw)
        self.assertIn('--env=KMUX_CTL_NONCE=deadbeef01234567deadbeef01234567', lines[1])
        self.assertEqual(lines[2], 'focus')

    def test_prune_dead_panes_preserves_live_splits_and_handles_reboot(self) -> None:
        ws = _sample_ws()
        ws['tabs'][0]['panes'] = [
            {'id': 1, 'shpool_session': 'kmux_abc123_p1', 'cwd': '/a'},
            {'id': 2, 'shpool_session': 'kmux_abc123_p2', 'cwd': '/b'},
            {'id': 3, 'shpool_session': 'kmux_abc123_p3', 'cwd': '/c'},
        ]
        ws['tabs'][0]['layout_state']['pairs'] = {
            'horizontal': True,
            'one': 1,
            'two': {'horizontal': False, 'one': 2, 'two': 3},
        }
        pruned = manifest.prune_dead_panes(ws, {'kmux_abc123_p1', 'kmux_abc123_p3'})
        self.assertFalse(pruned.get('_resurrecting'))
        self.assertEqual([p['id'] for p in pruned['tabs'][0]['panes']], [1, 3])
        self.assertEqual(pruned['tabs'][0]['layout_state']['pairs'], {'horizontal': True, 'one': 1, 'two': 3})

        # Zero live sessions => reboot resurrection keeps saved tabs and sets _resurrecting=True
        resurrect = manifest.prune_dead_panes(ws, set())
        self.assertTrue(resurrect.get('_resurrecting'))
        self.assertEqual(len(resurrect['tabs'][0]['panes']), 3)


if __name__ == '__main__':
    unittest.main()
