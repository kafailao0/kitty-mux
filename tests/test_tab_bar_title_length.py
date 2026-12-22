"""Unit tests for tab label truncation and `tab_title_max_length` handling in `tab_bar`."""

from __future__ import annotations

from contextlib import contextmanager
import os
import sys
import types
import unittest
from typing import Any, Iterator
from unittest import mock

_PKG_DIR = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
_PKG_PARENT = os.path.dirname(_PKG_DIR)
if _PKG_PARENT not in sys.path:
    sys.path.insert(0, _PKG_PARENT)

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
        yield tab_bar
    if extra and not had_tb:
        sys.modules.pop('kitty_mux.tab_bar', None)
        pkg = sys.modules.get('kitty_mux')
        if pkg is not None and hasattr(pkg, 'tab_bar'):
            delattr(pkg, 'tab_bar')


class _FakeScreen:
    def __init__(self, columns: int = 120) -> None:
        self.columns = columns
        self.cursor = types.SimpleNamespace(x=0, fg=0, bg=0, bold=False, italic=False)
        self.drawn: list[str] = []

    def draw(self, text: str) -> None:
        self.drawn.append(text)
        self.cursor.x += tui_term.display_width(text)


def _tab_info(label: str, *, pin_icon: str = '') -> dict[str, Any]:
    return {
        'label': label,
        'pin_icon': pin_icon,
        'pin_badge': '',
        'tab_badge': '',
        'notify_priority': '',
        'notify_suppress': False,
        'notify_always': False,
        'is_zoomed': False,
        'has_overlay': False,
        'has_bell': False,
        'has_alert_agent': False,
        'has_unread_notif': False,
        'agent_icons': '',
    }


def _tab_data(is_active: bool = False) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        tab_id=1,
        title='example',
        layout_name='splits',
        num_windows=1,
        needs_attention=False,
        is_active=is_active,
        has_activity_since_last_focus=False,
    )


class TestTabBarTitleLength(unittest.TestCase):
    def test_truncate_tab_label_handles_width_and_trailing_space(self) -> None:
        with _with_tab_bar() as tab_bar:
            self.assertEqual(tab_bar._truncate_tab_label('short', 16), 'short')
            self.assertEqual(tab_bar._truncate_tab_label('exact-sixteen-ch', 16), 'exact-sixteen-ch')
            self.assertEqual(tab_bar._truncate_tab_label('Project Beta Gamma', 16), 'Project Beta Ga…')
            self.assertEqual(tab_bar._truncate_tab_label('\uf15c Project Beta Gamma', 16), '\uf15c Project Beta…')
            self.assertEqual(tab_bar._truncate_tab_label('   ', 2), '…')
            self.assertEqual(tab_bar._truncate_tab_label('abcdef', 1), '…')
            self.assertEqual(tab_bar._truncate_tab_label('abcdef', 0), '')
            wide = tab_bar._truncate_tab_label('日本語テスト文書タイトル', 10)
            self.assertTrue(wide.endswith('…'))
            self.assertLessEqual(tui_term.display_width(wide), 10)

    def test_draw_tab_honors_max_tab_title_length_when_positive(self) -> None:
        long_label = '\U000f0219 Quarterly Planning Overview'
        snap = {
            'is_overlay_panel_os_win': False,
            'kb_mode': '',
            'chip_accent': 0,
        }
        with _with_tab_bar() as tab_bar:
            with mock.patch.object(tab_bar, 'sync_theme'), \
                 mock.patch.object(tab_bar, '_bar_bg', return_value=0), \
                 mock.patch.object(tab_bar, '_build_os_window_snapshot', return_value=snap), \
                 mock.patch.object(tab_bar, '_draw_left_chips'), \
                 mock.patch.object(tab_bar, '_draw_right_tray'), \
                 mock.patch.object(tab_bar, '_tab_summary', return_value=_tab_info(long_label)):
                # Default 0 leaves the label uncapped when the tab bar has room.
                scr_uncapped = _FakeScreen()
                dd_zero = types.SimpleNamespace(os_window_id=1, max_tab_title_length=0)
                tab_bar.draw_tab(dd_zero, scr_uncapped, _tab_data(), 0, 80, 1, True, types.SimpleNamespace(for_layout=False))
                self.assertIn(long_label, ''.join(scr_uncapped.drawn))

                # Positive tab_title_max_length caps the rendered label even with ample max_tab_length.
                scr_capped = _FakeScreen()
                dd_cap = types.SimpleNamespace(os_window_id=1, max_tab_title_length=16)
                tab_bar.draw_tab(dd_cap, scr_capped, _tab_data(), 0, 80, 1, True, types.SimpleNamespace(for_layout=False))
                rendered = ''.join(scr_capped.drawn)
                self.assertIn('\U000f0219 Quarterly Pla…', rendered)
                self.assertNotIn('Overview', rendered)

                # Crowded tab bar budget (< max_tab_title_length) still wins.
                scr_narrow = _FakeScreen()
                tab_bar.draw_tab(dd_cap, scr_narrow, _tab_data(), 0, 14, 1, True, types.SimpleNamespace(for_layout=False))
                narrow_rendered = ''.join(scr_narrow.drawn)
                self.assertIn('\U000f0219 Quart…', narrow_rendered)

    def test_pinned_tab_ignores_max_tab_title_length(self) -> None:
        with _with_tab_bar() as tab_bar:
            scr = _FakeScreen()
            tab_bar._draw_single_tab_pill(
                scr,
                0,
                _tab_data(),
                1,
                80,
                _tab_info('long pinned label', pin_icon='\uf0e0'),
                kb_mode='',
                chip_accent=tab_bar.C_TEAL,
                max_title_length=1,
            )
            self.assertIn('\uf0e0', ''.join(scr.drawn))
            self.assertNotIn('…', ''.join(scr.drawn))


if __name__ == '__main__':
    unittest.main()
