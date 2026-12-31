"""Tests for `kmux split --zoom`, unzoom-on-close while zoomed, and `kmux focus` in zoomed tabs."""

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

from kitty_mux import (
    ctl_server,
    kmux_ctl,
    registry,
    state as shpool_state,
    ws_sync,
)


class _MiniPair:
    def __init__(self, horizontal: bool = False, bias: float = 0.5) -> None:
        self.horizontal = horizontal
        self.bias = bias
        self.one: object = None
        self.two: object = None

    def pair_for_window(self, gid: int) -> '_MiniPair | None':
        if self.one == gid or self.two == gid:
            return self
        for ch in (self.one, self.two):
            if isinstance(ch, _MiniPair):
                hit = ch.pair_for_window(gid)
                if hit is not None:
                    return hit
        return None

    def parent(self, root: '_MiniPair') -> '_MiniPair | None':
        if root is self:
            return None
        if root.one is self or root.two is self:
            return root
        for ch in (root.one, root.two):
            if isinstance(ch, _MiniPair):
                hit = self.parent(ch)
                if hit is not None:
                    return hit
        return None


class _FakeWindowList(list):
    def __init__(self, groups: list[list[object]] | None = None) -> None:
        self._groups: list[list[object]] = [list(g) for g in (groups or [])]
        super().__init__([w for g in self._groups for w in g])

    def _sync_flat(self) -> None:
        self[:] = [w for g in self._groups for w in g]

    def windows_in_group_of(self, win: object) -> list[object]:
        wid = getattr(win, 'id', None)
        for g in self._groups:
            for item in g:
                if item is win or (wid is not None and getattr(item, 'id', None) == wid):
                    return list(g)
        return [win] if win in self else []

    def add_window(self, win: object, *, overlay_for: int | None = None) -> None:
        if overlay_for is not None:
            for g in self._groups:
                if any(getattr(w, 'id', None) == overlay_for for w in g):
                    g.append(win)
                    self._sync_flat()
                    return
        self._groups.append([win])
        self._sync_flat()

    def remove_window(self, win: object) -> object | None:
        wid = getattr(win, 'id', None)
        for g in list(self._groups):
            for idx, item in enumerate(g):
                if item is win or (wid is not None and getattr(item, 'id', None) == wid):
                    g.pop(idx)
                    if not g:
                        self._groups.remove(g)
                        self._sync_flat()
                        return self[-1] if self else None
                    self._sync_flat()
                    return g[-1]
        return None


class _FakeWin:
    def __init__(
        self,
        wid: int,
        *,
        os_window_id: int = 1,
        session_name: str = 'devbox:w1',
        user_vars: dict[str, str] | None = None,
        lines: int = 40,
        columns: int = 120,
    ) -> None:
        self.id = wid
        self.os_window_id = os_window_id
        self.created_in_session_name = session_name
        self.destroyed = False
        self.user_vars: dict[str, str] = dict(user_vars or {})
        self.actions_on_removal: list[object] = []
        self.screen = types.SimpleNamespace(lines=lines, columns=columns)
        self.tabref = lambda: None


class _FakeSplitsLayout:
    name = 'splits'

    def __init__(self, pairs_root: _MiniPair | None = None, tab_rows: int = 80) -> None:
        self.pairs_root = pairs_root or _MiniPair(horizontal=False)
        self.tab_rows = tab_rows

    def bias_increment_for_cell(self, _windows: object, _is_horiz: bool) -> float:
        return 1.0 / float(self.tab_rows)


