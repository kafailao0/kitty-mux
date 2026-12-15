"""Tests for floating overlay popup sizing (`--columns`/`--width`, `--lines`/`--height`)."""

from __future__ import annotations

import contextlib
import io
import os
import sys
import types
import unittest
from unittest import mock

_TESTS_DIR = os.path.dirname(os.path.realpath(__file__))
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)
import _bootstrap  # noqa: F401

from kitty_mux import actions_transfer, ctl_server, kmux_ctl, registry, state as shpool_state


def _fake_fdt_modules(sz: dict[str, float]) -> dict[str, object]:
    fake_fdt = types.ModuleType('kitty.fast_data_types')
    fake_fdt.get_os_window_size = lambda _wid: sz
    extra: dict[str, object] = {'kitty.fast_data_types': fake_fdt}
    if 'kitty' not in sys.modules:
        fk = types.ModuleType('kitty')
        fk.__path__ = []
        extra['kitty'] = fk
    return extra


class TestOverlaySizeCLI(unittest.TestCase):
    def test_overlay_cli_passes_absolute_and_percentage_sizes(self) -> None:
        captured: list[dict[str, object]] = []

        def fake_rpc(req: dict[str, object], timeout: float = 18.0) -> dict[str, object]:
            captured.append(dict(req))
            return {'ok': True, 'window_id': 7}

        with mock.patch.object(kmux_ctl, '_rpc_call', side_effect=fake_rpc), \
             contextlib.redirect_stdout(io.StringIO()):
            rc1 = kmux_ctl.main([
                'overlay', '--title', 'Confirm', '--columns', '60', '--lines', '5',
                '--wait', '--json', '--', 'echo', 'hi',
            ])
            rc2 = kmux_ctl.main([
                'overlay', '--width', '80%', '--height', '60%', '--json', '--', 'echo', 'hi',
            ])
            rc3 = kmux_ctl.main([
                'overlay', '--lines', '12', '--json', '--', 'echo', 'hi',
            ])
            rc4 = kmux_ctl.main([
                'overlay', '--json', '--', 'echo', 'hi',
            ])

        self.assertEqual([rc1, rc2, rc3, rc4], [0, 0, 0, 0])
        self.assertEqual(captured[0]['columns'], 60)
        self.assertEqual(captured[0]['lines'], 5)
        self.assertEqual(captured[1]['columns'], '80%')
        self.assertEqual(captured[1]['lines'], '60%')
        self.assertNotIn('columns', captured[2])
        self.assertEqual(captured[2]['lines'], 12)
        self.assertNotIn('columns', captured[3])
        self.assertNotIn('lines', captured[3])

    def test_overlay_cli_rejects_invalid_dimensions(self) -> None:
        bad_invocations = [
            ['overlay', '--columns', '0'],
            ['overlay', '--lines', '0'],
            ['overlay', '--columns', '0%'],
            ['overlay', '--lines', '101%'],
            ['overlay', '--width', 'abc'],
            ['overlay', '--height', 'NaN%'],
            ['overlay', '--width', '%'],
            ['overlay', '--lines', '12.5'],
        ]
        for argv in bad_invocations:
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                with self.assertRaises(SystemExit) as ctx:
                    kmux_ctl.main(argv)
            self.assertEqual(ctx.exception.code, 2, f'Expected exit 2 for {argv!r}')


