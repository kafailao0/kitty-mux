"""Unit tests for kitty_mux.theme and dynamic Catppuccin palette switching."""

from __future__ import annotations

from contextlib import contextmanager
import os
import shutil
import sys
import tempfile
import types
from typing import Iterator
import unittest
from unittest import mock

_TESTS_DIR = os.path.dirname(os.path.realpath(__file__))
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)
import _bootstrap  # noqa: E402,F401

from kitty_mux import copy_mode
from kitty_mux import hotkeys_panel
from kitty_mux import kmux_render
from kitty_mux import reconnect_ui
from kitty_mux import theme as mux_theme
from kitty_mux import tui_term


@contextmanager
def _with_tab_bar() -> Iterator[types.ModuleType]:
    fake_kitty = types.ModuleType('kitty')
    fake_kitty.__path__ = []  # type: ignore[attr-defined]
    fake_fdt = types.ModuleType('kitty.fast_data_types')
    fake_fdt.Screen = object  # type: ignore[attr-defined]
    fake_fdt.get_boss = lambda: None  # type: ignore[attr-defined]
    fake_tb = types.ModuleType('kitty.tab_bar')
    fake_tb.DrawData = object  # type: ignore[attr-defined]
    fake_tb.ExtraData = object  # type: ignore[attr-defined]
    fake_tb.TabBarData = object  # type: ignore[attr-defined]
    fake_tb.as_rgb = lambda x: (int(x) << 8) | 2  # type: ignore[attr-defined]
    fake_kitty.fast_data_types = fake_fdt  # type: ignore[attr-defined]
    fake_kitty.tab_bar = fake_tb  # type: ignore[attr-defined]
    stubs = {
        'kitty': fake_kitty,
        'kitty.fast_data_types': fake_fdt,
        'kitty.tab_bar': fake_tb,
    }
    extra = {k: v for k, v in stubs.items() if k not in sys.modules}
    had_tb = 'kitty_mux.tab_bar' in sys.modules
    with mock.patch.dict(sys.modules, extra):
        from kitty_mux import tab_bar
        try:
            yield tab_bar
        finally:
            tab_bar.sync_theme('dark', force=True)
    if extra and not had_tb:
        sys.modules.pop('kitty_mux.tab_bar', None)
        pkg = sys.modules.get('kitty_mux')
        if pkg is not None and hasattr(pkg, 'tab_bar'):
            delattr(pkg, 'tab_bar')