class _FakeTab:
    def __init__(
        self,
        tid: int,
        windows: list[_FakeWin],
        *,
        session_name: str = 'devbox:w1',
        layout_name: str = 'splits:split_axis=vertical',
        enabled_layouts: list[str] | None = None,
        splits_layout: _FakeSplitsLayout | None = None,
    ) -> None:
        self.id = tid
        self.name = ''
        self.title = ''
        self.created_in_session_name = session_name
        self.windows = _FakeWindowList([[w] for w in windows])
        self.active_window: _FakeWin | None = windows[0] if windows else None
        self.enabled_layouts: list[str] = list(
            enabled_layouts if enabled_layouts is not None else ['splits:split_axis=vertical', 'stack']
        )
        self._current_layout_name = layout_name
        self._last_used_layout = 'splits:split_axis=vertical' if layout_name.startswith('stack') else ''
        self._splits_layout = splits_layout or _FakeSplitsLayout()
        self._stack_layout = types.SimpleNamespace(name='stack')
        self.current_layout: object = (
            self._stack_layout if layout_name.startswith('stack') else self._splits_layout
        )
        self.allow_relayouts = True
        self.layout_history: list[str] = []
        self.relayout_events: list[str] = []
        self.layout_actions: list[tuple[str, tuple[object, ...]]] = []
        for w in windows:
            w.tabref = lambda _t=self: _t

    def relayout(self) -> None:
        if not self.allow_relayouts:
            return
        cur = self._current_layout_name.split(':', 1)[0]
        self.relayout_events.append(cur)
        if cur == 'splits' and self._splits_layout.pairs_root is not None:
            win_map = {w.id: w for w in self.windows if not w.destroyed}

            def _apply(node: object, h: int) -> None:
                if isinstance(node, int):
                    w = win_map.get(node)
                    if w is not None:
                        w.screen.lines = max(1, h)
                    return
                if isinstance(node, _MiniPair):
                    if not node.horizontal:
                        r1 = max(1, int(round(h * node.bias)))
                        _apply(node.one, r1)
                        _apply(node.two, max(1, h - r1))
                    else:
                        _apply(node.one, h)
                        _apply(node.two, h)

            if self._splits_layout.pairs_root.one is not None:
                _apply(self._splits_layout.pairs_root, self._splits_layout.tab_rows)

    def goto_layout(self, name: str) -> None:
        cand = name.strip().lower()
        matched = ''
        for el in self.enabled_layouts:
            if el == cand or el.split(':', 1)[0] == cand:
                matched = el
                break
        if not matched:
            return
        self._last_used_layout = self._current_layout_name
        self._current_layout_name = matched
        self.current_layout = (
            self._stack_layout if matched.split(':', 1)[0] == 'stack' else self._splits_layout
        )
        self.layout_history.append(matched)
        self.relayout()

    def layout_action(self, action_name: str, args: tuple[object, ...]) -> None:
        self.layout_actions.append((action_name, tuple(args)))
        self.relayout()

    def set_active_window(self, win: object) -> None:
        if isinstance(win, int):
            win = next((w for w in self.windows if getattr(w, 'id', None) == win), None)
        if win is not None:
            self.active_window = win  # type: ignore[assignment]

    def add_split_window(self, win: _FakeWin, *, keep_focus: bool = False) -> None:
        self.windows.add_window(win)
        win.tabref = lambda _t=self: _t
        if not keep_focus:
            self.active_window = win
        self.relayout()

    def remove_window(self, win: _FakeWin, destroy: bool = True, do_post_removal_update: bool = True) -> None:
        fallback = self.windows.remove_window(win)
        if self.active_window is win:
            self.active_window = fallback  # type: ignore[assignment]
        if do_post_removal_update:
            self.relayout()


class _FakeTM:
    def __init__(self, os_window_id: int, tabs: list[_FakeTab], active_tab: _FakeTab | None = None) -> None:
        self.os_window_id = os_window_id
        self.tabs = list(tabs)
        self.active_tab = active_tab or (tabs[0] if tabs else None)
        self.dirty_count = 0

    def set_active_tab(self, tab: _FakeTab) -> None:
        self.active_tab = tab

    def mark_tab_bar_dirty(self) -> None:
        self.dirty_count += 1


class _FakeBoss:
    def __init__(self, tms: list[_FakeTM], active_window: _FakeWin | None = None) -> None:
        self.all_tab_managers = list(tms)
        self.os_window_map = {tm.os_window_id: tm for tm in tms}
        self.window_id_map: dict[int, _FakeWin] = {}
        for tm in tms:
            for t in tm.tabs:
                for w in t.windows:
                    self.window_id_map[w.id] = w
        self.active_window = active_window
        self.active_tab_manager = tms[0] if tms else None


