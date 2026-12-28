"""Unit & Kitty-runtime tests for the built-in client-side Vimium link picker."""

from __future__ import annotations

import json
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
from kitty_mux import link_picker as lp
from kitty_mux import open_url as mux_open_url
from kitty_mux import registry
from kitty_mux import theme as mux_theme
from kitty_mux import tui_term

try:
    from kitty_mux import actions_admin
    from kitty_mux import watcher as mux_watcher
except ImportError:  # pragma: no cover - requires Kitty runtime on system Python
    actions_admin = None  # type: ignore[assignment]
    mux_watcher = None  # type: ignore[assignment]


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
        text: str = '',
        cols: int = 80,
        rows: int = 24,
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
        self._text = text
        self.screen = types.SimpleNamespace(columns=cols, lines=rows)
        self.child = types.SimpleNamespace(argv=list(argv or ()), cmdline=list(argv or ()))

    def tabref(self) -> Any:
        return self._tab

    def as_text(
        self,
        *,
        as_ansi: bool = False,
        add_history: bool = False,
        add_wrap_markers: bool = False,
    ) -> str:
        return self._text


class _FakeBoss:
    def __init__(
        self,
        active_window: _FakeWindow | None = None,
        active_tab: _FakeTab | None = None,
    ) -> None:
        self.active_window = active_window
        self.active_tab_manager = types.SimpleNamespace(active_tab=active_tab)
        self.window_id_map: dict[int, Any] = {}
        if active_window is not None:
            self.window_id_map[active_window.id] = active_window
        self.kitten_calls: list[tuple[Any, ...]] = []
        self.open_url_calls: list[tuple[Any, Any]] = []

    def kitten(self, *args: Any) -> None:
        self.kitten_calls.append(args)

    def open_url(self, url: Any, program: Any = None, cwd: Any = None) -> None:
        self.open_url_calls.append((url, program))


