"""Tests for manifest validation, pruning, programmatic Session specs, and writer->reader round-trips (P0-1 / B1-1)."""

from __future__ import annotations

import os
import sys
import types
import unittest

_TESTS_DIR = os.path.dirname(os.path.realpath(__file__))
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)
import _bootstrap  # noqa: E402,F401

from kitty_mux import manifest
from kitty_mux import mux
from kitty_mux import registry
from kitty_mux import state as mux_state


def _sample_ws(**overrides: object) -> dict:
    ws = manifest.make_initial_workspace('dev', 'mac-1-abcd', 'mac', ws_id='abc123', initial_cwd='/home/user/proj')
    ws.update(overrides)
    return ws


class TestManifestValidation(unittest.TestCase):
    def setUp(self) -> None:
        registry.reset_for_tests()

    def tearDown(self) -> None:
        registry.reset_for_tests()

    def test_valid_manifest_builds_list_argv_session_spec(self) -> None:
        ws = _sample_ws()
        ws['tabs'][0]['title'] = 'editor $SECRET_VAR'
        ws['tabs'][0]['panes'][0]['pin_icon'] = '$HOME'
        spec = manifest.build_kitty_session_spec('devbox', ws, client_id='mac-1-abcd')
        self.assertEqual(len(spec['tabs']), 1)
        self.assertEqual(spec['tabs'][0]['title'], 'editor $SECRET_VAR')
        argv = spec['tabs'][0]['windows'][0]['argv']
        self.assertIsInstance(argv, list)
        self.assertIn('--var=pin_icon=$HOME', argv)
        self.assertIn('--dir=/home/user/proj', argv)
        self.assertEqual(argv[-2:], ['--', 'devbox'])

    def test_b1_1a_strips_newline_and_unicode_line_separators_from_presentation_fields(self) -> None:
        ws = _sample_ws()
        ws['name'] = 'work\u2028launch sh -c pwn'
        ws['tabs'][0]['title'] = 'safe\nlaunch sh -c pwn\u2029extra'
        ws['tabs'][0]['panes'][0]['pin_icon'] = '📌\u2028bad'
        ws['tabs'][0]['panes'][0]['cwd'] = '/tmp/ok\nlaunch bad'
        ws['tabs'][0]['panes'][0]['cmd'] = 'nvim\tfoo.py\u2028bar'
        clean = manifest.validate_manifest(ws)
        self.assertFalse(manifest.has_control_chars(clean['name']))
        self.assertFalse(manifest.has_control_chars(clean['tabs'][0]['title']))
        self.assertFalse(manifest.has_control_chars(clean['tabs'][0]['panes'][0]['pin_icon']))
        self.assertFalse(manifest.has_control_chars(clean['tabs'][0]['panes'][0]['cwd']))
        self.assertFalse(manifest.has_control_chars(clean['tabs'][0]['panes'][0]['cmd']))
        self.assertIn('nvim foo.py', clean['tabs'][0]['panes'][0]['cmd'])

    def test_b1_1c_accepts_kitty_layout_options_and_defaults_disallowed_layouts(self) -> None:
        ws = _sample_ws()
        ws['tabs'][0]['layout_name'] = 'tall:bias=50;full_size=1'
        clean = manifest.validate_manifest(ws)
        self.assertEqual(clean['tabs'][0]['layout_name'], 'tall:bias=50;full_size=1')

        ws['tabs'][0]['layout_name'] = 'stack\nlaunch sh -c evil'
        clean2 = manifest.validate_manifest(ws)
        self.assertEqual(clean2['tabs'][0]['layout_name'], 'splits:split_axis=vertical')

    def test_b1_1c_tolerates_null_active_ids_long_titles_and_strips_unknown_layout_keys(self) -> None:
        ws = _sample_ws()
        ws['active_tab_idx'] = None
        ws['tabs'][0]['active_pane_id'] = None
        ws['tabs'][0]['title'] = 'A' * 500
        ws['tabs'][0]['layout_state']['evil_key'] = {'nested': True}
        ws['tabs'][0]['layout_state']['opts']['evil_opt'] = 'bad'
        clean = manifest.validate_manifest(ws)
        self.assertEqual(clean['active_tab_idx'], 0)
        self.assertEqual(clean['tabs'][0]['active_pane_id'], 1)
        self.assertEqual(len(clean['tabs'][0]['title']), 256)
        self.assertNotIn('evil_key', clean['tabs'][0]['layout_state'])
        self.assertNotIn('evil_opt', clean['tabs'][0]['layout_state']['opts'])

    def test_identity_fields_strictly_rejected(self) -> None:
        with self.assertRaises(manifest.ManifestValidationError):
            manifest.validate_manifest(_sample_ws(id='../escape'))

        ws2 = _sample_ws()
        ws2['tabs'][0]['panes'][0]['shpool_session'] = '-leading-dash'
        with self.assertRaises(manifest.ManifestValidationError):
            manifest.validate_manifest(ws2)

        ws3 = _sample_ws()
        ws3['tabs'][0]['panes'][0]['id'] = True
        with self.assertRaises(manifest.ManifestValidationError):
            manifest.validate_manifest(ws3)

        ws4 = _sample_ws()
        ws4['tabs'][0]['panes'].append({'id': 1, 'shpool_session': 'kmux_abc123_p2', 'cwd': ''})
        with self.assertRaises(manifest.ManifestValidationError):
            manifest.validate_manifest(ws4)

    def test_cwd_rejects_leading_dash_and_relative_paths(self) -> None:
        self.assertEqual(manifest.sanitize_cwd('-evil'), '')
        self.assertEqual(manifest.sanitize_cwd('relative/path'), '')
        self.assertEqual(manifest.sanitize_cwd('~/proj'), '')
        self.assertEqual(manifest.sanitize_cwd('/valid/path'), '/valid/path')

    def test_writer_to_reader_roundtrip_never_raises(self) -> None:
        # Simulate live TabManager with odd layout name, long title, and trusted pane
        registry.register_pane(10, host='devbox', session='kmux_w1_p1', ws_id='w1', ws_name='work')
        win = types.SimpleNamespace(
            id=10,
            os_window_id=1,
            created_in_session_name='devbox:w1',
            user_vars={'pin_icon': '★', 'remote_cwd': '/srv/app'},
            destroyed=False,
            child=None,
            cmdline=[],
            last_reported_cwd=None,
        )
        tab = types.SimpleNamespace(
            id=100,
            active_session_name='devbox:w1',
            created_in_session_name='devbox:w1',
            windows=[win],
            active_window=win,
            current_layout=types.SimpleNamespace(name='tall'),
            _current_layout_name='tall:bias=50;full_size=1',
            enabled_layouts=['splits:split_axis=vertical', 'tall:bias=50;full_size=1'],
            name='T' * 400 + '\twith\ntab',
        )
        tm = types.SimpleNamespace(os_window_id=1, tabs=[tab], active_tab=tab)
        ws_meta = {
            'host': 'devbox',
            'ws_id': 'w1',
            'ws_name': 'work',
            'session_name': 'devbox:w1',
            'client_id': 'mac-1-abcd',
            'owner_host': 'mac',
            'generation': 3,
            'next_pane_seq': 2,
        }
        serialized = mux.serialize_tab_manager_to_workspace(tm, ws_meta, mux_state)
        self.assertIsNotNone(serialized)
        revalidated = manifest.validate_manifest(serialized)
        self.assertEqual(revalidated['tabs'][0]['layout_name'], 'tall:bias=50;full_size=1')
        self.assertEqual(len(revalidated['tabs'][0]['title']), 256)
        self.assertFalse(manifest.has_control_chars(revalidated['tabs'][0]['title']))

    def test_sanitize_workspace_list_row_strips_escapes_and_preserves_helper_schema(self) -> None:
        row = manifest.sanitize_workspace_list_row({
            'id': 'abc123',
            'name': 'dev\x1b[31mred',
            'owner_host': 'mac\nfake',
            'tabs': [{'idx': 0, 'title': 'tab\x1b]0;pwn\x07', 'cwd': '/ok\n/bad', 'panes_count': 3}],
            'tabs_count': 1,
            'panes_count': 3,
            'live_panes': 2,
            'attached_panes': 1,
        })
        self.assertIsNotNone(row)
        self.assertNotIn('\x1b', row['name'])
        self.assertNotIn('\n', row['owner_host'])
        self.assertNotIn('\x1b', row['tabs'][0]['title'])
        self.assertNotIn('\n', row['tabs'][0]['cwd'])
        self.assertEqual(row['tabs'][0]['idx'], 0)
        self.assertEqual(row['tabs'][0]['panes_count'], 3)
        self.assertEqual(row['attached_panes'], 1)

    def test_reattach_session_spec_sanitizes_display_fields(self) -> None:
        spec = manifest.build_reattach_session_spec(
            host='devbox',
            ws_id='abc123',
            ws_name='work\u2028launch sh -c evil',
            new_owner_host='other\r\nhost',
            os_wid=7,
        )
        self.assertFalse(manifest.has_control_chars(spec['ws_name']))
        self.assertFalse(manifest.has_control_chars(spec['owner_host']))
        self.assertIsInstance(spec['argv'], list)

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

        resurrect = manifest.prune_dead_panes(ws, set())
        self.assertTrue(resurrect.get('_resurrecting'))
        self.assertEqual(len(resurrect['tabs'][0]['panes']), 3)


if __name__ == '__main__':
    unittest.main()