def _fake_fdt_focus(focused: list[int]) -> dict[str, object]:
    fake_fdt = types.ModuleType('kitty.fast_data_types')
    fake_fdt.focus_os_window = lambda wid: focused.append(int(wid))
    extra: dict[str, object] = {'kitty.fast_data_types': fake_fdt}
    if 'kitty' not in sys.modules:
        fk = types.ModuleType('kitty')
        fk.__path__ = []
        extra['kitty'] = fk
    return extra


def _simulate_kitty_close_window(boss: _FakeBoss, tab: _FakeTab, win: _FakeWin) -> None:
    """Mirror Kitty's Boss.on_child_death ordering: destroy/on_close -> remove_window -> actions_on_removal."""
    boss.window_id_map.pop(win.id, None)
    win.destroyed = True
    ctl_server.notify_window_closed(win)
    ctl_server.on_window_closed(boss, win)
    tab.remove_window(win, destroy=True, do_post_removal_update=True)
    for cb in list(win.actions_on_removal):
        cb(win)
    win.actions_on_removal.clear()
    registry.unregister_pane(win.id)


class TestSplitZoomCLI(unittest.TestCase):
    def test_cli_parses_split_zoom_and_version(self) -> None:
        captured: list[dict[str, object]] = []

        def fake_rpc(req: dict[str, object], timeout: float = 18.0) -> dict[str, object]:
            captured.append(dict(req))
            return {'ok': True, 'window_id': 55, 'session': 'kmux_w1_p3'}

        with mock.patch.object(kmux_ctl, '_rpc_call', side_effect=fake_rpc), \
             contextlib.redirect_stdout(io.StringIO()):
            rc1 = kmux_ctl.main([
                'split', '--dir', 'down', '--target', 'kmux_w1_p1',
                '--bias', '50', '--tab-bias', '--zoom', '--json', '--', 'nvim', 'main.py',
            ])
            rc2 = kmux_ctl.main([
                'split', '--edge', 'bottom', '--bias', '85', '--zoom', '--dont-take-focus',
                '--json', '--', 'nvim', 'a.py',
            ])
            rc3 = kmux_ctl.main(['split', '--dir', 'right', '--json'])

        self.assertEqual([rc1, rc2, rc3], [0, 0, 0])
        self.assertTrue(captured[0]['zoom'])
        self.assertTrue(captured[0]['tab_bias'])
        self.assertEqual(captured[0]['bias'], 50)
        self.assertEqual(captured[0]['target'], 'kmux_w1_p1')
        self.assertEqual(captured[0]['cmd'], ['nvim', 'main.py'])

        self.assertTrue(captured[1]['zoom'])
        self.assertTrue(captured[1]['dont_take_focus'])
        self.assertEqual(captured[1]['edge'], 'bottom')
        self.assertEqual(captured[1]['bias'], 85)

        self.assertFalse(captured[2]['zoom'])

        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as cm:
            kmux_ctl.main(['--version'])
        self.assertEqual(cm.exception.code, 0)
        self.assertEqual(out.getvalue().strip(), f'kmux {kmux_ctl.KMUX_CTL_VERSION}')