class LinkExtractionTests(unittest.TestCase):
    def test_osc8_hyperlinks_st_and_bel_and_dedup(self) -> None:
        raw = (
            'Click \x1b]8;id=a1;https://example.org/docs\x1b\\Project Docs\x1b]8;;\x1b\\ now\n'
            'Bell  \x1b]8;;https://example.org/issues/42\x07Issue 42\x1b]8;;\x07\n'
            'Again \x1b]8;;https://example.org/docs\x1b\\https://example.org/docs\x1b]8;;\x1b\\\n'
            'Noise \x1b]8;;javascript:void(0)\x1b\\Ignored\x1b]8;;\x1b\\ '
            '\x1b]8;;mailto:user@example.org\x1b\\Email\x1b]8;;\x1b\\\n'
        )
        plain, links, occs = lp.extract_positioned_links(raw, pane_width=80)
        self.assertEqual(len(plain), 4)
        self.assertEqual(plain[0], 'Click Project Docs now')
        self.assertEqual(len(links), 2)
        self.assertEqual(links[0].label, 'Project Docs')
        self.assertEqual(links[0].url, 'https://example.org/docs')
        self.assertEqual(links[1].label, 'Issue 42')
        self.assertEqual(lp.link_badge(links[1]), (' ISSUE ', 'blue'))
        # Duplicate target on row 2 shares link_idx 0 while keeping its own badged occurrence.
        self.assertEqual(len(occs), 3)
        self.assertEqual([o.link_idx for o in occs], [0, 1, 0])
        self.assertEqual((occs[0].badge_row, occs[0].badge_col), (0, 6))
        self.assertEqual((occs[0].segments[0].col_start, occs[0].segments[0].col_end), (6, 18))
        self.assertEqual((occs[2].badge_row, occs[2].badge_col), (2, 6))

    def test_osc8_soft_wrapped_across_kitty_wrap_markers(self) -> None:
        # Row 0 soft-wraps onto Row 1 (`\r` without `\n`); Row 1 ends with hard `\r\n`.
        raw = (
            '\x1b[mSee \x1b]8;;https://example.org/long\x1b\\very long link lab'
            '\r\x1b[mel across two rows\x1b]8;;\x1b\\\r\n'
            '\x1b[mPlain \x1b[4mhttps://example.com/a/very/long/path'
            '\r\x1b[m\x1b[4m/continued/here\x1b[24m done\r\n'
        )
        plain, links, occs = lp.extract_positioned_links(raw, pane_width=40, wrap_markers=True)
        self.assertEqual(len(plain), 4)
        self.assertEqual(len(links), 2)
        self.assertEqual(links[0].label, 'very long link label across two rows')
        self.assertEqual(links[0].url, 'https://example.org/long')
        self.assertEqual(len(occs[0].segments), 2)
        self.assertEqual((occs[0].segments[0].row, occs[0].segments[0].col_start), (0, 4))
        self.assertEqual((occs[0].segments[1].row, occs[0].segments[1].col_start), (1, 0))

        self.assertEqual(links[1].url, 'https://example.com/a/very/long/path/continued/here')
        self.assertEqual(len(occs[1].segments), 2)
        self.assertEqual((occs[1].badge_row, occs[1].badge_col), (2, 6))
        self.assertEqual(occs[1].segments[1].row, 3)

    def test_osc8_file_uri_and_plain_code_pointers(self) -> None:
        raw = (
            'Link \x1b]8;;file://devbox/work/proj/app.py#L42\x1b\\app.py:42\x1b]8;;\x1b\\\n'
            'See src/lib/server.rs:120-135 and ~/notes/todo.md:7 and ./Makefile\n'
            'Not a file: example.com/foo.html or foo/bar\n'
        )
        _, links, occs = lp.extract_positioned_links(raw, pane_width=100, cwd='/work/proj')
        self.assertEqual([l.kind for l in links], ['file', 'file', 'file', 'file'])
        self.assertEqual(links[0].file_path, '/work/proj/app.py')
        self.assertEqual(links[0].start_line, 42)
        self.assertEqual(lp.link_badge(links[0]), (' CODE ', 'mauve'))

        self.assertEqual(links[1].file_path, 'src/lib/server.rs')
        self.assertEqual((links[1].start_line, links[1].end_line), (120, 135))
        self.assertEqual(links[2].file_path, '~/notes/todo.md')
        self.assertEqual(links[2].start_line, 7)
        self.assertEqual(lp.link_badge(links[2]), (' DOC ', 'teal'))
        self.assertEqual(links[3].file_path, './Makefile')
        self.assertEqual(len(occs), 4)

    def test_plain_urls_balanced_parens_markdown_and_tui_soft_wrap(self) -> None:
        raw = (
            'Wiki (https://en.wikipedia.org/wiki/Python_(programming_language)).\n'
            'Check [PR 99](https://github.com/org/repo/pull/99) today.\n'
            '│ left │ https://example.org/api/v2/\n'
            '│ more │ items?page=3&sort=asc │\n'
        )
        _, links, occs = lp.extract_positioned_links(raw, pane_width=80)
        urls = [l.url for l in links]
        self.assertIn('https://en.wikipedia.org/wiki/Python_(programming_language)', urls)
        self.assertIn('https://github.com/org/repo/pull/99', urls)
        self.assertIn('https://example.org/api/v2/items?page=3&sort=asc', urls)
        pr_link = next(l for l in links if l.url.endswith('/pull/99'))
        self.assertEqual(pr_link.label, 'PR 99')
        self.assertEqual(lp.link_badge(pr_link), (' PR ', 'peach'))
        wrapped_idx = next(i for i, l in enumerate(links) if 'page=3' in l.url)
        wrapped_occ = next(o for o in occs if o.link_idx == wrapped_idx)
        self.assertEqual(len(wrapped_occ.segments), 2)

    def test_prefix_free_hints_and_bottom_up_ordering(self) -> None:
        for n in (1, 5, 24, 25, 28, 50, 600):
            codes = lp.generate_prefix_free_hints(n)
            self.assertEqual(len(codes), n)
            for i, a in enumerate(codes):
                self.assertTrue(a)
                self.assertNotIn('y', a)
                self.assertNotIn('w', a)
                for j, b in enumerate(codes):
                    if i != j:
                        self.assertFalse(b.startswith(a), f'{a!r} is prefix of {b!r} for n={n}')

        codes_28 = lp.generate_prefix_free_hints(28)
        self.assertEqual(sum(1 for c in codes_28 if len(c) == 1), 23)
        self.assertEqual(sum(1 for c in codes_28 if len(c) == 2), 5)

        links = [
            lp.LinkEntry(1, 'top', 'https://top.example'),
            lp.LinkEntry(2, 'bot-right', 'https://right.example'),
            lp.LinkEntry(3, 'bot-left', 'https://left.example'),
        ]
        occs = [
            lp.PositionedLinkOccurrence(0, 2, 5, [lp.VisualLinkSegment(2, 5, 10)]),
            lp.PositionedLinkOccurrence(1, 10, 20, [lp.VisualLinkSegment(10, 20, 25)]),
            lp.PositionedLinkOccurrence(2, 10, 4, [lp.VisualLinkSegment(10, 4, 9)]),
        ]
        lp.sort_links_bottom_up(links, occs)
        # Bottom-most row leftmost gets rank 0 ('s'), then bottom-right ('a'), then top ('d').
        self.assertEqual([l.label for l in links], ['bot-left', 'bot-right', 'top'])
        self.assertEqual([o.link_idx for o in occs], [2, 1, 0])