class TestOverlaySizeServer(unittest.TestCase):
    def setUp(self) -> None:
        registry.reset_for_tests(disable_snapshots=True)
        ctl_server.reset_for_tests()

    def tearDown(self) -> None:
        ctl_server.reset_for_tests()
        registry.reset_for_tests(disable_snapshots=True)

    def test_validate_launch_request_overlay_dims(self) -> None:
        v1, err1 = ctl_server._validate_launch_request('overlay', {'columns': 60, 'lines': 5})
        self.assertEqual(err1, '')
        assert v1 is not None
        self.assertEqual(v1['columns'], 60)
        self.assertEqual(v1['lines'], 5)

        v2, err2 = ctl_server._validate_launch_request('overlay', {'width': '75%', 'height': '50.5%'})
        self.assertEqual(err2, '')
        assert v2 is not None
        self.assertEqual(v2['columns'], '75%')
        self.assertEqual(v2['lines'], '50.5%')

        v3, err3 = ctl_server._validate_launch_request('overlay', {'columns': '58', 'lines': '4'})
        self.assertEqual(err3, '')
        assert v3 is not None
        self.assertEqual(v3['columns'], 58)
        self.assertEqual(v3['lines'], 4)

        for bad_req in (
            {'columns': 0},
            {'lines': -3},
            {'columns': True},
            {'lines': '0%'},
            {'width': '105%'},
            {'height': 'inf%'},
            {'columns': 'bogus'},
            {'columns': 60, 'width': 80},
            {'lines': 5, 'height': '50%'},
        ):
            v_bad, err_bad = ctl_server._validate_launch_request('overlay', bad_req)
            self.assertIsNone(v_bad, f'Expected rejection for {bad_req!r}')
            self.assertTrue(err_bad, f'Expected error message for {bad_req!r}')

    def test_compute_overlay_panel_size_compact_percent_and_clamping(self) -> None:
        # 193 cols x 49 rows OS window
        linux_sz = {'width': 1930, 'height': 980, 'cell_width': 10, 'cell_height': 20, 'xscale': 1.0, 'yscale': 1.0}
        with mock.patch.dict(sys.modules, _fake_fdt_modules(linux_sz)), \
             mock.patch.object(ctl_server.sys, 'platform', 'linux'):
            # Default proportional sizing unchanged
            self.assertEqual(ctl_server._compute_overlay_panel_size(1, {}), (174, 43))
            # Compact popup sizes honored down to small heights (no 40x10 floor inflation)
            self.assertEqual(ctl_server._compute_overlay_panel_size(1, {'columns': 60, 'lines': 4}), (60, 4))
            self.assertEqual(ctl_server._compute_overlay_panel_size(1, {'columns': 60, 'lines': 5}), (60, 5))
            self.assertEqual(ctl_server._compute_overlay_panel_size(1, {'columns': 60, 'lines': 7}), (60, 7))
            self.assertEqual(ctl_server._compute_overlay_panel_size(1, {'columns': 24, 'lines': 2}), (24, 2))
            # Percentage specs resolved against originating OS window
            self.assertEqual(ctl_server._compute_overlay_panel_size(1, {'width': '80%', 'height': '60%'}), (154, 29))
            # Independent single-axis override preserves proportional default on other axis
            self.assertEqual(ctl_server._compute_overlay_panel_size(1, {'columns': 80}), (80, 43))
            self.assertEqual(ctl_server._compute_overlay_panel_size(1, {'lines': 12}), (174, 12))
            # Oversized explicit request clamps to measured OS window (reserving 1 row for footer bar)
            self.assertEqual(ctl_server._compute_overlay_panel_size(1, {'columns': 300, 'lines': 120}), (193, 48))
            # Undersized explicit width clamps to safe minimum
            self.assertEqual(ctl_server._compute_overlay_panel_size(1, {'columns': 5, 'lines': 1}), (16, 1))

        # Small laptop OS window (120 cols x 30 rows) clamps large content requests cleanly
        small_sz = {'width': 1200, 'height': 600, 'cell_width': 10, 'cell_height': 20, 'xscale': 1.0, 'yscale': 1.0}
        with mock.patch.dict(sys.modules, _fake_fdt_modules(small_sz)), \
             mock.patch.object(ctl_server.sys, 'platform', 'linux'):
            self.assertEqual(ctl_server._compute_overlay_panel_size(1, {'columns': 140, 'lines': 38}), (120, 29))

        # Unmeasured OS window (os_wid=None) does not artificially clamp explicit cols to fallback 150
        self.assertEqual(ctl_server._compute_overlay_panel_size(None, {'columns': 180, 'lines': 30}), (180, 30))
        self.assertEqual(ctl_server._compute_overlay_panel_size(None, {'columns': '50%', 'lines': '50%'}), (75, 23))

    def test_op_launch_overlay_emits_sized_panel_opts_and_preserves_size_on_float_toggle(self) -> None:
        sn = shpool_state.make_kitty_session_name('devbox', 'w1')
        registry.register_os_window_workspace(
            1, host='devbox', ws_id='w1', ws_name='dev',
            client_id='cid-1', owner_host='mac', session_name=sn, rev=1,
        )
        registry.register_pane(10, host='devbox', session='kmux_w1_p1', ws_id='w1', ws_name='dev')
        w10 = types.SimpleNamespace(
            id=10, os_window_id=1, created_in_session_name=sn, destroyed=False,
            user_vars={'shpool_host': 'devbox', 'shpool_session': 'kmux_w1_p1', 'shpool_ws_id': 'w1'},
        )
        tab = types.SimpleNamespace(id=100, windows=[w10], active_window=w10, created_in_session_name=sn)
        w10.tabref = lambda: tab
        tm = types.SimpleNamespace(
            os_window_id=1,
            tabs=[tab],
            active_tab=tab,
            mark_tab_bar_dirty=lambda: None,
        )
        boss = types.SimpleNamespace(
            all_tab_managers=[tm],
            os_window_map={1: tm},
            window_id_map={10: w10},
            active_window=w10,
            active_tab_manager=tm,
        )

        captured_args: list[list[str]] = []
        w_panel = types.SimpleNamespace(
            id=21,
            os_window_id=9,
            destroyed=False,
            user_vars={'kmux_ephemeral_panel': '1', 'kmux_overlay_cols': '60', 'kmux_overlay_lines': '5'},
        )
        linux_sz = {'width': 1930, 'height': 980, 'cell_width': 10, 'cell_height': 20, 'xscale': 1.0, 'yscale': 1.0}

        with mock.patch.dict(sys.modules, _fake_fdt_modules(linux_sz)), \
             mock.patch.object(ctl_server.sys, 'platform', 'linux'), \
             mock.patch.object(ctl_server, '_can_use_os_panel', return_value=True), \
             mock.patch.object(
                 ctl_server.panel_proto,
                 'compute_centered_panel_placement',
                 return_value=(1, {'edge': 'none', 'margin_left': 100, 'margin_top': 80, 'output_name': ''}),
             ), \
             mock.patch.object(ctl_server.telemetry, 'apply_tab_bar_visibility_for_tm'), \
             mock.patch.object(ctl_server.telemetry, 'sync_all_tab_bars'), \
             mock.patch.object(ctl_server, '_invoke_kitty_launch', side_effect=lambda _b, args, **_kw: (captured_args.append(list(args)), w_panel)[1]):
            res = ctl_server._handle_request_on_main(
                boss,
                'devbox',
                {
                    'op': 'overlay',
                    'caller_session': 'kmux_w1_p1',
                    'columns': 60,
                    'lines': 5,
                    'cmd': ['my-tool', '--confirm'],
                },
            )

        self.assertTrue(res['ok'])
        args = captured_args[-1]
        self.assertIn('--type=os-panel', args)
        self.assertIn('columns=60', args)
        # 5 content lines + 1 overlay modal footer bar row = 6 panel lines
        self.assertIn('lines=6', args)
        self.assertIn('--var=kmux_overlay_cols=60', args)
        self.assertIn('--var=kmux_overlay_lines=5', args)

        # Popping cleanup list includes overlay size vars
        self.assertIn('kmux_overlay_cols', registry.OVERLAY_PANEL_VARS)
        self.assertIn('kmux_overlay_lines', registry.OVERLAY_PANEL_VARS)

        # Re-floating an in-pane overlay preserves stored kmux_overlay_cols / kmux_overlay_lines
        seen_panel_opts: list[list[str]] = []
        w_ov = types.SimpleNamespace(
            id=22,
            os_window_id=1,
            destroyed=False,
            user_vars={'kmux_aux_pane': '1', 'kmux_overlay_cols': '60', 'kmux_overlay_lines': '5'},
        )
        w_ov.tabref = lambda: tab_in
        panel_tab_new = types.SimpleNamespace(
            id=200,
            windows=[],
            attach_window=lambda w: panel_tab_new.windows.append(w),
            set_active_window=lambda _w: None,
        )
        panel_tm_new = types.SimpleNamespace(
            os_window_id=55,
            tabs=[],
            new_tab=lambda empty_tab=True: panel_tab_new,
            mark_tab_bar_dirty=lambda: None,
        )

        class _WinList(list):
            def windows_in_group_of(self, _w):
                return [w10, w_ov]

        tab_in = types.SimpleNamespace(
            id=101,
            windows=_WinList([w10, w_ov]),
            active_window=w_ov,
            remove_window=lambda w, **_kw: tab_in.windows.remove(w),
            set_active_window=lambda _w: None,
        )
        w10.tabref = lambda: tab_in
        tm.tabs = [tab_in]
        tm.active_tab = tab_in
        boss.window_id_map[22] = w_ov
        boss.active_window = w_ov
        boss.set_active_window = lambda _w: None

        def fake_add_os_panel(lsc):
            boss.os_window_map[55] = panel_tm_new
            return 55

        boss.add_os_panel = fake_add_os_panel

        fake_launch = types.ModuleType('kitty.launch')
        fake_launch.layer_shell_config_from_panel_opts = lambda opts: (seen_panel_opts.append(list(opts)), opts)[1]
        extra = _fake_fdt_modules(linux_sz)
        extra['kitty.fast_data_types'].focus_os_window = lambda _wid: None
        extra['kitty.launch'] = fake_launch

        with mock.patch.dict(sys.modules, extra), \
             mock.patch.object(ctl_server.sys, 'platform', 'linux'), \
             mock.patch.object(ctl_server, '_can_use_os_panel', return_value=True), \
             mock.patch.object(
                 ctl_server.panel_proto,
                 'compute_centered_panel_placement',
                 return_value=(1, {'edge': 'center-sized'}),
             ), \
             mock.patch.object(actions_transfer.telemetry, 'apply_tab_bar_visibility_for_tm'), \
             mock.patch.object(actions_transfer, '_mark_all_tab_bars_dirty'):
            actions_transfer.handle_toggle_overlay_float([], 22, boss, w_ov, tab_in)

        self.assertEqual(len(seen_panel_opts), 1)
        self.assertIn('columns=60', seen_panel_opts[0])
        self.assertIn('lines=6', seen_panel_opts[0])


if __name__ == '__main__':
    unittest.main()