class TestSplitZoomServer(unittest.TestCase):
    def setUp(self) -> None:
        registry.reset_for_tests(disable_snapshots=True)
        ctl_server.reset_for_tests()

    def tearDown(self) -> None:
        ctl_server.reset_for_tests()
        registry.reset_for_tests(disable_snapshots=True)

    def test_split_zoom_with_tab_bias_minimizes_relayouts_and_syncs_on_unzoom(self) -> None:
        # Layout: top drawer (w1, 14% height) above sibling worker (w2)
        root = _MiniPair(horizontal=False, bias=0.14)
        root.one = 1
        root.two = 2
        splits_layout = _FakeSplitsLayout(pairs_root=root, tab_rows=80)

        w1 = _FakeWin(1, user_vars={'kmux_aux_pane': '1', 'shpool_session': 'kmux_w1_p1'})
        w2 = _FakeWin(2, user_vars={'shpool_session': 'kmux_w1_p2'})
        tab = _FakeTab(10, [w1, w2], splits_layout=splits_layout)
        tab.relayout()
        tab.relayout_events.clear()

        tm = _FakeTM(1, [tab], active_tab=tab)
        boss = _FakeBoss([tm], active_window=w1)
        registry.register_pane(1, host='devbox', session='kmux_w1_p1', ws_id='w1', ws_name='main', ctl_host='devbox')
        registry.register_pane(2, host='devbox', session='kmux_w1_p2', ws_id='w1', ws_name='main', ctl_host='devbox')

        w3 = _FakeWin(3, user_vars={'shpool_session': 'kmux_w1_p3'}, lines=24)

        def fake_launch(_boss: object, _args: list[str], **_kw: object) -> _FakeWin:
            # Mirror Kitty Splits.add_window replacing w1 leaf with Pair(w1, w3)
            inner = _MiniPair(horizontal=False, bias=0.5)
            inner.one = 1
            inner.two = 3
            root.one = inner
            tab.add_split_window(w3, keep_focus=False)
            boss.window_id_map[3] = w3
            return w3

        focused: list[int] = []
        with mock.patch.dict(sys.modules, _fake_fdt_focus(focused)), \
             mock.patch.object(ctl_server, '_invoke_kitty_launch', side_effect=fake_launch), \
             mock.patch.object(ws_sync, 'schedule_save'):
            res = ctl_server._op_launch(
                boss,
                'devbox',
                'split',
                {
                    'dir': 'down',
                    'target': 'kmux_w1_p1',
                    'bias': 50,
                    'tab_bias': True,
                    'zoom': True,
                    'ephemeral': True,
                    'cmd': ['nvim', 'file.py'],
                },
            )

        self.assertTrue(res['ok'])
        self.assertEqual(res['window_id'], 3)
        self.assertTrue(tab.allow_relayouts)
        self.assertEqual(tab._current_layout_name, 'stack')
        self.assertEqual(tab._last_used_layout, 'splits:split_axis=vertical')
        self.assertIs(tab.active_window, w3)
        # Sibling panes had ZERO intermediate splits relayouts; only 1 final relayout in stack!
        self.assertEqual(tab.relayout_events, ['stack'])
        # Underlying Splits pairs_root was rotated to (w1, (w3, w2)) with analytic 50/86 bias
        self.assertEqual(root.one, 1)
        self.assertIsInstance(root.two, _MiniPair)
        assert isinstance(root.two, _MiniPair)
        self.assertEqual(root.two.one, 3)
        self.assertEqual(root.two.two, 2)
        self.assertAlmostEqual(root.two.bias, 0.50 / 0.86, places=3)
        # No stale tab_bias_state recorded while zoomed -> unzooming syncs cleanly
        self.assertNotIn(3, ctl_server._STORE.tab_bias_state)

        # Unzooming (Cmd+Z -> splits) renders rotated splits with exact 50% height for w3
        tab.goto_layout(tab._last_used_layout)
        self.assertEqual(tab._current_layout_name, 'splits:split_axis=vertical')
        ctl_server.sync_tab_bias_windows(tab)
        self.assertEqual(w1.screen.lines, 11)
        self.assertEqual(w3.screen.lines, 40)
        self.assertEqual(w2.screen.lines, 29)
        self.assertFalse(ctl_server._STORE.tab_bias_state[3]['manual_override'])

    def test_split_zoom_with_edge_and_bias_on_solo_pane(self) -> None:
        w1 = _FakeWin(1, user_vars={'shpool_session': 'kmux_w1_p1'})
        tab = _FakeTab(10, [w1])
        tm = _FakeTM(1, [tab], active_tab=tab)
        boss = _FakeBoss([tm], active_window=w1)
        registry.register_pane(1, host='devbox', session='kmux_w1_p1', ws_id='w1', ws_name='main', ctl_host='devbox')

        w2 = _FakeWin(2, user_vars={'shpool_session': 'kmux_w1_p2'})

        def fake_launch(_boss: object, _args: list[str], **_kw: object) -> _FakeWin:
            tab.add_split_window(w2, keep_focus=False)
            boss.window_id_map[2] = w2
            return w2

        focused: list[int] = []
        with mock.patch.dict(sys.modules, _fake_fdt_focus(focused)), \
             mock.patch.object(ctl_server, '_invoke_kitty_launch', side_effect=fake_launch), \
             mock.patch.object(ws_sync, 'schedule_save'):
            res = ctl_server._op_launch(
                boss,
                'devbox',
                'split',
                {
                    'edge': 'bottom',
                    'bias': 85,
                    'zoom': True,
                    'ephemeral': True,
                    'caller_wid': 1,
                    'cmd': ['nvim', 'file.py'],
                },
            )

        self.assertTrue(res['ok'])
        self.assertEqual(tab._current_layout_name, 'stack')
        self.assertEqual(tab._last_used_layout, 'splits:split_axis=vertical')
        self.assertIs(tab.active_window, w2)
        self.assertEqual(tab.layout_actions, [('move_to_screen_edge', ('bottom',)), ('bias', ('85',))])
        self.assertEqual(tab.relayout_events, ['stack'])
        self.assertTrue(tab.allow_relayouts)

    def test_split_zoom_ignored_when_dont_take_focus_is_passed(self) -> None:
        w1 = _FakeWin(1, user_vars={'shpool_session': 'kmux_w1_p1'})
        tab = _FakeTab(10, [w1])
        tm = _FakeTM(1, [tab], active_tab=tab)
        boss = _FakeBoss([tm], active_window=w1)
        registry.register_pane(1, host='devbox', session='kmux_w1_p1', ws_id='w1', ws_name='main', ctl_host='devbox')

        w2 = _FakeWin(2, user_vars={'shpool_session': 'kmux_w1_p2'})

        def fake_launch(_boss: object, _args: list[str], **_kw: object) -> _FakeWin:
            tab.add_split_window(w2, keep_focus=True)
            boss.window_id_map[2] = w2
            return w2

        focused: list[int] = []
        with mock.patch.dict(sys.modules, _fake_fdt_focus(focused)), \
             mock.patch.object(ctl_server, '_invoke_kitty_launch', side_effect=fake_launch), \
             mock.patch.object(ws_sync, 'schedule_save'):
            res = ctl_server._op_launch(
                boss,
                'devbox',
                'split',
                {
                    'dir': 'down',
                    'zoom': True,
                    'dont_take_focus': True,
                    'ephemeral': True,
                    'caller_wid': 1,
                },
            )

        self.assertTrue(res['ok'])
        self.assertEqual(tab._current_layout_name, 'splits:split_axis=vertical')
        self.assertIs(tab.active_window, w1)
        self.assertTrue(tab.allow_relayouts)

    def test_split_zoom_failure_restores_allow_relayouts_and_previous_layout(self) -> None:
        w1 = _FakeWin(1, user_vars={'shpool_session': 'kmux_w1_p1'})
        w2 = _FakeWin(2, user_vars={'shpool_session': 'kmux_w1_p2'})
        tab = _FakeTab(10, [w1, w2], layout_name='stack')
        tm = _FakeTM(1, [tab], active_tab=tab)
        boss = _FakeBoss([tm], active_window=w1)
        registry.register_pane(1, host='devbox', session='kmux_w1_p1', ws_id='w1', ws_name='main', ctl_host='devbox')

        with mock.patch.object(ctl_server, '_invoke_kitty_launch', return_value=None):
            res = ctl_server._op_launch(
                boss,
                'devbox',
                'split',
                {'dir': 'down', 'zoom': True, 'ephemeral': True, 'caller_wid': 1},
            )

        self.assertTrue(res['ok'])
        self.assertIsNone(res['window_id'])
        self.assertTrue(tab.allow_relayouts)
        self.assertEqual(tab._current_layout_name, 'stack')
        self.assertEqual(tab.relayout_events, ['stack'])

        tab.relayout_events.clear()
        with mock.patch.object(ctl_server, '_invoke_kitty_launch', side_effect=RuntimeError('boom')):
            with self.assertRaises(RuntimeError):
                ctl_server._op_launch(
                    boss,
                    'devbox',
                    'split',
                    {'dir': 'down', 'zoom': True, 'ephemeral': True, 'caller_wid': 1},
                )
        self.assertTrue(tab.allow_relayouts)
        self.assertEqual(tab._current_layout_name, 'stack')

    def test_split_zoom_from_already_zoomed_tab_preserves_splits_as_last_used(self) -> None:
        w1 = _FakeWin(1, user_vars={'shpool_session': 'kmux_w1_p1'})
        w2 = _FakeWin(2, user_vars={'shpool_session': 'kmux_w1_p2'})
        tab = _FakeTab(10, [w1, w2], layout_name='stack')
        tm = _FakeTM(1, [tab], active_tab=tab)
        boss = _FakeBoss([tm], active_window=w1)
        registry.register_pane(1, host='devbox', session='kmux_w1_p1', ws_id='w1', ws_name='main', ctl_host='devbox')

        w3 = _FakeWin(3, user_vars={'shpool_session': 'kmux_w1_p3'})

        def fake_launch(_boss: object, _args: list[str], **_kw: object) -> _FakeWin:
            tab.add_split_window(w3, keep_focus=False)
            boss.window_id_map[3] = w3
            return w3

        focused: list[int] = []
        with mock.patch.dict(sys.modules, _fake_fdt_focus(focused)), \
             mock.patch.object(ctl_server, '_invoke_kitty_launch', side_effect=fake_launch), \
             mock.patch.object(ws_sync, 'schedule_save'):
            res = ctl_server._op_launch(
                boss,
                'devbox',
                'split',
                {'dir': 'down', 'zoom': True, 'ephemeral': True, 'caller_wid': 1},
            )

        self.assertTrue(res['ok'])
        self.assertEqual(tab._current_layout_name, 'stack')
        self.assertEqual(tab._last_used_layout, 'splits:split_axis=vertical')
        self.assertIs(tab.active_window, w3)
        self.assertEqual(tab.relayout_events, ['stack'])


