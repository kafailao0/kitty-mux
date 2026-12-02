"""Unit tests for direct-overlay link picker configuration and Kitty launch dispatch."""

from __future__ import annotations

import os
import sys
import tempfile
import types
from typing import Any
import unittest
from unittest import mock

_TESTS_DIR = os.path.dirname(os.path.realpath(__file__))
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)
import _bootstrap  # noqa: E402,F401

from kitty_mux import config as mux_config
from kitty_mux import ctl_server
from kitty_mux import open_url as mux_open_url
from kitty_mux import registry

try:
    from kitty_mux import actions_admin
except ImportError:  # pragma: no cover - requires Kitty runtime on system Python
    actions_admin = None  # type: ignore[assignment]


class _FakeTab:
    def __init__(self, tab_id: int = 10, session_name: str = 'kmux_ws_devbox_w1') -> None:
        self.id = tab_id
        self.created_in_session_name = session_name
        self.windows: list[Any] = []


class _FakeWindow:
    def __init__(
        self,
        wid: int,
        *,
        user_vars: dict[str, str] | None = None,
        tab: _FakeTab | None = None,
        os_window_id: int = 1,
        argv: list[str] | None = None,
    ) -> None:
        self.id = wid
        self.os_window_id = os_window_id
        self.user_vars = dict(user_vars or {})
        self.destroyed = False
        self.is_focused = True
        self.created_in_session_name = ''
        self._tab = tab
        self.child = types.SimpleNamespace(argv=list(argv or ()), cmdline=list(argv or ()))

    def tabref(self) -> Any:
        return self._tab


class _FakeBoss:
    def __init__(self, active_window: _FakeWindow | None = None, active_tab: _FakeTab | None = None) -> None:
        self.active_window = active_window
        self.active_tab_manager = types.SimpleNamespace(active_tab=active_tab)
        self.kitten_calls: list[tuple[Any, ...]] = []

    def kitten(self, *args: Any) -> None:
        self.kitten_calls.append(args)


class LinkPickerModeConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._cfg_path = os.path.join(self._tmp.name, 'kitty_mux.toml')
        self._env_patch = mock.patch.dict(os.environ, {'KITTY_MUX_CONFIG': self._cfg_path})
        self._env_patch.start()
        mux_config.reload_config()

    def tearDown(self) -> None:
        self._env_patch.stop()
        mux_config.reload_config()
        self._tmp.cleanup()

    def _write_cfg(self, text: str) -> None:
        with open(self._cfg_path, 'w', encoding='utf-8') as f:
            f.write(text)
        mux_config.reload_config()

    def test_defaults_to_background_mode(self) -> None:
        self.assertEqual(mux_config.resolve_link_picker_mode('devbox.example.com'), 'background')
        self.assertEqual(mux_config.resolve_link_picker_mode('local'), 'background')

    def test_global_mode_and_per_host_mode_overrides(self) -> None:
        self._write_cfg(
            """
[statusbar.host_aliases]
"devbox.internal.example" = "devbox"

[link_picker]
mode = "overlay"
[link_picker.modes]
"legacy-*.example" = "background"
"devbox" = "overlay"
"invalid.example" = "bogus"
"""
        )
        self.assertEqual(mux_config.resolve_link_picker_mode('any.example'), 'overlay')
        self.assertEqual(mux_config.resolve_link_picker_mode('legacy-1.example'), 'background')
        self.assertEqual(mux_config.resolve_link_picker_mode('devbox.internal.example'), 'overlay')
        # Invalid per-host mode falls back to global mode ("overlay").
        self.assertEqual(mux_config.resolve_link_picker_mode('invalid.example'), 'overlay')

    def test_invalid_global_mode_falls_back_to_background(self) -> None:
        self._write_cfg(
            """
[link_picker]
mode = "not_a_mode"
[link_picker.modes]
"*.internal.example" = "overlay"
"""
        )
        self.assertEqual(mux_config.resolve_link_picker_mode('app.internal.example'), 'overlay')
        self.assertEqual(mux_config.resolve_link_picker_mode('other.example'), 'background')