class TestThemeLogic(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix='kmux-theme-test-')
        self.mode_file = os.path.join(self.tmpdir, 'theme-mode')
        self.state_dir = os.path.join(self.tmpdir, 'state')
        self.env_patch = mock.patch.dict(
            os.environ,
            {
                'KITTY_MUX_THEME_MODE_FILE': self.mode_file,
                'KITTY_MUX_STATE_DIR': self.state_dir,
            },
        )
        self.env_patch.start()
        with mux_theme._LOCK:
            mux_theme._LAST_APPLIED_EFFECTIVE = ''
            mux_theme._LAST_SYSTEM_THEME = ''
            mux_theme._LAST_LOCK_REASSERT_MONO = 0.0
            mux_theme._REMOTE_SYNCED.clear()
            mux_theme._REMOTE_SYNC_INFLIGHT.clear()
            mux_theme._REMOTE_SYNC_RETRY_AFTER.clear()

    def tearDown(self) -> None:
        self.env_patch.stop()
        shutil.rmtree(self.tmpdir, ignore_errors=True)
        kmux_render.sync_theme('dark', force=True)
        copy_mode.sync_theme('dark', force=True)
        hotkeys_panel.sync_theme('dark', force=True)
        reconnect_ui.sync_theme('dark', force=True)

    def test_next_theme_pref_cycles_cleanly(self) -> None:
        self.assertEqual(mux_theme.next_theme_pref('auto', 'dark'), 'light')
        self.assertEqual(mux_theme.next_theme_pref('light', 'dark'), 'dark')
        self.assertEqual(mux_theme.next_theme_pref('dark', 'dark'), 'auto')

        self.assertEqual(mux_theme.next_theme_pref('auto', 'light'), 'dark')
        self.assertEqual(mux_theme.next_theme_pref('dark', 'light'), 'light')
        self.assertEqual(mux_theme.next_theme_pref('light', 'light'), 'auto')

    def test_theme_pill_spec(self) -> None:
        self.assertEqual(mux_theme.theme_pill_spec('auto', 'dark'), ('\uf042 Auto (Dark)', 'mauve'))
        self.assertEqual(mux_theme.theme_pill_spec('auto', 'light'), ('\uf042 Auto (Light)', 'mauve'))
        self.assertEqual(mux_theme.theme_pill_spec('light', 'light'), ('\uf185 Light (manual)', 'blue'))
        self.assertEqual(mux_theme.theme_pill_spec('dark', 'dark'), ('\uf186 Dark (manual)', 'lavender'))

    def test_mode_and_pref_roundtrip_and_cache(self) -> None:
        self.assertEqual(mux_theme.read_theme_mode(), 'dark')
        self.assertEqual(mux_theme.read_theme_pref(), 'auto')

        cache: list[object] = []
        self.assertEqual(mux_theme.read_theme_mode_cached(cache), ('dark', True))
        self.assertEqual(mux_theme.read_theme_mode_cached(cache), ('dark', False))

        self.assertTrue(mux_theme.write_theme_mode('light'))
        self.assertFalse(mux_theme.write_theme_mode('light'))
        self.assertEqual(mux_theme.read_theme_mode(), 'light')
        self.assertEqual(mux_theme.read_theme_mode_cached(cache), ('light', True))
        self.assertEqual(mux_theme.read_theme_mode_cached(cache), ('light', False))

        mux_theme.write_theme_pref('light')
        self.assertEqual(mux_theme.read_theme_pref(), 'light')
        self.assertEqual(mux_theme.resolve_effective_theme(system_theme='dark'), 'light')
        self.assertEqual(mux_theme.resolve_effective_theme(pref='auto', system_theme='dark'), 'dark')

    def test_parse_kitty_color_file(self) -> None:
        conf = os.path.join(self.tmpdir, 'light-theme.auto.conf')
        with open(conf, 'w', encoding='utf-8') as f:
            f.write('# comment\nbackground #eff1f5\nforeground #4c4f69\ntab_bar_background none\nunknown_key #123456\n')
        parsed = mux_theme.parse_kitty_color_file(conf)
        self.assertEqual(parsed, {'background': 0xEFF1F5, 'foreground': 0x4C4F69})
        merged = mux_theme.kitty_colors_for_mode('light', config_dir=self.tmpdir)
        self.assertEqual(merged['background'], 0xEFF1F5)
        self.assertIn('color4', merged)

    def test_module_palettes_sync_to_latte_and_back(self) -> None:
        with _with_tab_bar() as tab_bar:
            self.assertTrue(tab_bar.sync_theme('light', force=True))
            self.assertEqual(tab_bar.C_BASE, tab_bar.as_rgb(0xEFF1F5))
            self.assertEqual(tab_bar.PALETTE['sapphire'], tab_bar.as_rgb(0x209FB5))
            self.assertEqual(tab_bar.HOST_ACCENT_PALETTE[0], tab_bar.as_rgb(0x1E66F5))

        self.assertTrue(kmux_render.sync_theme('light', force=True))
        self.assertEqual(tui_term.FG_TEXT, '\033[38;2;76;79;105m')
        self.assertEqual(kmux_render._COLOR_BG['pink'], '\033[48;2;234;118;203m')

        self.assertTrue(copy_mode.sync_theme('light', force=True))
        self.assertIn('223;142;29m', copy_mode.STYLE_MATCH)

        self.assertTrue(hotkeys_panel.sync_theme('light', force=True))
        self.assertEqual(hotkeys_panel.CATEGORIES[0][2], '\033[38;2;254;100;11m')
        self.assertIn('76;79;105m', hotkeys_panel._keycap('Esc')[0])
        self.assertIn('76;79;105m', hotkeys_panel._style_char_slice('hello', 0, 5, 0, [])[0])

        self.assertTrue(reconnect_ui.sync_theme('light', force=True))
        self.assertEqual(reconnect_ui._STATE_STYLE['error'][2], '\033[38;2;210;15;57m')

    def test_os_color_scheme_change_dedup_and_manual_lock(self) -> None:
        boss = mock.MagicMock()
        boss.all_windows = []
        boss.active_window = None
        boss.os_window_map = {}

        with mock.patch.object(mux_theme, '_apply_kitty_colors') as m_colors, \
             mock.patch.object(mux_theme, 'sync_floating_panels'), \
             mock.patch.object(mux_theme, 'sync_remote_hosts'):
            mux_theme.write_theme_pref('auto')
            self.assertEqual(mux_theme.handle_os_color_scheme_change(boss, False), ('auto', 'light'))
            m_colors.assert_not_called()
            # Duplicate window notification is ignored.
            self.assertEqual(mux_theme.handle_os_color_scheme_change(boss, False), ('auto', 'light'))

            # Manual lock re-applies Kitty colors when OS flips the other way.
            mux_theme.write_theme_pref('dark')
            self.assertEqual(mux_theme.handle_os_color_scheme_change(boss, True), ('dark', 'dark'))
            m_colors.reset_mock()
            self.assertEqual(mux_theme.handle_os_color_scheme_change(boss, False), ('dark', 'dark'))
            m_colors.assert_called_once()

    def test_detect_system_theme_fast_strings_and_ints(self) -> None:
        fake_kitty = types.ModuleType('kitty')
        fake_fdt = types.ModuleType('kitty.fast_data_types')
        fake_fdt.GLFW_COLOR_SCHEME_DARK = 1  # type: ignore[attr-defined]
        fake_fdt.GLFW_COLOR_SCHEME_LIGHT = 2  # type: ignore[attr-defined]
        fake_kitty.fast_data_types = fake_fdt  # type: ignore[attr-defined]
        with mock.patch.dict(sys.modules, {'kitty': fake_kitty, 'kitty.fast_data_types': fake_fdt}):
            fake_fdt.glfw_get_system_color_theme = lambda: 'light'  # type: ignore[attr-defined]
            self.assertEqual(mux_theme.detect_system_theme_fast(), 'light')
            fake_fdt.glfw_get_system_color_theme = lambda: 'dark'  # type: ignore[attr-defined]
            self.assertEqual(mux_theme.detect_system_theme_fast(), 'dark')
            fake_fdt.glfw_get_system_color_theme = lambda: 'no_preference'  # type: ignore[attr-defined]
            self.assertIsNone(mux_theme.detect_system_theme_fast())
            fake_fdt.glfw_get_system_color_theme = lambda: 2  # type: ignore[attr-defined]
            self.assertEqual(mux_theme.detect_system_theme_fast(), 'light')

    def test_reload_watcher_refreshes_copied_window_watchers(self) -> None:
        w_path = os.path.realpath(os.path.join(_TESTS_DIR, '..', 'watcher.py'))
        ns_old: dict[str, object] = {}
        ns_new: dict[str, object] = {}
        exec(compile('def on_focus_change(b, w, d): pass\n', w_path, 'exec'), ns_old)
        exec(
            compile(
                'def on_focus_change(b, w, d): pass\n'
                'def on_color_scheme_preference_change(b, w, d): pass\n',
                w_path,
                'exec',
            ),
            ns_new,
        )
        other_fn = lambda b, w, d: None
        win_watchers = types.SimpleNamespace(
            on_focus_change=[ns_old['on_focus_change'], other_fn],
            on_color_scheme_preference_change=[],
        )
        new_ans = types.SimpleNamespace(
            on_focus_change=[ns_new['on_focus_change']],
            on_color_scheme_preference_change=[ns_new['on_color_scheme_preference_change']],
        )
        fake_win = types.SimpleNamespace(watchers=win_watchers)
        fake_boss = types.SimpleNamespace(all_windows=[fake_win])
        fake_gw = mock.Mock(return_value=new_ans)
        fake_gw.ans = types.SimpleNamespace()
        fake_gw.options_spec = {'kitty_mux/watcher.py': 'kitty_mux/watcher.py'}
        fake_kitty = types.ModuleType('kitty')
        fake_kitty.__path__ = []  # type: ignore[attr-defined]
        fake_boss_mod = types.ModuleType('kitty.boss')
        fake_boss_mod.Boss = object  # type: ignore[attr-defined]
        fake_const = types.ModuleType('kitty.constants')
        fake_const.config_dir = '/tmp'  # type: ignore[attr-defined]
        fake_fdt = types.ModuleType('kitty.fast_data_types')
        fake_fdt.add_timer = lambda *_a, **_k: 1  # type: ignore[attr-defined]
        fake_fdt.remove_timer = lambda *_a, **_k: None  # type: ignore[attr-defined]
        fake_fdt.focus_os_window = lambda *_a, **_k: None  # type: ignore[attr-defined]
        fake_fdt.get_options = lambda: types.SimpleNamespace()  # type: ignore[attr-defined]
        fake_fdt.get_boss = lambda: None  # type: ignore[attr-defined]
        fake_kl = types.ModuleType('kitty.launch')
        fake_kl.watcher_modules = {}  # type: ignore[attr-defined]
        fake_kw = types.ModuleType('kitty.window')
        fake_kw.global_watchers = fake_gw  # type: ignore[attr-defined]
        fake_kw.Window = object  # type: ignore[attr-defined]
        fake_utils = types.ModuleType('kitty.utils')
        fake_utils.log_error = lambda _m: None  # type: ignore[attr-defined]
        fake_utils.resolved_shell = lambda _o: ['/bin/sh']  # type: ignore[attr-defined]
        fake_notif = types.ModuleType('kitty.notifications')
        fake_notif.OnlyWhen = types.SimpleNamespace(always='always')  # type: ignore[attr-defined]
        stubs = {
            'kitty': fake_kitty,
            'kitty.boss': fake_boss_mod,
            'kitty.constants': fake_const,
            'kitty.fast_data_types': fake_fdt,
            'kitty.launch': fake_kl,
            'kitty.window': fake_kw,
            'kitty.utils': fake_utils,
            'kitty.notifications': fake_notif,
        }
        extra = {k: v for k, v in stubs.items() if k not in sys.modules}
        patch_map = dict(extra)
        patch_map['kitty.launch'] = fake_kl
        patch_map['kitty.window'] = fake_kw
        tracked = ('kitty_mux.actions_admin', 'kitty_mux.session_prefill', 'kitty_mux.watcher')
        preloaded = {k for k in tracked if k in sys.modules}
        with mock.patch.dict(sys.modules, patch_map):
            from kitty_mux import actions_admin
            with mock.patch.object(actions_admin.importlib, 'reload', side_effect=lambda m: m):
                actions_admin._reload_watcher_module(fake_boss)
        if extra:
            pkg = sys.modules.get('kitty_mux')
            for mod_name in tracked:
                if mod_name not in preloaded:
                    sys.modules.pop(mod_name, None)
                    short = mod_name.split('.', 1)[1]
                    if pkg is not None and hasattr(pkg, short):
                        delattr(pkg, short)
        self.assertEqual(win_watchers.on_focus_change, [other_fn, ns_new['on_focus_change']])
        self.assertEqual(
            win_watchers.on_color_scheme_preference_change,
            [ns_new['on_color_scheme_preference_change']],
        )


if __name__ == '__main__':
    unittest.main()