class LinkPickerViewAndRenderTests(unittest.TestCase):
    def _sample_state(self) -> lp.LinkPickerState:
        raw = (
            'Top https://alpha.example/one\n'
            'Mid src/app/main.py:42\n'
            'Bot \x1b]8;;https://beta.example/two\x1b\\Beta Guide\x1b]8;;\x1b\\\n'
        )
        plain, links, occs = lp.extract_positioned_links(raw, pane_width=80, cwd='/work/proj')
        return lp.LinkPickerState(cwd='/work/proj', host='local', plain_lines=plain, links=links, occurrences=occs)

    def test_hints_mode_open_copy_browser_shift_and_tab_search(self) -> None:
        st = self._sample_state()
        view = lp.LinkPickerView(st)
        self.assertEqual(view.mode, lp.MODE_HINTS)
        # Bottom-up order: Beta Guide ('s'), src/app/main.py:42 ('a'), alpha.example ('d')
        self.assertEqual(view.link_hints, ['s', 'a', 'd'])
        self.assertEqual(view.links[0].label, 'Beta Guide')
        self.assertEqual(view.links[1].file_path, 'src/app/main.py')

        # y arms CopyUrl, BS disarms without exiting
        view.handle_key('CHAR:y')
        self.assertEqual(view.action_mode, lp.ACTION_COPY_URL)
        view.handle_key('BS')
        self.assertEqual(view.action_mode, lp.ACTION_OPEN)
        self.assertFalse(view.should_quit)

        # y + s copies https://beta.example/two
        view.handle_key('CHAR:y')
        view.handle_key('CHAR:s')
        self.assertTrue(view.should_quit)
        self.assertEqual(view.result_action, {'action': 'copy', 'text': 'https://beta.example/two'})

        # Y + a copies resolved file path with line number
        view_y = lp.LinkPickerView(st)
        view_y.handle_key('CHAR:Y')
        view_y.handle_key('CHAR:a')
        self.assertEqual(view_y.result_action, {'action': 'copy', 'text': '/work/proj/src/app/main.py:42'})

        # Shift+A opens file in new window
        view_shift = lp.LinkPickerView(st)
        view_shift.handle_key('CHAR:A')
        self.assertTrue(view_shift.should_quit)
        assert view_shift.result_action is not None
        self.assertEqual(view_shift.result_action['action'], 'open_file')
        self.assertTrue(view_shift.result_action['new_window'])
        self.assertEqual(view_shift.result_action['line'], 42)

        # w + d force-opens URL in browser
        view_w = lp.LinkPickerView(st)
        view_w.handle_key('CHAR:w')
        view_w.handle_key('CHAR:d')
        self.assertEqual(view_w.result_action, {'action': 'open_url', 'url': 'https://alpha.example/one'})

        # '/' switches to list search; typing filters; Enter confirms; Tab returns to hints
        view_s = lp.LinkPickerView(st)
        view_s.handle_key('CHAR:/')
        self.assertEqual(view_s.mode, lp.MODE_LIST)
        self.assertTrue(view_s.searching)
        for ch in 'alpha':
            view_s.handle_key(f'CHAR:{ch}')
        self.assertEqual(view_s.selected, 2)
        # Emacs Ctrl+W kills query word
        view_s.handle_key('CTRL_W')
        self.assertEqual(view_s.query, '')
        view_s.handle_key('CHAR:p')
        view_s.handle_key('CHAR:y')
        view_s.handle_key('ENTER')
        self.assertFalse(view_s.searching)
        self.assertEqual(view_s.selected, 1)
        # Shift+Enter opens selected item in new window
        view_s.handle_key('SHIFT_ENTER')
        self.assertTrue(view_s.should_quit)
        assert view_s.result_action is not None
        self.assertEqual(view_s.result_action['action'], 'open_file')
        self.assertTrue(view_s.result_action['new_window'])

    def test_small_viewport_triggers_relaunch_centered_on_tab(self) -> None:
        st = self._sample_state()
        view = lp.LinkPickerView(st, can_relaunch_centered=True)
        view.viewport_size = (40, 10)
        view.handle_key('CHAR:/')
        self.assertTrue(view.should_quit)
        self.assertEqual(view.result_action, {'action': 'relaunch_centered', 'mode': 'list_search'})

    def test_badge_shifts_left_into_whitespace_without_covering_link_or_neighbors(self) -> None:
        # Row 0: col-0 link (no room), punctuation-prefixed link (no room), spaced link (1 space)
        # Row 1: indented link (3 spaces), wide-char + space + link
        raw = (
            '\x1b]8;;https://a.example\x1b\\atcol0\x1b]8;;\x1b\\ '
            '(\x1b]8;;https://b.example\x1b\\paren\x1b]8;;\x1b\\) '
            '\x1b]8;;https://c.example\x1b\\spaced\x1b]8;;\x1b\\\n'
            '   \x1b]8;;https://d.example\x1b\\indent\x1b]8;;\x1b\\ '
            '中文 \x1b]8;;https://e.example\x1b\\cjk\x1b]8;;\x1b\\\n'
        )
        plain, links, occs = lp.extract_positioned_links(raw, pane_width=80)
        st = lp.LinkPickerState(cwd='/tmp', host='local', plain_lines=plain, links=links, occurrences=occs)
        view = lp.LinkPickerView(st)
        starts = lp.compute_badge_start_cols(view, 80, 10)
        by_label = {view.links[occ.link_idx].label: (occ.badge_col, starts[i]) for i, occ in enumerate(view.occurrences)}
        # col 0 -> stays at 0
        self.assertEqual(by_label['atcol0'], (0, 0))
        # preceded by '(' -> stays at badge_col
        self.assertEqual(by_label['paren'][1], by_label['paren'][0])
        # preceded by ' ' -> shifts left by 1 into the space
        self.assertEqual(by_label['spaced'][1], by_label['spaced'][0] - 1)
        # preceded by 3 spaces -> shifts left by 1 (1-char hint) right beside link
        self.assertEqual(by_label['indent'][1], by_label['indent'][0] - 1)
        # preceded by '中文 ' -> shifts left by 1 into the space, never splitting '文'
        self.assertEqual(by_label['cjk'][1], by_label['cjk'][0] - 1)

        # Verify 2-char hints: full shift with >=2 spaces, partial shift with 1 space, no badge collision
        plain2 = ['   alpha beta', 'x y']
        links2 = [
            lp.LinkEntry(1, 'alpha', 'https://1.example'),
            lp.LinkEntry(2, 'beta', 'https://2.example'),
            lp.LinkEntry(3, 'x', 'https://3.example'),
            lp.LinkEntry(4, 'y', 'https://4.example'),
        ]
        occs2 = [
            lp.PositionedLinkOccurrence(0, 0, 3, [lp.VisualLinkSegment(0, 3, 8)]),
            lp.PositionedLinkOccurrence(1, 0, 9, [lp.VisualLinkSegment(0, 9, 13)]),
            lp.PositionedLinkOccurrence(2, 1, 0, [lp.VisualLinkSegment(1, 0, 1)]),
            lp.PositionedLinkOccurrence(3, 1, 2, [lp.VisualLinkSegment(1, 2, 3)]),
        ]
        st2 = lp.LinkPickerState(cwd='/tmp', host='local', plain_lines=plain2, links=links2, occurrences=occs2)
        view2 = lp.LinkPickerView(st2)
        # Force 2-char hint codes for all 4 links
        view2.link_hints = ['sa', 'sd', 'sf', 'sj']
        starts2 = lp.compute_badge_start_cols(view2, 40, 5)
        by_lbl2 = {view2.links[occ.link_idx].label: starts2[i] for i, occ in enumerate(view2.occurrences)}
        # 'alpha' at col 3 with 3 spaces before it -> shifts left by 2 to col 1
        self.assertEqual(by_lbl2['alpha'], 1)
        # 'beta' at col 9 with 1 space before it -> partial shift by 1 to col 8 (covers 'b' only)
        self.assertEqual(by_lbl2['beta'], 8)
        # 'x' at col 0 has 2-char badge occupying cols 0..2, so 'y' at col 2 cannot shift into col 1
        self.assertEqual(by_lbl2['x'], 0)
        self.assertEqual(by_lbl2['y'], 2)

        # HUD overlap check respects left-shifted badge column
        self.assertTrue(lp._rect_overlaps_occurrences(0, 1, 2, view2, starts2))
        self.assertFalse(lp._rect_overlaps_occurrences(0, 0, 1, view2, starts2))

    def test_cell_buffer_wide_char_safe_overwrite_and_rendering(self) -> None:
        buf = lp.CellBuffer(10, 1)
        buf.set_string(0, 0, '中文abc', 10, '\033[0m')
        # Overwriting trailing half (col 1) of '中' blanks col 0 cleanly
        buf.overwrite_ascii_cell_safely(1, 0, 's', '\033[1m')
        self.assertEqual(buf.chars[0][0], ' ')
        self.assertEqual(buf.widths[0][0], 1)
        self.assertEqual(buf.chars[0][1], 's')
        self.assertFalse(buf.skip[0][1])

        # Render both hints & list frames in dark and light themes
        st = self._sample_state()
        view = lp.LinkPickerView(st)
        for mode in (mux_theme.DARK, mux_theme.LIGHT):
            pal = lp._Palette(mode)
            hints_out = lp.render_frame(view, 90, 20, pal)
            self.assertIn('', hints_out)
            self.assertIn('', hints_out)
            view.mode = lp.MODE_LIST
            list_out = lp.render_frame(view, 90, 20, pal)
            self.assertIn('Open Link', list_out)
            self.assertIn('\033]8;;https://beta.example/two\033\\', list_out)
            view.mode = lp.MODE_HINTS

    def test_tui_term_csi_u_and_emacs_keys(self) -> None:
        dec = tui_term.IncrementalKeyDecoder()
        evs = dec.feed(b'\x01\x05\x1b\x7f\x1b[13;2u\x1b[9;2u\x1b[97:65;2u\x1b[97;1:3u')
        self.assertEqual(evs, ['CTRL_A', 'CTRL_E', 'ALT_BS', 'SHIFT_ENTER', 'SHIFT_TAB', 'CHAR:A'])


class KittyRuntimeAndDispatchTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._cfg_path = os.path.join(self._tmp.name, 'kitty_mux.toml')
        self._state_dir = os.path.join(self._tmp.name, 'state')
        os.makedirs(self._state_dir, exist_ok=True)
        self._env_patch = mock.patch.dict(
            os.environ,
            {
                'KITTY_MUX_CONFIG': self._cfg_path,
                'KITTY_MUX_STATE_DIR': self._state_dir,
            },
        )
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

    def test_config_fallback_defaults_to_builtin(self) -> None:
        self.assertEqual(mux_config.get_link_picker_fallback(), 'builtin')
        self._write_cfg('[link_picker]\nfallback = "hints"\n')
        self.assertEqual(mux_config.get_link_picker_fallback(), 'hints')
        self._write_cfg('[link_picker]\nfallback = "none"\n')
        self.assertEqual(mux_config.get_link_picker_fallback(), 'none')

    def test_real_kitty_screen_osc8_and_wrap_capture(self) -> None:
        try:
            from kitty_tests.base import parse_bytes
            from kitty_tests.screen import TestScreen
            from kitty.window import as_text as win_as_text
        except ImportError:
            self.skipTest('requires Kitty runtime')

        ts = TestScreen()
        ts.setUp()
        sc = ts.create_screen(cols=40, lines=6, scrollback=50)
        parse_bytes(
            sc,
            (
                b'A \x1b]8;;https://example.org/osc8\x1b\\Click Me\x1b]8;;\x1b\\\r\n'
                b'B \x1b]8;;https://example.org/wrap\x1b\\wrapped osc8 label spanning across width\x1b]8;;\x1b\\\r\n'
                b'C https://example.net/very/long/url/that/wraps/across/lines\r\n'
            ),
        )
        raw = win_as_text(sc, as_ansi=True, add_history=False, add_wrap_markers=True)
        plain, links, occs = lp.extract_positioned_links(raw, pane_width=sc.columns, wrap_markers=True)
        self.assertEqual(len(plain), 6)
        self.assertEqual(
            [l.url for l in links],
            [
                'https://example.org/osc8',
                'https://example.org/wrap',
                'https://example.net/very/long/url/that/wraps/across/lines',
            ],
        )
        self.assertEqual(links[0].label, 'Click Me')
        self.assertEqual(links[1].label, 'wrapped osc8 label spanning across width')
        self.assertEqual(len(occs), 3)
        self.assertEqual((occs[0].badge_row, occs[0].badge_col), (0, 2))
        self.assertEqual(len(occs[1].segments), 2)
        self.assertEqual(len(occs[2].segments), 2)

    @unittest.skipIf(actions_admin is None, 'requires Kitty runtime')
    def test_builtin_link_picker_dispatches_on_unmatched_remote_and_local_hosts(self) -> None:
        self._write_cfg(
            """
[link_picker]
fallback = "builtin"
[link_picker.hosts]
"special.example" = "~/.local/bin/custom-picker --direct {session}"
[link_picker.modes]
"special.example" = "overlay"
"""
        )
        tab = _FakeTab(tab_id=5, session_name='kmux_ws_box_w1')
        screen_txt = (
            '\x1b[mOpen \x1b]8;;https://example.org/home\x1b\\Home\x1b]8;;\x1b\\\r\n'
            '\x1b[mFile src/main.py:12\r\n'
        )
        win = _FakeWindow(31, text=screen_txt, tab=tab, os_window_id=1)
        boss = _FakeBoss(active_window=win, active_tab=tab)
        launched = _FakeWindow(88, tab=tab, os_window_id=1)

        with (
            mock.patch.object(
                actions_admin.shpool_state,
                'detect_remote_context',
                return_value={'host': 'box.example.com', 'session': 'kmux_w1_p1', 'cwd': '/srv/app'},
            ),
            mock.patch.object(
                actions_admin.shpool_state,
                'get_workspace_for_window',
                return_value={'host': 'box.example.com', 'ws_id': 'w1', 'ws_name': 'app'},
            ),
            mock.patch.object(actions_admin.telemetry, 'resolve_window_cwd', return_value='/srv/app'),
            mock.patch.object(actions_admin.shpool_state, 'tab_session_name', return_value='kmux_ws_box_w1'),
            mock.patch.object(ctl_server, '_invoke_kitty_launch', return_value=launched) as mock_launch,
            mock.patch.object(actions_admin.subprocess, 'Popen') as mock_popen,
        ):
            actions_admin.handle_link_picker(['kitten.py', 'link_picker'], 31, boss, win, tab)

        mock_popen.assert_not_called()
        mock_launch.assert_called_once()
        launch_args = mock_launch.call_args[0][1]
        self.assertIn('--type=overlay', launch_args)
        self.assertIn('--var=kmux_aux_role=link_picker', launch_args)
        self.assertIn('--var=kmux_lp_host=box.example.com', launch_args)
        self.assertIn('--var=kmux_lp_source=31', launch_args)
        self.assertIn('--state-file', launch_args)
        self.assertIn('--action-file', launch_args)
        self.assertTrue(any(os.path.basename(str(a)) == 'link_picker.py' for a in launch_args))

        # Inspect serialized state file to verify OSC 8 + file link were persisted cleanly
        sf_idx = launch_args.index('--state-file') + 1
        with open(launch_args[sf_idx], encoding='utf-8') as f:
            state_data = json.load(f)
        self.assertEqual(state_data['host'], 'box.example.com')
        self.assertEqual(state_data['cwd'], '/srv/app')
        self.assertEqual([l['url'] for l in state_data['links']], [
            'https://example.org/home',
            'file:///srv/app/src/main.py#L12',
        ])

        # Registry treats the link_picker overlay as transient
        launched.user_vars['kmux_aux_role'] = 'link_picker'
        self.assertTrue(registry.is_transient_ui_overlay(launched, tab=tab))

    @unittest.skipIf(actions_admin is None, 'requires Kitty runtime')
    def test_explicit_builtin_host_value_and_watcher_local_file_and_relaunch(self) -> None:
        self._write_cfg(
            """
[link_picker]
fallback = "none"
[link_picker.hosts]
"local" = "builtin"
"""
        )
        tab = _FakeTab(tab_id=9, session_name='kmux_ws_local_w1')
        win = _FakeWindow(60, text='\x1b[mVisit https://example.org/local\r\n', tab=tab)
        boss = _FakeBoss(active_window=win, active_tab=tab)
        launched = _FakeWindow(61, tab=tab)

        with (
            mock.patch.object(
                actions_admin.shpool_state,
                'detect_remote_context',
                return_value={'host': 'local', 'session': '', 'cwd': self._tmp.name},
            ),
            mock.patch.object(actions_admin.shpool_state, 'get_workspace_for_window', return_value=None),
            mock.patch.object(actions_admin.telemetry, 'resolve_window_cwd', return_value=self._tmp.name),
            mock.patch.object(ctl_server, '_invoke_kitty_launch', return_value=launched) as mock_launch,
        ):
            actions_admin.handle_link_picker(['kitten.py', 'link_picker'], 60, boss, win, tab)
        mock_launch.assert_called_once()

        # Local open_file opens editor overlay for code file and OS opener for image file
        sample_py = os.path.join(self._tmp.name, 'hello.py')
        sample_png = os.path.join(self._tmp.name, 'shot.png')
        with open(sample_py, 'w', encoding='utf-8') as f:
            f.write('print(1)\n')
        with open(sample_png, 'wb') as f:
            f.write(b'\x89PNG')

        act_py = os.path.join(self._state_dir, 'act_py.json')
        with open(act_py, 'w', encoding='utf-8') as f:
            json.dump({'action': 'open_file', 'path': 'hello.py', 'line': 1, 'new_window': False, 'cwd': self._tmp.name}, f)
        ov_py = _FakeWindow(62, tab=tab, user_vars={'kmux_lp_action': act_py, 'kmux_lp_source': '60', 'kmux_lp_host': 'local', 'kmux_lp_cwd': self._tmp.name})
        with (
            mock.patch.object(mux_watcher, 'add_timer', side_effect=lambda fn, *_a, **_kw: fn()),
            mock.patch.object(ctl_server, '_invoke_kitty_launch', return_value=_FakeWindow(63, tab=tab)) as mock_ed_launch,
        ):
            mux_watcher._consume_link_picker_action(boss, ov_py, quitting=False)
        mock_ed_launch.assert_called_once()
        ed_args = mock_ed_launch.call_args[0][1]
        self.assertIn('--type=overlay', ed_args)
        self.assertIn('+1', ed_args)
        self.assertIn(os.path.normpath(sample_py), ed_args)

        act_png = os.path.join(self._state_dir, 'act_png.json')
        with open(act_png, 'w', encoding='utf-8') as f:
            json.dump({'action': 'open_file', 'path': 'shot.png', 'line': None, 'new_window': False, 'cwd': self._tmp.name}, f)
        ov_png = _FakeWindow(64, tab=tab, user_vars={'kmux_lp_action': act_png, 'kmux_lp_source': '60', 'kmux_lp_host': 'local', 'kmux_lp_cwd': self._tmp.name})
        with mock.patch.object(mux_watcher, 'add_timer', side_effect=lambda fn, *_a, **_kw: fn()):
            mux_watcher._consume_link_picker_action(boss, ov_png, quitting=False)
        self.assertEqual(boss.open_url_calls[-1][0], f'file://{os.path.normpath(sample_png)}')

        # relaunch_centered preserves state_file and invokes launch_builtin_link_picker(centered=True)
        act_rel = os.path.join(self._state_dir, 'act_rel.json')
        st_rel = os.path.join(self._state_dir, 'st_rel.json')
        with open(act_rel, 'w', encoding='utf-8') as f:
            json.dump({'action': 'relaunch_centered', 'mode': 'list_search'}, f)
        with open(st_rel, 'w', encoding='utf-8') as f:
            f.write('{}')
        ov_rel = _FakeWindow(
            65,
            tab=tab,
            user_vars={
                'kmux_lp_action': act_rel,
                'kmux_lp_state': st_rel,
                'kmux_lp_source': '60',
                'kmux_lp_host': 'local',
                'kmux_lp_cwd': self._tmp.name,
            },
        )
        with (
            mock.patch.object(mux_watcher, 'add_timer', side_effect=lambda fn, *_a, **_kw: fn()),
            mock.patch.object(actions_admin, 'launch_builtin_link_picker') as mock_relaunch,
        ):
            mux_watcher._consume_link_picker_action(boss, ov_rel, quitting=False)
        self.assertTrue(os.path.exists(st_rel))
        mock_relaunch.assert_called_once()
        self.assertTrue(mock_relaunch.call_args.kwargs['centered'])
        self.assertEqual(mock_relaunch.call_args.kwargs['initial_mode'], 'list_search')
        self.assertEqual(mock_relaunch.call_args.kwargs['state_file'], st_rel)

    def test_pty_end_to_end_cli_execution(self) -> None:
        import fcntl
        import pty
        import select
        import struct
        import subprocess
        import termios
        import time

        raw = (
            'Top https://alpha.example/one\n'
            'Bot \x1b]8;;https://beta.example/osc8\x1b\\Beta Link\x1b]8;;\x1b\\\n'
        )
        cap_path = os.path.join(self._tmp.name, 'cap.ansi')
        act_path = os.path.join(self._tmp.name, 'act.json')
        with open(cap_path, 'w', encoding='utf-8') as f:
            f.write(raw)

        master, slave = pty.openpty()
        try:
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack('HHHH', 24, 80, 0, 0))
            script = os.path.join(os.path.dirname(_TESTS_DIR), 'link_picker.py')
            from kitty_mux import panel_proto
            py_bin = panel_proto.find_python()
            proc = subprocess.Popen(
                [py_bin, script, '--action-file', act_path, '--cwd', self._tmp.name, cap_path],
                stdin=slave,
                stdout=slave,
                stderr=slave,
                close_fds=True,
            )
            os.close(slave)
            slave = -1

            # Wait for the full initial synchronized frame (`\x1b[?2026l`), then press 's'
            chunks = bytearray()
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and b'\x1b[?2026l' not in chunks:
                r, _, _ = select.select([master], [], [], 0.2)
                if r:
                    chunks.extend(os.read(master, 65536))
            os.write(master, b's')
            proc.wait(timeout=5.0)
            while True:
                r, _, _ = select.select([master], [], [], 0.05)
                if not r:
                    break
                try:
                    data = os.read(master, 65536)
                except OSError:
                    break
                if not data:
                    break
                chunks.extend(data)
            self.assertEqual(proc.returncode, 0)
            # Space before 'Beta Link' allows placing the 's' badge to the left without covering 'B'
            self.assertIn(b'Beta Link', bytes(chunks))
            with open(act_path, encoding='utf-8') as f:
                act = json.load(f)
            self.assertEqual(act['action'], 'open_url')
            self.assertEqual(act['url'], 'https://beta.example/osc8')
        finally:
            if slave >= 0:
                os.close(slave)
            os.close(master)

    @unittest.skipIf(actions_admin is None, 'requires Kitty runtime')
    def test_builtin_link_picker_shows_pill_when_no_links_on_screen(self) -> None:
        tab = _FakeTab()
        win = _FakeWindow(44, text='\x1b[mjust plain text without urls\r\n', tab=tab)
        boss = _FakeBoss(active_window=win, active_tab=tab)
        from kitty_mux import tab_bar

        with (
            mock.patch.object(
                actions_admin.shpool_state,
                'detect_remote_context',
                return_value={'host': 'local', 'session': '', 'cwd': '/tmp'},
            ),
            mock.patch.object(actions_admin.shpool_state, 'get_workspace_for_window', return_value=None),
            mock.patch.object(actions_admin.telemetry, 'resolve_window_cwd', return_value='/tmp'),
            mock.patch.object(ctl_server, '_invoke_kitty_launch') as mock_launch,
            mock.patch.object(tab_bar, 'show_transient_pill') as mock_pill,
        ):
            actions_admin.handle_link_picker(['kitten.py', 'link_picker'], 44, boss, win, tab)

        mock_launch.assert_not_called()
        mock_pill.assert_called_once()
        self.assertIn('No links', mock_pill.call_args[0][0])

    @unittest.skipIf(mux_watcher is None, 'requires Kitty runtime')
    def test_watcher_consumes_open_url_and_remote_open_file_actions(self) -> None:
        tab = _FakeTab()
        src_win = _FakeWindow(50, tab=tab)
        boss = _FakeBoss(active_window=src_win, active_tab=tab)

        # 1. open_url action routes via open_url.open_url_for_window and removes temp files
        act_path = os.path.join(self._state_dir, 'act1.json')
        st_path = os.path.join(self._state_dir, 'st1.json')
        with open(act_path, 'w', encoding='utf-8') as f:
            json.dump({'action': 'open_url', 'url': 'https://example.org/docs'}, f)
        with open(st_path, 'w', encoding='utf-8') as f:
            f.write('{}')

        ov_win = _FakeWindow(
            51,
            tab=tab,
            user_vars={
                'kmux_lp_action': act_path,
                'kmux_lp_state': st_path,
                'kmux_lp_source': '50',
                'kmux_lp_host': 'box.example.com',
                'kmux_lp_cwd': '/srv/app',
            },
        )
        with (
            mock.patch.object(mux_watcher, 'add_timer', side_effect=lambda fn, *_a, **_kw: fn()),
            mock.patch.object(mux_open_url, 'open_url_for_window') as mock_open,
        ):
            mux_watcher._consume_link_picker_action(boss, ov_win, quitting=False)

        self.assertFalse(os.path.exists(act_path))
        self.assertFalse(os.path.exists(st_path))
        mock_open.assert_called_once_with(boss, src_win, 'https://example.org/docs')

        # 2. open_file on remote host invokes ctl_server._op_launch (new_tab when Shift held)
        act_path2 = os.path.join(self._state_dir, 'act2.json')
        with open(act_path2, 'w', encoding='utf-8') as f:
            json.dump({
                'action': 'open_file',
                'path': 'src/main.py',
                'line': 42,
                'new_window': True,
                'cwd': '/srv/app',
            }, f)
        ov_win2 = _FakeWindow(
            52,
            tab=tab,
            user_vars={
                'kmux_lp_action': act_path2,
                'kmux_lp_source': '50',
                'kmux_lp_host': 'box.example.com',
                'kmux_lp_cwd': '/srv/app',
            },
        )
        with (
            mock.patch.object(mux_watcher, 'add_timer', side_effect=lambda fn, *_a, **_kw: fn()),
            mock.patch.object(
                mux_watcher.shpool_state,
                'detect_remote_context',
                return_value={'host': 'box.example.com', 'session': 'kmux_w1_p1', 'cwd': '/srv/app'},
            ),
            mock.patch.object(
                mux_watcher.shpool_state,
                'get_workspace_for_window',
                return_value={'host': 'box.example.com', 'ws_id': 'w1', 'ws_name': 'app'},
            ),
            mock.patch.object(ctl_server, '_op_launch', return_value={'ok': True}) as mock_op,
        ):
            mux_watcher._consume_link_picker_action(boss, ov_win2, quitting=False)

        mock_op.assert_called_once()
        _b, call_host, call_op, call_req = mock_op.call_args[0]
        self.assertEqual(call_host, 'box.example.com')
        self.assertEqual(call_op, 'new_tab')
        self.assertEqual(call_req['cwd'], '/srv/app')
        self.assertEqual(call_req['title'], 'main.py')
        self.assertIn('+42 ', call_req['cmd'][2])
        self.assertIn('src/main.py', call_req['cmd'][2])


if __name__ == '__main__':
    unittest.main()