@unittest.skipIf(actions_admin is None, 'requires Kitty runtime')
class LinkPickerOverlayDispatchTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._cfg_path = os.path.join(self._tmp.name, 'kitty_mux.toml')
        self._env_patch = mock.patch.dict(os.environ, {'KITTY_MUX_CONFIG': self._cfg_path})
        self._env_patch.start()
        registry.reset_for_tests()
        mux_open_url.reset_for_tests()
        mux_config.reload_config()

    def tearDown(self) -> None:
        self._env_patch.stop()
        registry.reset_for_tests()
        mux_open_url.reset_for_tests()
        mux_config.reload_config()
        self._tmp.cleanup()

    def _write_cfg(self, text: str) -> None:
        with open(self._cfg_path, 'w', encoding='utf-8') as f:
            f.write(text)
        mux_config.reload_config()

    def test_remote_overlay_launches_single_hop_ssh_and_registers_host_for_open_url(self) -> None:
        self._write_cfg(
            """
[link_picker]
fallback = "hints"
[link_picker.hosts]
"*.internal.example" = "~/.local/bin/link_picker --direct --kmux-session {session} {cwd}"
[link_picker.modes]
"*.internal.example" = "overlay"

[open_url]
default = "/usr/bin/open --profile personal"
[open_url.hosts]
"*.internal.example" = "/usr/bin/open --profile work"
"""
        )
        tab = _FakeTab(tab_id=7, session_name='kmux_ws_devbox_w1')
        win = _FakeWindow(42, tab=tab, os_window_id=1)
        boss = _FakeBoss(active_window=win, active_tab=tab)
        launched_win = _FakeWindow(99, tab=tab, os_window_id=1)

        with (
            mock.patch.object(
                actions_admin.shpool_state,
                'detect_remote_context',
                return_value={'host': 'devbox.internal.example', 'session': 'kmux_w1_p3', 'cwd': '/work/proj'},
            ),
            mock.patch.object(
                actions_admin.shpool_state,
                'get_workspace_for_window',
                return_value={'host': 'devbox.internal.example', 'ws_id': 'w1', 'ws_name': 'main'},
            ),
            mock.patch.object(
                actions_admin.telemetry,
                'resolve_window_cwd',
                return_value='/work/proj',
            ),
            mock.patch.object(
                actions_admin.shpool_state,
                'tab_session_name',
                return_value='kmux_ws_devbox_w1',
            ),
            mock.patch.object(
                ctl_server,
                '_invoke_kitty_launch',
                return_value=launched_win,
            ) as mock_launch,
            mock.patch.object(actions_admin.subprocess, 'Popen') as mock_popen,
        ):
            actions_admin.handle_link_picker(['kitten.py', 'link_picker'], 42, boss, win, tab)

        mock_popen.assert_not_called()
        mock_launch.assert_called_once()
        _call_args, call_kwargs = mock_launch.call_args
        launch_args = _call_args[1]
        self.assertEqual(call_kwargs['op'], 'overlay')
        self.assertIs(call_kwargs['target_tab'], tab)
        self.assertIs(call_kwargs['orig_win'], win)
        self.assertFalse(call_kwargs['use_os_panel'])

        self.assertIn('--type=overlay', launch_args)
        self.assertIn('--var=kmux_aux_pane=1', launch_args)
        self.assertIn('--var=kmux_aux_role=link_picker', launch_args)
        self.assertIn('--var=kmux_ctl_host=devbox.internal.example', launch_args)
        self.assertIn('--next-to=id:42', launch_args)
        self.assertIn('-t', launch_args)
        self.assertIn('-q', launch_args)
        self.assertIn('BatchMode=yes', launch_args)
        self.assertIn('devbox.internal.example', launch_args)

        remote_script = launch_args[-1]
        self.assertIn('KMUX_MANAGED=1', remote_script)
        self.assertIn('ZMX_SESSION=kmux_w1_p3', remote_script)
        self.assertIn('KMUX_WS_ID=w1', remote_script)
        self.assertIn('KMUX_CALLER_WID=42', remote_script)
        self.assertIn('$HOME/.local/bin/link_picker --direct --kmux-session kmux_w1_p3 /work/proj', remote_script)

        self.assertEqual(launched_win.created_in_session_name, 'kmux_ws_devbox_w1')
        # Overlay window is registered with the remote host so OSC 1337 open_url routes to the work browser profile.
        ident = registry.resolve_pane_identity(launched_win)
        self.assertIsNotNone(ident)
        self.assertEqual(ident['host'], 'devbox.internal.example')
        self.assertEqual(ident['session'], '')
        self.assertEqual(mux_open_url._window_host(launched_win), 'devbox.internal.example')
        self.assertEqual(
            mux_open_url._program_for_url('https://example.org/doc', launched_win),
            ['/usr/bin/open', '--profile', 'work'],
        )

    def test_local_overlay_launches_direct_shell_in_overlay(self) -> None:
        self._write_cfg(
            """
[link_picker]
mode = "overlay"
[link_picker.hosts]
"local" = "~/.local/bin/link_picker --direct --kmux-session {session} {cwd}"
"""
        )
        tab = _FakeTab()
        win = _FakeWindow(11, tab=tab)
        boss = _FakeBoss(active_window=win, active_tab=tab)

        with (
            mock.patch.object(
                actions_admin.shpool_state,
                'detect_remote_context',
                return_value={'host': 'local', 'session': 'kmux_loc_p1', 'cwd': '/tmp/work'},
            ),
            mock.patch.object(actions_admin.shpool_state, 'get_workspace_for_window', return_value=None),
            mock.patch.object(actions_admin.telemetry, 'resolve_window_cwd', return_value='/tmp/work'),
            mock.patch.object(ctl_server, '_invoke_kitty_launch', return_value=_FakeWindow(55, tab=tab)) as mock_launch,
            mock.patch.object(actions_admin.subprocess, 'Popen') as mock_popen,
        ):
            actions_admin.handle_link_picker(['kitten.py', 'link_picker'], 11, boss, win, tab)

        mock_popen.assert_not_called()
        mock_launch.assert_called_once()
        launch_args = mock_launch.call_args[0][1]
        self.assertIn('--type=overlay', launch_args)
        self.assertEqual(launch_args[-3:-1], ['sh', '-c'])
        self.assertIn('ZMX_SESSION=kmux_loc_p1', launch_args[-1])
        self.assertIn('$HOME/.local/bin/link_picker --direct --kmux-session kmux_loc_p1 /tmp/work', launch_args[-1])

    def test_overlay_mode_falls_back_to_hints_when_session_missing(self) -> None:
        self._write_cfg(
            """
[link_picker]
fallback = "hints"
mode = "overlay"
[link_picker.hosts]
"*.internal.example" = "~/.local/bin/link_picker --direct --kmux-session {session} {cwd}"
"""
        )
        tab = _FakeTab()
        win = _FakeWindow(12, tab=tab)
        boss = _FakeBoss(active_window=win, active_tab=tab)

        with (
            mock.patch.object(
                actions_admin.shpool_state,
                'detect_remote_context',
                return_value={'host': 'devbox.internal.example', 'session': '', 'cwd': '/work'},
            ),
            mock.patch.object(actions_admin.shpool_state, 'get_workspace_for_window', return_value=None),
            mock.patch.object(actions_admin.telemetry, 'resolve_window_cwd', return_value='/work'),
            mock.patch.object(ctl_server, '_invoke_kitty_launch') as mock_launch,
        ):
            actions_admin.handle_link_picker(['kitten.py', 'link_picker'], 12, boss, win, tab)

        mock_launch.assert_not_called()
        self.assertEqual(boss.kitten_calls, [('hints',)])

    def test_reentrant_keypress_inside_link_picker_overlay_is_ignored(self) -> None:
        self._write_cfg(
            """
[link_picker]
mode = "overlay"
[link_picker.hosts]
"*.internal.example" = "~/.local/bin/link_picker --direct --kmux-session {session} {cwd}"
"""
        )
        tab = _FakeTab()
        overlay_win = _FakeWindow(
            77,
            tab=tab,
            user_vars={'kmux_aux_pane': '1', 'kmux_aux_role': 'link_picker'},
        )
        boss = _FakeBoss(active_window=overlay_win, active_tab=tab)

        with (
            mock.patch.object(ctl_server, '_invoke_kitty_launch') as mock_launch,
            mock.patch.object(actions_admin.subprocess, 'Popen') as mock_popen,
        ):
            actions_admin.handle_link_picker(['kitten.py', 'link_picker'], 77, boss, overlay_win, tab)

        mock_launch.assert_not_called()
        mock_popen.assert_not_called()
        self.assertEqual(boss.kitten_calls, [])

    def test_background_mode_remains_default_for_backward_compatibility(self) -> None:
        self._write_cfg(
            """
[link_picker]
fallback = "hints"
[link_picker.hosts]
"*.internal.example" = "~/.local/bin/link_picker --kmux-session {session} {cwd}"
"""
        )
        tab = _FakeTab()
        win = _FakeWindow(21, tab=tab)
        boss = _FakeBoss(active_window=win, active_tab=tab)

        with (
            mock.patch.object(
                actions_admin.shpool_state,
                'detect_remote_context',
                return_value={'host': 'devbox.internal.example', 'session': 'kmux_w1_p1', 'cwd': '/work'},
            ),
            mock.patch.object(actions_admin.shpool_state, 'get_workspace_for_window', return_value=None),
            mock.patch.object(actions_admin.telemetry, 'resolve_window_cwd', return_value='/work'),
            mock.patch.object(ctl_server, '_invoke_kitty_launch') as mock_launch,
            mock.patch.object(actions_admin.subprocess, 'Popen') as mock_popen,
        ):
            actions_admin.handle_link_picker(['kitten.py', 'link_picker'], 21, boss, win, tab)

        mock_launch.assert_not_called()
        mock_popen.assert_called_once()
        ssh_argv = mock_popen.call_args[0][0]
        self.assertIn('-T', ssh_argv)
        self.assertIn('-n', ssh_argv)
        self.assertIn('devbox.internal.example', ssh_argv)


if __name__ == '__main__':
    unittest.main()