class TestCloseWhileZoomed(unittest.TestCase):
    def setUp(self) -> None:
        registry.reset_for_tests(disable_snapshots=True)
        ctl_server.reset_for_tests()

    def tearDown(self) -> None:
        ctl_server.reset_for_tests()
        registry.reset_for_tests(disable_snapshots=True)

    def test_closing_zoomed_active_pane_restores_splits_without_intermediate_stack_relayout(self) -> None:
        w1 = _FakeWin(1)
        w2 = _FakeWin(2)
        w3 = _FakeWin(3)
        tab = _FakeTab(10, [w1, w2, w3], layout_name='stack')
        tab.active_window = w3
        tm = _FakeTM(1, [tab], active_tab=tab)
        boss = _FakeBoss([tm], active_window=w3)

        _simulate_kitty_close_window(boss, tab, w3)

        self.assertEqual(tab._current_layout_name, 'splits:split_axis=vertical')
        self.assertTrue(tab.allow_relayouts)
        # Single relayout during remove_window happens already in splits (zero stack flicker!)
        self.assertEqual(tab.relayout_events, ['splits'])
        self.assertGreaterEqual(tm.dirty_count, 1)

    def test_closing_zoomed_active_pane_in_two_pane_tab_restores_splits(self) -> None:
        w1 = _FakeWin(1)
        w2 = _FakeWin(2)
        tab = _FakeTab(10, [w1, w2], layout_name='stack')
        tab.active_window = w2
        tm = _FakeTM(1, [tab], active_tab=tab)
        boss = _FakeBoss([tm], active_window=w2)

        _simulate_kitty_close_window(boss, tab, w2)

        self.assertEqual(tab._current_layout_name, 'splits:split_axis=vertical')
        self.assertIs(tab.active_window, w1)
        self.assertEqual(tab.relayout_events, ['splits'])

    def test_closing_hidden_background_pane_keeps_zoom_when_multiple_panes_remain(self) -> None:
        w1 = _FakeWin(1)
        w2 = _FakeWin(2)
        w3 = _FakeWin(3)
        tab = _FakeTab(10, [w1, w2, w3], layout_name='stack')
        tab.active_window = w1
        tm = _FakeTM(1, [tab], active_tab=tab)
        boss = _FakeBoss([tm], active_window=w1)

        _simulate_kitty_close_window(boss, tab, w3)

        self.assertEqual(tab._current_layout_name, 'stack')
        self.assertIs(tab.active_window, w1)

    def test_closing_hidden_sibling_leaving_single_pane_clears_stale_stack_layout(self) -> None:
        w1 = _FakeWin(1)
        w2 = _FakeWin(2)
        tab = _FakeTab(10, [w1, w2], layout_name='stack')
        tab.active_window = w1
        tm = _FakeTM(1, [tab], active_tab=tab)
        boss = _FakeBoss([tm], active_window=w1)

        _simulate_kitty_close_window(boss, tab, w2)

        self.assertEqual(tab._current_layout_name, 'splits:split_axis=vertical')
        self.assertIs(tab.active_window, w1)

    def test_closing_in_pane_overlay_above_zoomed_pane_preserves_zoom(self) -> None:
        w1 = _FakeWin(1)
        w2 = _FakeWin(2)
        w_ov = _FakeWin(90, user_vars={'kmux_aux_pane': '1'})
        tab = _FakeTab(10, [w1, w2], layout_name='stack')
        tab.windows.add_window(w_ov, overlay_for=1)
        w_ov.tabref = lambda: tab
        tab.active_window = w_ov
        tm = _FakeTM(1, [tab], active_tab=tab)
        boss = _FakeBoss([tm], active_window=w_ov)

        _simulate_kitty_close_window(boss, tab, w_ov)

        self.assertEqual(tab._current_layout_name, 'stack')
        self.assertIs(tab.active_window, w1)

    def test_closing_sibling_while_in_tab_overlay_active_preserves_in_tab_stack(self) -> None:
        w1 = _FakeWin(1)
        w2 = _FakeWin(2)
        w_ov = _FakeWin(90, user_vars={'kmux_in_tab_overlay': '1'})
        tab = _FakeTab(10, [w1, w2], layout_name='splits:split_axis=vertical')
        tm = _FakeTM(1, [tab], active_tab=tab)
        boss = _FakeBoss([tm], active_window=w1)

        prep = ctl_server._prepare_in_tab_overlay(tab, w1)
        tab.windows.add_window(w_ov, overlay_for=1)
        w_ov.tabref = lambda: tab
        tab.active_window = w_ov
        boss.window_id_map[90] = w_ov
        ctl_server.register_in_tab_overlay(boss, tab, w1, w_ov, prep)

        # Hidden sibling w2 exits while --in-tab overlay is active -> keep stack!
        _simulate_kitty_close_window(boss, tab, w2)
        self.assertEqual(tab._current_layout_name, 'stack')

        # Closing the --in-tab overlay restores splits cleanly via its own lifecycle
        _simulate_kitty_close_window(boss, tab, w_ov)
        self.assertEqual(tab._current_layout_name, 'splits:split_axis=vertical')


