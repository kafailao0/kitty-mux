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

    def test_aux_pane_exec_cmd_roundtrip_and_security_boundary(self) -> None:
        from kitty_mux import remote_context, ssh

        # Reserved aux vars must NOT be writable via kmux-ctl set-var, yet MUST NOT be
        # stripped by sanitize_reserved_user_var when set via kitty launch `--var=...`.
        self.assertFalse(registry.is_ctl_writable_var('kmux_aux_pane'))
        self.assertFalse(registry.is_ctl_writable_var('kmux_aux_role'))
        w_launch = types.SimpleNamespace(
            id=999,
            destroyed=False,
            child=None,
            user_vars={'kmux_aux_pane': '1', 'kmux_aux_role': 'drawer_top'},
        )
        registry.sanitize_reserved_user_var(w_launch, 'kmux_aux_pane')
        registry.sanitize_reserved_user_var(w_launch, 'kmux_aux_role')
        self.assertEqual(w_launch.user_vars.get('kmux_aux_pane'), '1')
        self.assertEqual(w_launch.user_vars.get('kmux_aux_role'), 'drawer_top')
        self.assertTrue(registry.is_aux_window(w_launch))

        # Register a regular pane + a trusted aux pane (with exec_cmd/title)
        registry.register_pane(10, host='devbox', session='kmux_w1_p1', ws_id='w1', ws_name='work')
        registry.register_pane(
            11,
            host='devbox',
            session='kmux_w1_p2',
            ws_id='w1',
            ws_name='work',
            aux=True,
            aux_role='drawer_top',
            exec_cmd='exec "$HOME/.local/bin/my-drawer" "$PWD"',
            pane_title='my-drawer',
        )
        # Untrusted user_vars on regular pane must NEVER inject aux/exec_cmd
        w_main = types.SimpleNamespace(
            id=10,
            os_window_id=1,
            created_in_session_name='devbox:w1',
            user_vars={'remote_cwd': '/srv/app', 'kmux_aux_pane': '1', 'kmux_aux_role': 'spoofed'},
            destroyed=False,
            child=None,
            cmdline=[],
            last_reported_cwd=None,
        )
        w_aux = types.SimpleNamespace(
            id=11,
            os_window_id=1,
            created_in_session_name='devbox:w1',
            user_vars={'remote_cwd': '/srv/app', 'kmux_aux_pane': '1', 'kmux_aux_role': 'drawer_top'},
            destroyed=False,
            child=None,
            cmdline=[],
            last_reported_cwd=None,
        )
        tab = types.SimpleNamespace(
            id=100,
            active_session_name='devbox:w1',
            created_in_session_name='devbox:w1',
            windows=[w_main, w_aux],
            active_window=w_main,
            current_layout=types.SimpleNamespace(name='splits'),
            _current_layout_name='splits:split_axis=vertical',
            enabled_layouts=['splits:split_axis=vertical', 'stack'],
            name='',
        )
        tm = types.SimpleNamespace(os_window_id=1, tabs=[tab], active_tab=tab)
        ws_meta = {
            'host': 'devbox',
            'ws_id': 'w1',
            'ws_name': 'work',
            'session_name': 'devbox:w1',
            'client_id': 'mac-1-abcd',
            'owner_host': 'mac',
            'generation': 1,
            'next_pane_seq': 3,
        }
        serialized = mux.serialize_tab_manager_to_workspace(tm, ws_meta, mux_state)
        self.assertIsNotNone(serialized)
        panes = serialized['tabs'][0]['panes']
        self.assertNotIn('aux', panes[0])
        self.assertNotIn('aux_role', panes[0])
        self.assertNotIn('exec_cmd', panes[0])
        self.assertTrue(panes[1]['aux'])
        self.assertEqual(panes[1]['aux_role'], 'drawer_top')
        self.assertEqual(panes[1]['title'], 'my-drawer')
        self.assertEqual(panes[1]['exec_cmd'], 'exec "$HOME/.local/bin/my-drawer" "$PWD"')

        # Session spec builder emits --title, --var=kmux_aux_pane=1, --var=kmux_aux_role=..., --exec-cmd=...
        spec = manifest.build_kitty_session_spec('devbox', serialized, client_id='mac-1-abcd')
        aux_argv = spec['tabs'][0]['windows'][1]['argv']
        self.assertIn('--title=my-drawer', aux_argv)
        self.assertIn('--var=kmux_aux_pane=1', aux_argv)
        self.assertIn('--var=kmux_aux_role=drawer_top', aux_argv)
        self.assertIn('--exec-cmd=exec "$HOME/.local/bin/my-drawer" "$PWD"', aux_argv)

        # remote_context parses --exec-cmd without mistaking it for host
        py_idx = aux_argv.index(manifest.PYTHON_BIN)
        parsed = remote_context.extract_identity_from_cmdline(aux_argv[py_idx:])
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed['host'], 'devbox')
        self.assertEqual(parsed['session'], 'kmux_w1_p2')
        self.assertEqual(parsed['exec_cmd'], 'exec "$HOME/.local/bin/my-drawer" "$PWD"')

        # register_tabs_panes restores aux/aux_role/exec_cmd/pane_title from ws_data
        registry.unregister_pane(11)
        w_aux_restored = types.SimpleNamespace(
            id=211,
            destroyed=False,
            child=types.SimpleNamespace(argv=aux_argv[py_idx:]),
            user_vars={'shpool_session': 'kmux_w1_p2'},
        )
        t_restored = types.SimpleNamespace(windows=[w_aux_restored])
        registry.register_tabs_panes([t_restored], host='devbox', ws_id='w1', ws_name='work', ws_data=spec['ws'])
        restored_ident = registry.get_pane_identity(211)
        self.assertIsNotNone(restored_ident)
        self.assertTrue(restored_ident['aux'])
        self.assertEqual(restored_ident['aux_role'], 'drawer_top')
        self.assertEqual(restored_ident['pane_title'], 'my-drawer')
        self.assertEqual(restored_ident['exec_cmd'], 'exec "$HOME/.local/bin/my-drawer" "$PWD"')

        # transfer_panes_workspace preserves aux metadata
        registry.transfer_panes_workspace(
            [w_aux_restored], dst_host='devbox', dst_ws_id='w2', dst_ws_name='work2', dst_session_name='devbox:w2'
        )
        moved_ident = registry.get_pane_identity(211)
        self.assertEqual(moved_ident['ws_id'], 'w2')
        self.assertTrue(moved_ident['aux'])
        self.assertEqual(moved_ident['aux_role'], 'drawer_top')
        self.assertEqual(moved_ident['pane_title'], 'my-drawer')
        self.assertEqual(moved_ident['exec_cmd'], 'exec "$HOME/.local/bin/my-drawer" "$PWD"')

        # ssh._build_ssh_cmd wires KMUX_EXEC_CMD only when zmx session does not already exist
        ssh_cmd = ssh._build_ssh_cmd(
            'ssh', 'devbox', 'kmux_w1_p2', False, '/srv/app', 10,
            ws_id='w1', exec_cmd='exec "$HOME/.local/bin/my-drawer" "$PWD"',
        )
        joined = ' '.join(ssh_cmd)
        self.assertIn('KMUX_EXEC_CMD=', joined)
        self.assertIn('eval "$1"', joined)
        self.assertIn('_ "$KMUX_EXEC_CMD"', joined)

        # Invalid aux_role is stripped by sanitize_aux_role / validate_manifest
        bad_ws = _sample_ws()
        bad_ws['tabs'][0]['panes'][0]['aux_role'] = 'bad;role\n'
        clean_bad = manifest.validate_manifest(bad_ws)
        self.assertNotIn('aux_role', clean_bad['tabs'][0]['panes'][0])


if __name__ == '__main__':
    unittest.main()