class TestFocusWhileZoomed(unittest.TestCase):
    def setUp(self) -> None:
        registry.reset_for_tests(disable_snapshots=True)
        ctl_server.reset_for_tests()

    def tearDown(self) -> None:
        ctl_server.reset_for_tests()
        registry.reset_for_tests(disable_snapshots=True)

    def test_focus_different_sibling_in_same_zoomed_tab_auto_unzooms_before_focusing(self) -> None:
        w1 = _FakeWin(1, user_vars={'shpool_session': 'kmux_w1_p1'})
        w2 = _FakeWin(2, user_vars={'shpool_session': 'kmux_w1_p2'})
        w3 = _FakeWin(3, user_vars={'shpool_session': 'kmux_w1_p3'})
        tab = _FakeTab(10, [w1, w2, w3], layout_name='stack')
        tab.active_window = w3
        tm = _FakeTM(1, [tab], active_tab=tab)
        boss = _FakeBoss([tm], active_window=w3)
        for idx, w in enumerate((w1, w2, w3), start=1):
            registry.register_pane(idx, host='devbox', session=f'kmux_w1_p{idx}', ws_id='w1', ws_name='main', ctl_host='devbox')

        events: list[tuple[str, object]] = []
        orig_goto = tab.goto_layout
        orig_set_win = tab.set_active_window

        def rec_goto(name: str) -> None:
            events.append(('goto_layout', name))
            orig_goto(name)

        def rec_set_win(win: object) -> None:
            events.append(('set_active_window', getattr(win, 'id', win)))
            orig_set_win(win)

        tab.goto_layout = rec_goto  # type: ignore[method-assign]
        tab.set_active_window = rec_set_win  # type: ignore[method-assign]

        focused: list[int] = []
        with mock.patch.dict(sys.modules, _fake_fdt_focus(focused)), \
             mock.patch.object(shpool_state, 'sync_tab_bar_filter'), \
             mock.patch.object(ws_sync, 'schedule_save') as mock_save:
            res = ctl_server._op_focus(boss, 'devbox', {'target': 'kmux_w1_p2'})

        self.assertTrue(res['ok'])
        self.assertEqual(res['window_id'], 2)
        self.assertEqual(tab._current_layout_name, 'splits:split_axis=vertical')
        self.assertIs(tab.active_window, w2)
        self.assertEqual(events, [('goto_layout', 'splits'), ('set_active_window', 2)])
        mock_save.assert_called_once()

    def test_focus_already_zoomed_active_pane_preserves_stack_zoom_across_tabs(self) -> None:
        w_other = _FakeWin(1, user_vars={'shpool_session': 'kmux_w1_p1'})
        w_zoomed = _FakeWin(2, user_vars={'shpool_session': 'kmux_w1_p2'})
        w_hidden = _FakeWin(3, user_vars={'shpool_session': 'kmux_w1_p3'})

        tab1 = _FakeTab(10, [w_other])
        tab2 = _FakeTab(20, [w_zoomed, w_hidden], layout_name='stack')
        tab2.active_window = w_zoomed
        tm = _FakeTM(1, [tab1, tab2], active_tab=tab1)
        boss = _FakeBoss([tm], active_window=w_other)
        registry.register_pane(1, host='devbox', session='kmux_w1_p1', ws_id='w1', ws_name='main', ctl_host='devbox')
        registry.register_pane(2, host='devbox', session='kmux_w1_p2', ws_id='w1', ws_name='main', ctl_host='devbox')
        registry.register_pane(3, host='devbox', session='kmux_w1_p3', ws_id='w1', ws_name='main', ctl_host='devbox')

        focused: list[int] = []
        with mock.patch.dict(sys.modules, _fake_fdt_focus(focused)), \
             mock.patch.object(shpool_state, 'sync_tab_bar_filter'), \
             mock.patch.object(ws_sync, 'schedule_save') as mock_save:
            res = ctl_server._op_focus(boss, 'devbox', {'target': 'kmux_w1_p2'})

        self.assertTrue(res['ok'])
        self.assertIs(tm.active_tab, tab2)
        self.assertIs(tab2.active_window, w_zoomed)
        self.assertEqual(tab2._current_layout_name, 'stack')
        self.assertEqual(tab2.layout_history, [])
        mock_save.assert_not_called()

    def test_focus_hidden_sibling_in_another_zoomed_tab_auto_unzooms(self) -> None:
        w_other = _FakeWin(1, user_vars={'shpool_session': 'kmux_w1_p1'})
        w_zoomed = _FakeWin(2, user_vars={'shpool_session': 'kmux_w1_p2'})
        w_hidden = _FakeWin(3, user_vars={'shpool_session': 'kmux_w1_p3'})

        tab1 = _FakeTab(10, [w_other])
        tab2 = _FakeTab(20, [w_zoomed, w_hidden], layout_name='stack')
        tab2.active_window = w_zoomed
        tm = _FakeTM(1, [tab1, tab2], active_tab=tab1)
        boss = _FakeBoss([tm], active_window=w_other)
        registry.register_pane(1, host='devbox', session='kmux_w1_p1', ws_id='w1', ws_name='main', ctl_host='devbox')
        registry.register_pane(2, host='devbox', session='kmux_w1_p2', ws_id='w1', ws_name='main', ctl_host='devbox')
        registry.register_pane(3, host='devbox', session='kmux_w1_p3', ws_id='w1', ws_name='main', ctl_host='devbox')

        focused: list[int] = []
        with mock.patch.dict(sys.modules, _fake_fdt_focus(focused)), \
             mock.patch.object(shpool_state, 'sync_tab_bar_filter'), \
             mock.patch.object(ws_sync, 'schedule_save') as mock_save:
            res = ctl_server._op_focus(boss, 'devbox', {'target': 'kmux_w1_p3'})

        self.assertTrue(res['ok'])
        self.assertIs(tm.active_tab, tab2)
        self.assertIs(tab2.active_window, w_hidden)
        self.assertEqual(tab2._current_layout_name, 'splits:split_axis=vertical')
        mock_save.assert_called_once()


if __name__ == '__main__':
    unittest.main()
