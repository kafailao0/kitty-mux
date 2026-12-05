"""Unit tests for moving a pane into any target tab (Cmd+M t picker, Cmd+M 1..9, Cmd+M ,/.)."""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import types
import unittest
from typing import Any
from unittest import mock

_TESTS_DIR = os.path.dirname(os.path.realpath(__file__))
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)
import _bootstrap  # noqa: F401,E402

from kitty_mux import actions_transfer
from kitty_mux import kmux
from kitty_mux import kmux_render
from kitty_mux import kmux_tree
from kitty_mux import registry
from kitty_mux import state as shpool_state

_ANSI_RE = re.compile(r'\033\[[0-9;?]*[A-Za-z]')


def _strip_ansi(s: str) -> str:
    return _ANSI_RE.sub('', s)


class _FakeWindow:
    def __init__(
        self,
        wid: int,
        tab: '_FakeTab | None' = None,
        *,
        session_name: str = '',
        title: str = '',
        user_vars: dict[str, str] | None = None,
    ) -> None:
        self.id = wid
        self._tab = tab
        self.destroyed = False
        self.created_in_session_name = session_name
        self.title = title or f'win-{wid}'
        self.user_vars = dict(user_vars or {})
        self.child = mock.Mock(argv=[], foreground_processes=[])

    def tabref(self) -> '_FakeTab | None':
        return self._tab


class _FakeTab:
    def __init__(self, tid: int, *, session_name: str = '', title: str = '') -> None:
        self.id = tid
        self.created_in_session_name = session_name
        self.title = title or f'tab-{tid}'
        self.name = ''
        self._tm: '_FakeTabManager | None' = None
        self.windows: list[_FakeWindow] = []
        self.active_window: _FakeWindow | None = None
        self.layouts_set: list[str] = []
        self._current_layout_name = 'splits'
        self.current_layout = mock.Mock(name='splits')

    def tab_manager_ref(self) -> '_FakeTabManager | None':
        return self._tm

    def add_window(self, w: _FakeWindow) -> _FakeWindow:
        w._tab = self
        self.windows.append(w)
        if self.active_window is None:
            self.active_window = w
        return w

    def goto_layout(self, name: str) -> None:
        self.layouts_set.append(name)
        self._current_layout_name = name


class _FakeTabManager:
    def __init__(self, ow_id: int, tabs: list[_FakeTab]) -> None:
        self.os_window_id = ow_id
        self.tabs = list(tabs)
        for t in self.tabs:
            t._tm = self
        self.tabs_to_be_shown_in_tab_bar = list(tabs)
        self.active_tab = tabs[0] if tabs else None
        self.dirty = 0

    def set_active_tab(self, t: _FakeTab) -> None:
        self.active_tab = t

    def mark_tab_bar_dirty(self) -> None:
        self.dirty += 1


class _FakeBoss:
    def __init__(self, tms: list[_FakeTabManager]) -> None:
        self.all_tab_managers = list(tms)
        self.os_window_map = {tm.os_window_id: tm for tm in tms}
        self.active_tab_manager = tms[0] if tms else None
        self.window_id_map: dict[int, _FakeWindow] = {}
        for tm in tms:
            for t in tm.tabs:
                for w in t.windows:
                    self.window_id_map[w.id] = w
        self.active_window: _FakeWindow | None = None
        self.moved_calls: list[tuple[int, Any, Any]] = []
        self.confirm_calls: list[tuple[str, Any]] = []

    def _move_window_to(
        self,
        window: Any = None,
        target_tab_id: Any = None,
        target_os_window_id: Any = None,
        **_kw: Any,
    ) -> None:
        self.moved_calls.append((window.id, target_tab_id, target_os_window_id))
        src_t = window.tabref()
        if src_t is not None and window in src_t.windows:
            src_t.windows.remove(window)
        for tm in self.all_tab_managers:
            if target_os_window_id is not None and tm.os_window_id != target_os_window_id:
                continue
            for t in tm.tabs:
                if t.id == target_tab_id:
                    t.add_window(window)
                    return

    def set_active_window(self, w: Any) -> None:
        self.active_window = w

    def confirm(self, msg: str, callback: Any, **_kw: Any) -> None:
        self.confirm_calls.append((msg, callback))


class TestJoinPaneToTab(unittest.TestCase):
    def setUp(self) -> None:
        registry.reset_for_tests()
        kmux_tree.clear_ui_state()

    def tearDown(self) -> None:
        registry.reset_for_tests()
        kmux_tree.clear_ui_state()

    def _register_ws(self, ow_id: int, host: str, ws_id: str, ws_name: str, *, detached: bool = False) -> str:
        sn = f'{host}:{ws_id}'
        shpool_state.register_os_window_workspace(
            ow_id,
            host=host,
            ws_id=ws_id,
            ws_name=ws_name,
            client_id='cid1',
            owner_host='test-mac',
            session_name=sn,
            detached=detached,
        )
        return sn

    def test_join_pane_direct_tab_number_and_dot_comma(self) -> None:
        sn = self._register_ws(1, 'devbox', 'w1', 'dev')
        t1 = _FakeTab(10, session_name=sn, title='one')
        t2 = _FakeTab(20, session_name=sn, title='two')
        t3 = _FakeTab(30, session_name=sn, title='three')
        w1 = t1.add_window(_FakeWindow(101, session_name=sn))
        t1.add_window(_FakeWindow(102, session_name=sn))
        t2.add_window(_FakeWindow(201, session_name=sn))
        t3.add_window(_FakeWindow(301, session_name=sn))
        for wid, s in ((101, 'kmux_w1_p1'), (102, 'kmux_w1_p2'), (201, 'kmux_w1_p3'), (301, 'kmux_w1_p4')):
            registry.register_pane(wid, host='devbox', session=s, ws_id='w1', ws_name='dev')

        tm = _FakeTabManager(1, [t1, t2, t3])
        boss = _FakeBoss([tm])

        with mock.patch.object(shpool_state, 'os_window_id_for_window', return_value=1), \
             mock.patch.object(actions_transfer.ws_sync, 'schedule_save') as m_save, \
             mock.patch.object(actions_transfer.common, 'notify') as m_notif:
            # Out-of-range notifies without moving
            actions_transfer.handle_pane_geometry(['kitten', 'join_pane', '5'], 101, boss, w1, t1)
            self.assertEqual(boss.moved_calls, [])
            self.assertEqual(m_notif.call_count, 1)

            # Same tab notifies without moving
            actions_transfer.handle_pane_geometry(['kitten', 'join_pane', '1'], 101, boss, w1, t1)
            self.assertEqual(boss.moved_calls, [])
            self.assertEqual(m_notif.call_count, 2)

            # Direct join into tab 3
            actions_transfer.handle_pane_geometry(['kitten', 'join_pane', '3'], 101, boss, w1, t1)
            self.assertEqual(boss.moved_calls, [(101, 30, None)])
            self.assertIn('splits', t3.layouts_set)
            self.assertIs(tm.active_tab, t3)
            self.assertIs(boss.active_window, w1)
            m_save.assert_called_once()

            # Join via '.' (next wraps tab 3 -> tab 1)
            actions_transfer.handle_pane_geometry(['kitten', 'join_pane', '.'], 101, boss, w1, t3)
            self.assertEqual(boss.moved_calls[-1], (101, 10, None))

    def test_join_pane_pick_filters_same_host_and_orders_current_session_first(self) -> None:
        sn_a = self._register_ws(1, 'devbox', 'w1', 'dev')
        sn_b = self._register_ws(1, 'devbox', 'w2', 'urs')
        sn_other_host = self._register_ws(1, 'otherbox', 'w3', 'other')
        sn_ow2 = self._register_ws(2, 'devbox', 'w4', 'win2ws')

        t1 = _FakeTab(10, session_name=sn_a, title='src-tab')
        t2 = _FakeTab(11, session_name=sn_a, title='same-sess-tab')
        t3 = _FakeTab(12, session_name=sn_b, title='other-sess-tab')
        t4 = _FakeTab(13, session_name=sn_other_host, title='other-host-tab')
        t5 = _FakeTab(20, session_name=sn_ow2, title='ow2-tab')

        w1 = t1.add_window(_FakeWindow(101, session_name=sn_a, title='my-shell'))
        t2.add_window(_FakeWindow(102, session_name=sn_a))
        t3.add_window(_FakeWindow(103, session_name=sn_b))
        t4.add_window(_FakeWindow(104, session_name=sn_other_host))
        t5.add_window(_FakeWindow(201, session_name=sn_ow2))

        registry.register_pane(101, host='devbox', session='kmux_w1_p1', ws_id='w1', ws_name='dev')
        registry.register_pane(102, host='devbox', session='kmux_w1_p2', ws_id='w1', ws_name='dev')
        registry.register_pane(103, host='devbox', session='kmux_w2_p1', ws_id='w2', ws_name='urs')
        registry.register_pane(104, host='otherbox', session='kmux_w3_p1', ws_id='w3', ws_name='other')
        registry.register_pane(201, host='devbox', session='kmux_w4_p1', ws_id='w4', ws_name='win2ws')

        tm1 = _FakeTabManager(1, [t1, t2, t3, t4])
        tm2 = _FakeTabManager(2, [t5])
        boss = _FakeBoss([tm1, tm2])

        fake_snapshot = [
            {'seq': 1, 'os_wid': 1, 'win_num': 1, 'in_current_win': True, 'tab_id': 10, 'session_name': sn_a, 'host': 'devbox', 'host_disp': 'devbox', 'ws_name': 'dev', 'color': 'blue', 'label': 'src-tab', 'title': 'src-tab', 'is_active': True},
            {'seq': 2, 'os_wid': 1, 'win_num': 1, 'in_current_win': True, 'tab_id': 12, 'session_name': sn_b, 'host': 'devbox', 'host_disp': 'devbox', 'ws_name': 'urs', 'color': 'mauve', 'label': 'other-sess-tab', 'title': 'other-sess-tab', 'is_active': False},
            {'seq': 3, 'os_wid': 1, 'win_num': 1, 'in_current_win': True, 'tab_id': 13, 'session_name': sn_other_host, 'host': 'otherbox', 'host_disp': 'otherbox', 'ws_name': 'other', 'color': 'teal', 'label': 'other-host-tab', 'title': 'other-host-tab', 'is_active': False},
            {'seq': 4, 'os_wid': 2, 'win_num': 2, 'in_current_win': False, 'tab_id': 20, 'session_name': sn_ow2, 'host': 'devbox', 'host_disp': 'devbox', 'ws_name': 'win2ws', 'color': 'green', 'label': 'ow2-tab', 'title': 'ow2-tab', 'is_active': True},
            {'seq': 5, 'os_wid': 1, 'win_num': 1, 'in_current_win': True, 'tab_id': 11, 'session_name': sn_a, 'host': 'devbox', 'host_disp': 'devbox', 'ws_name': 'dev', 'color': 'blue', 'label': 'same-sess-tab', 'title': 'same-sess-tab', 'is_active': False},
        ]

        captured: dict[str, Any] = {}

        def _fake_open(_boss: Any, _win: Any, **kw: Any) -> None:
            captured.update(kw)

        from kitty_mux import actions_nav
        with mock.patch.object(shpool_state, 'os_window_id_for_window', return_value=1), \
             mock.patch.object(actions_nav, '_build_tabs_snapshot', return_value=fake_snapshot), \
             mock.patch.object(actions_transfer.panel_proto, 'open_sp_panel', side_effect=_fake_open):
            actions_transfer.handle_join_pane_pick(['kitten', 'join_pane_pick'], 101, boss, w1, t1)

        self.assertEqual(captured.get('panel_mode'), 'join_pane')
        self.assertEqual(captured.get('join_src_wid'), 101)
        self.assertEqual(captured.get('join_src_label'), 'src-tab')
        tabs_out = captured.get('tabs_snapshot') or []
        # Excludes own tab (10) and cross-host tab (13); ordered: current session (11), same-win other session (12), other OS win (20)
        self.assertEqual([t['tab_id'] for t in tabs_out], [11, 12, 20])
        self.assertEqual(tabs_out[0].get('tab_pos'), 2)
        self.assertTrue(tabs_out[0].get('same_session'))

    def test_cross_session_pane_join_atomic_transfer_and_final_pane_confirm(self) -> None:
        sn_src = self._register_ws(1, 'devbox', 'w1', 'dev')
        sn_dst = self._register_ws(1, 'devbox', 'w2', 'urs')
        sn_bad = self._register_ws(1, 'otherbox', 'w3', 'other')

        t_src = _FakeTab(10, session_name=sn_src, title='only-tab')
        t_dst = _FakeTab(20, session_name=sn_dst, title='dst-tab')
        t_bad = _FakeTab(30, session_name=sn_bad, title='bad-tab')
        w_src = t_src.add_window(_FakeWindow(101, session_name=sn_src))
        t_dst.add_window(_FakeWindow(201, session_name=sn_dst))
        t_bad.add_window(_FakeWindow(301, session_name=sn_bad))

        registry.register_pane(101, host='devbox', session='kmux_w1_p1', ws_id='w1', ws_name='dev')
        registry.register_pane(201, host='devbox', session='kmux_w2_p1', ws_id='w2', ws_name='urs')
        registry.register_pane(301, host='otherbox', session='kmux_w3_p1', ws_id='w3', ws_name='other')

        tm = _FakeTabManager(1, [t_src, t_dst, t_bad])
        boss = _FakeBoss([tm])

        transfer_args: list[tuple[Any, ...]] = []

        def _fake_transfer(*a: Any, **kw: Any) -> tuple[bool, dict[str, Any], str]:
            transfer_args.append((a, kw))
            return (True, {'src_rev': 2, 'dst_rev': 5}, '')

        def _run_sync(fn: Any, on_done: Any, **_kw: Any) -> None:
            on_done(fn(), None)

        with mock.patch.object(shpool_state, 'os_window_id_for_window', return_value=1), \
             mock.patch.object(actions_transfer.shpool_mux, 'transfer_panes', side_effect=_fake_transfer), \
             mock.patch.object(actions_transfer.mainthread, 'run_async', side_effect=_run_sync), \
             mock.patch.object(actions_transfer.ws_sync, 'schedule_save') as m_save, \
             mock.patch.object(actions_transfer.ws_sync, 'clear_workspace') as m_clear, \
             mock.patch.object(actions_transfer.ws_sync, 'save_desired_open_workspaces'), \
             mock.patch.object(actions_transfer.common, 'notify') as m_notif:
            # 1. Cross-host move is rejected immediately
            actions_transfer.handle_join_pane_to_tab(['kitten', 'join_pane_to_tab', '101', '1', '30'], 101, boss, w_src, t_src)
            self.assertEqual(boss.moved_calls, [])
            self.assertEqual(len(boss.confirm_calls), 0)
            self.assertIn('across hosts', m_notif.call_args[0][3])

            # 2. Moving the final pane of 'dev' into 'urs' triggers boss.confirm first
            actions_transfer.handle_join_pane_to_tab(['kitten', 'join_pane_to_tab', '101', '1', '20'], 101, boss, w_src, t_src)
            self.assertEqual(len(boss.confirm_calls), 1)
            self.assertIn("DELETE empty workspace 'dev'", boss.confirm_calls[0][0])
            self.assertEqual(boss.moved_calls, [])

            # Confirming executes atomic transfer_panes -> moves window -> rekeys registry -> clears empty src ws
            boss.confirm_calls[0][1](True)
            self.assertEqual(len(transfer_args), 1)
            t_pos, t_kw = transfer_args[0]
            self.assertEqual(t_pos[:4], ('devbox', 'w1', 'w2', ['kmux_w1_p1']))
            dst_payload = t_kw.get('dst_payload')
            self.assertIsNotNone(dst_payload)
            self.assertEqual(
                [p['shpool_session'] for p in dst_payload['tabs'][0]['panes']],
                ['kmux_w2_p1', 'kmux_w1_p1'],
            )
            self.assertTrue(dst_payload['tabs'][0]['layout_name'].startswith('splits'))
            self.assertEqual(boss.moved_calls, [(101, 20, 1)])
            self.assertIs(tm.active_tab, t_dst)
            self.assertIs(boss.active_window, w_src)
            self.assertEqual(w_src.created_in_session_name, sn_dst)
            ident_after = registry.resolve_pane_identity(w_src)
            self.assertEqual(ident_after['ws_id'], 'w2')
            m_clear.assert_called_once_with('devbox', 'w1')
            m_save.assert_called()

    def test_kmux_popup_join_pane_mode_render_enter_and_mouse_click(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            host_f = os.path.join(td, 'host')
            tabs_f = os.path.join(td, 'tabs.json')
            with open(host_f, 'w', encoding='utf-8') as f:
                f.write('__JOIN_PANE__:42:work-tab')
            snap = [
                {
                    'seq': 1, 'os_wid': 1, 'win_num': 1, 'in_current_win': True,
                    'tab_id': 11, 'session_name': 'devbox:w1', 'host': 'devbox',
                    'host_disp': 'devbox', 'ws_name': 'dev', 'color': 'blue',
                    'pin_icon': '', 'pin_badge': '', 'tab_badge': '', 'label': 'target-one',
                    'title': 'target-one', 'is_active': False, 'tab_pos': 2, 'same_session': True,
                },
                {
                    'seq': 2, 'os_wid': 2, 'win_num': 2, 'in_current_win': False,
                    'tab_id': 25, 'session_name': 'devbox:w2', 'host': 'devbox',
                    'host_disp': 'devbox', 'ws_name': 'urs', 'color': 'mauve',
                    'pin_icon': '', 'pin_badge': '', 'tab_badge': '', 'label': 'target-two',
                    'title': 'target-two', 'is_active': True,
                },
            ]
            with open(tabs_f, 'w', encoding='utf-8') as f:
                json.dump(snap, f)

            with mock.patch.object(kmux, 'discover_ssh_hosts', return_value=[]):
                ctrl = kmux._TuiController(host_file=host_f, tabs_file=tabs_f, rc_sock=os.path.join(td, 'rc.sock'))
            try:
                ctrl.reload_for_wake()
                self.assertEqual(ctrl.st.view, 'tabs')
                self.assertEqual(ctrl.st.tabs_action, 'join_pane')
                self.assertEqual(ctrl.st.join_src_wid, 42)
                self.assertEqual(ctrl.st.join_src_label, 'work-tab')

                frame = _strip_ansi(kmux_render.render_tabs_tui(ctrl.st, 76, 22))
                self.assertIn('move pane → tab:', frame)
                self.assertIn('move work-tab', frame)
                self.assertIn('2 target-one', frame)
                self.assertIn('Enter join', frame)
                self.assertNotIn('^S sessions', frame)
                self.assertEqual(len(ctrl.st.ui_row_map), 2)

                # Ctrl+S does NOT leave join_pane mode
                ctrl.handle_event('CTRL_S')
                self.assertEqual(ctrl.st.view, 'tabs')

                # Clicking the 2nd row triggers join_pane_to_tab_in_kitty(42, 2, 25) and dismisses
                row2 = next(r for r, idx in ctrl.st.ui_row_map.items() if idx == 1)
                col_mid = (ctrl.st.ui_row_cols[0] + ctrl.st.ui_row_cols[1]) // 2
                with mock.patch.object(kmux, '_direct_kitty_unix_sock', return_value='/tmp/fake-kitty'), \
                     mock.patch.object(kmux, 'join_pane_to_tab_in_kitty', return_value=(True, '')) as m_join, \
                     mock.patch.object(ctrl, 'dismiss_popup', return_value=True) as m_dis:
                    cont = ctrl.handle_event(f'MOUSE_PRESS:0:{col_mid}:{row2}')
                self.assertFalse(cont)
                m_join.assert_called_once_with(42, 2, 25)
                m_dis.assert_called_once_with(opened=True)
            finally:
                ctrl.wake.close()

    def test_kitty_mux_conf_move_pane_bindings(self) -> None:
        conf_path = os.path.join(os.path.dirname(_TESTS_DIR), 'kitty_mux.conf')
        with open(conf_path, encoding='utf-8') as f:
            conf = f.read()
        self.assertNotIn('map --mode prefix <', conf)
        self.assertNotIn('map --mode prefix >', conf)
        self.assertNotIn('map --mode prefix m', conf)
        for key, direction in (('h', 'left'), ('j', 'down'), ('k', 'up'), ('l', 'right')):
            # Lowercase h/j/k/l move beside a chosen target pane and pop move_pane synchronously
            # (must NOT use trailing `combine : ... : pop_keyboard_mode`, which would pop `__visual_select__`).
            self.assertIn(f'map --mode move_pane {key}       kitten kitty_mux/kitten.py move_pane_next_to {direction}', conf)
            self.assertIn(f'map --mode move_pane shift+{key} combine : kitten kitty_mux/kitten.py move_pane_edge {direction} : pop_keyboard_mode', conf)
        self.assertIn('map --mode move_pane ,', conf)
        self.assertIn('map --mode move_pane .', conf)
        self.assertIn('map --mode move_pane t', conf)
        self.assertIn('join_pane_pick', conf)
        for n in range(1, 10):
            self.assertIn(f'map --mode move_pane {n}', conf)
            self.assertIn(f'join_pane {n}', conf)


class _FakeWindowGroup:
    def __init__(self, gid: int, *, dock: Any = None, visible: bool = True) -> None:
        self.id = gid
        self.dock = dock
        self.is_visible_in_layout = visible


class _FakeWindowList(list):
    """Minimal WindowList supporting ``group_for_window`` and ``iter_windows_with_number``."""

    def __init__(self, entries: list[tuple[_FakeWindow, _FakeWindowGroup]]) -> None:
        super().__init__(w for w, _ in entries)
        self._groups: dict[int, _FakeWindowGroup] = {w.id: g for w, g in entries}
        self._entries = list(entries)

    def group_for_window(self, w: Any) -> _FakeWindowGroup | None:
        wid = w if isinstance(w, int) else getattr(w, 'id', None)
        return self._groups.get(wid)

    def iter_windows_with_number(self, only_visible: bool = True):
        idx = 0
        for w, g in self._entries:
            if only_visible and not g.is_visible_in_layout:
                continue
            yield idx, w
            idx += 1


class _FakeSplitsLayout:
    def __init__(self, name: str = 'splits', *, with_insert: bool = True) -> None:
        self.name = name
        self.insert_calls: list[tuple[Any, Any, bool, bool]] = []
        self.removed_ids: list[int] = []
        self.split_add_calls: list[tuple[Any, int, int, bool, bool]] = []
        self._pair = mock.Mock()
        self.pairs_root = mock.Mock()
        self.pairs_root.pair_for_window.return_value = self._pair
        if not with_insert:
            # Expose only legacy remove_windows / split_and_add_window surface.
            self.insert_window_next_to = None  # type: ignore[assignment]

    def insert_window_next_to(self, all_windows: Any, window: Any, next_to: Any, horizontal: bool, after: bool) -> None:
        self.insert_calls.append((window, next_to, horizontal, after))

    def remove_windows(self, *wids: int) -> None:
        self.removed_ids.extend(wids)

    def split_and_add_window(self, pair: Any, group_id: int, new_id: int, horizontal: bool, after: bool) -> None:
        self.split_add_calls.append((pair, group_id, new_id, horizontal, after))


class _FakeLegacySplitsLayout:
    """Layout without ``insert_window_next_to`` to verify older-Kitty fallback."""

    def __init__(self) -> None:
        self.name = 'splits'
        self.removed_ids: list[int] = []
        self.split_add_calls: list[tuple[Any, int, int, bool, bool]] = []
        self._pair = mock.Mock()
        self.pairs_root = mock.Mock()
        self.pairs_root.pair_for_window.return_value = self._pair

    def remove_windows(self, *wids: int) -> None:
        self.removed_ids.extend(wids)

    def split_and_add_window(self, pair: Any, group_id: int, new_id: int, horizontal: bool, after: bool) -> None:
        self.split_add_calls.append((pair, group_id, new_id, horizontal, after))


class _FakeMoveTab:
    def __init__(self, tm: Any, entries: list[tuple[_FakeWindow, _FakeWindowGroup]], *, layout: Any = None, layout_name: str = 'splits') -> None:
        self.id = 1
        self._tm = tm
        self.windows = _FakeWindowList(entries)
        self.active_window = entries[0][0] if entries else None
        self.layouts_set: list[str] = []
        self.relayout_count = 0
        self.active_set: list[Any] = []
        self._splits_layout = layout if layout is not None else _FakeSplitsLayout('splits')
        self.current_layout = self._splits_layout if layout_name == 'splits' else types.SimpleNamespace(name=layout_name)
        for w, _ in entries:
            w._tab = self

    def tab_manager_ref(self) -> Any:
        return self._tm

    def goto_layout(self, name: str) -> None:
        self.layouts_set.append(name)
        if name == 'splits':
            self.current_layout = self._splits_layout
            for _, g in self.windows._entries:
                g.is_visible_in_layout = True
        else:
            self.current_layout = types.SimpleNamespace(name=name)

    def relayout(self) -> None:
        self.relayout_count += 1

    def set_active_window(self, w: Any) -> None:
        self.active_window = w
        self.active_set.append(w)


class _FakeMappings:
    def __init__(self, active_mode: str = 'move_pane') -> None:
        self.stack: list[str] = [active_mode] if active_mode else []
        self.popped: list[str] = []

    @property
    def current_keyboard_mode_name(self) -> str:
        return self.stack[-1] if self.stack else ''

    def pop_keyboard_mode_if_is(self, name: str) -> bool:
        if self.stack and self.stack[-1] == name:
            self.stack.pop()
            self.popped.append(name)
            return True
        return False


class _FakeMoveBoss:
    def __init__(self, tab: _FakeMoveTab, *, os_wid: int = 10, active_mode: str = 'move_pane') -> None:
        self.tm = types.SimpleNamespace(os_window_id=os_wid, tabs=[tab], active_tab=tab, mark_tab_bar_dirty=mock.Mock())
        tab._tm = self.tm
        self.active_tab_manager = self.tm
        self.os_window_map = {os_wid: self.tm}
        self.window_id_map = {w.id: w for w in tab.windows}
        self.mappings = _FakeMappings(active_mode=active_mode)
        self.visual_select_calls: list[dict[str, Any]] = []
        self.suppress_entered = 0

    def suppress_focus_change_events(self):
        boss_ref = self

        class _Ctx:
            def __enter__(self_c):
                boss_ref.suppress_entered += 1
                return None

            def __exit__(self_c, *exc):
                return False

        return _Ctx()

    def visual_window_select_action(
        self,
        tab: Any,
        callback: Any,
        choose_msg: str,
        only_window_ids: Any = None,
        reactivate_prev_tab: bool = False,
    ) -> None:
        self.visual_select_calls.append({
            'tab': tab,
            'callback': callback,
            'choose_msg': choose_msg,
            'only_window_ids': set(only_window_ids) if only_window_ids is not None else None,
            'reactivate_prev_tab': reactivate_prev_tab,
            'mode_stack_at_call': list(self.mappings.stack),
        })


class TestMovePaneNextTo(unittest.TestCase):
    def setUp(self) -> None:
        shpool_state.clear_visual_select_label(10)

    def tearDown(self) -> None:
        shpool_state.clear_visual_select_label(10)

    def test_single_pane_notifies_and_pops_move_pane_mode(self) -> None:
        w1 = _FakeWindow(1)
        tab = _FakeMoveTab(None, [(w1, _FakeWindowGroup(101))])
        boss = _FakeMoveBoss(tab, os_wid=10, active_mode='move_pane')
        with mock.patch.object(actions_transfer.common, 'notify') as m_notify, \
             mock.patch.object(actions_transfer.ws_sync, 'schedule_save') as m_save:
            actions_transfer.handle_pane_geometry(['kitten', 'move_pane_next_to', 'left'], 1, boss, w1, tab)
        self.assertEqual(boss.mappings.popped, ['move_pane'])
        self.assertEqual(boss.mappings.stack, [])
        m_notify.assert_called_once_with(boss, 1, 'Move Pane', 'Only 1 pane in current tab')
        self.assertEqual(boss.visual_select_calls, [])
        self.assertEqual(tab._splits_layout.insert_calls, [])
        m_save.assert_not_called()

    def test_docked_source_pane_refused(self) -> None:
        w1 = _FakeWindow(1)
        w2 = _FakeWindow(2)
        tab = _FakeMoveTab(None, [
            (w1, _FakeWindowGroup(101, dock=object())),
            (w2, _FakeWindowGroup(102)),
        ])
        boss = _FakeMoveBoss(tab, os_wid=10)
        with mock.patch.object(actions_transfer.common, 'notify') as m_notify:
            actions_transfer.handle_pane_geometry(['kitten', 'move_pane_next_to', 'right'], 1, boss, w1, tab)
        m_notify.assert_called_once_with(boss, 1, 'Move Pane', 'Cannot move a docked pane')
        self.assertEqual(tab._splits_layout.insert_calls, [])

    def test_two_pane_fast_path_all_four_directions(self) -> None:
        expected = {
            'left': (True, False),
            'right': (True, True),
            'up': (False, False),
            'down': (False, True),
        }
        for direction, (want_h, want_after) in expected.items():
            with self.subTest(direction=direction):
                w1 = _FakeWindow(1, session_name='ws_dev')
                w2 = _FakeWindow(2, session_name='ws_dev')
                tab = _FakeMoveTab(None, [
                    (w1, _FakeWindowGroup(101)),
                    (w2, _FakeWindowGroup(102)),
                ])
                boss = _FakeMoveBoss(tab, os_wid=10)
                with mock.patch.object(shpool_state, 'get_workspace_for_window', return_value={'id': 'dev'}), \
                     mock.patch.object(actions_transfer.ws_sync, 'schedule_save') as m_save:
                    actions_transfer.handle_pane_geometry(
                        ['kitten', 'move_pane_next_to', direction], 1, boss, w1, tab,
                    )
                self.assertEqual(boss.mappings.popped, ['move_pane'])
                self.assertEqual(boss.visual_select_calls, [])
                self.assertEqual(tab._splits_layout.insert_calls, [(w1, w2, want_h, want_after)])
                self.assertEqual(tab.relayout_count, 1)
                self.assertEqual(tab.active_window, w1)
                self.assertEqual(boss.suppress_entered, 1)
                m_save.assert_called_once_with(boss, 10, session_name='ws_dev')

    def test_three_panes_visual_picker_excludes_self_and_dock_and_moves_on_pick(self) -> None:
        w1 = _FakeWindow(1, session_name='ws_dev')
        w2 = _FakeWindow(2, session_name='ws_dev')
        w3 = _FakeWindow(3, session_name='ws_dev')
        wdock = _FakeWindow(4, session_name='ws_dev')
        tab = _FakeMoveTab(None, [
            (w1, _FakeWindowGroup(101)),
            (w2, _FakeWindowGroup(102)),
            (w3, _FakeWindowGroup(103)),
            (wdock, _FakeWindowGroup(104, dock=object())),
        ])
        boss = _FakeMoveBoss(tab, os_wid=10)
        with mock.patch.object(shpool_state, 'get_workspace_for_window', return_value={'id': 'dev'}), \
             mock.patch.object(actions_transfer.ws_sync, 'schedule_save') as m_save:
            actions_transfer.handle_pane_geometry(['kitten', 'move_pane_next_to', 'left'], 1, boss, w1, tab)
            self.assertEqual(len(boss.visual_select_calls), 1)
            call = boss.visual_select_calls[0]
            self.assertEqual(call['only_window_ids'], {2, 3})
            self.assertEqual(call['mode_stack_at_call'], [])  # move_pane popped BEFORE visual select pushed
            self.assertIn('left of', call['choose_msg'])
            self.assertEqual(shpool_state.get_visual_select_label(10), 'move ← pick')
            m_save.assert_not_called()

            # Simulate user choosing pane 3
            call['callback'](tab, w3)
        self.assertEqual(shpool_state.get_visual_select_label(10), '')
        self.assertEqual(tab._splits_layout.insert_calls, [(w1, w3, True, False)])
        self.assertEqual(tab.relayout_count, 1)
        m_save.assert_called_once_with(boss, 10, session_name='ws_dev')

    def test_three_panes_from_stack_layout_cancel_restores_stack(self) -> None:
        w1 = _FakeWindow(1)
        w2 = _FakeWindow(2)
        w3 = _FakeWindow(3)
        tab = _FakeMoveTab(
            None,
            [
                (w1, _FakeWindowGroup(101, visible=True)),
                (w2, _FakeWindowGroup(102, visible=False)),
                (w3, _FakeWindowGroup(103, visible=False)),
            ],
            layout_name='stack',
        )
        boss = _FakeMoveBoss(tab, os_wid=10)
        actions_transfer.handle_pane_geometry(['kitten', 'move_pane_next_to', 'down'], 1, boss, w1, tab)
        self.assertEqual(tab.layouts_set, ['splits'])
        self.assertEqual(len(boss.visual_select_calls), 1)
        self.assertEqual(boss.visual_select_calls[0]['only_window_ids'], {2, 3})
        self.assertEqual(shpool_state.get_visual_select_label(10), 'move ↓ pick')

        # Simulate pressing Esc (cancel -> callback(None, None))
        boss.visual_select_calls[0]['callback'](None, None)
        self.assertEqual(tab.layouts_set, ['splits', 'stack'])
        self.assertEqual(shpool_state.get_visual_select_label(10), '')
        self.assertEqual(tab._splits_layout.insert_calls, [])

    def test_overlapping_visual_select_token_prevents_stale_clear(self) -> None:
        tok1 = shpool_state.set_visual_select_label(10, 'move ← pick')
        tok2 = shpool_state.set_visual_select_label(10, 'move → pick')
        shpool_state.clear_visual_select_label(10, tok1)
        self.assertEqual(shpool_state.get_visual_select_label(10), 'move → pick')
        shpool_state.clear_visual_select_label(10, tok2)
        self.assertEqual(shpool_state.get_visual_select_label(10), '')

    def test_explicit_target_wid_argument(self) -> None:
        w1 = _FakeWindow(1)
        w2 = _FakeWindow(2)
        w3 = _FakeWindow(3)
        tab = _FakeMoveTab(None, [
            (w1, _FakeWindowGroup(101)),
            (w2, _FakeWindowGroup(102)),
            (w3, _FakeWindowGroup(103)),
        ])
        boss = _FakeMoveBoss(tab, os_wid=10)
        actions_transfer.handle_pane_geometry(['kitten', 'move_pane_next_to', 'up', '3'], 1, boss, w1, tab)
        self.assertEqual(boss.visual_select_calls, [])
        self.assertEqual(tab._splits_layout.insert_calls, [(w1, w3, False, False)])
        self.assertEqual(tab.relayout_count, 1)

    def test_fallback_without_insert_window_next_to(self) -> None:
        w1 = _FakeWindow(1)
        w2 = _FakeWindow(2)
        legacy = _FakeLegacySplitsLayout()
        tab = _FakeMoveTab(None, [
            (w1, _FakeWindowGroup(101)),
            (w2, _FakeWindowGroup(102)),
        ], layout=legacy)
        boss = _FakeMoveBoss(tab, os_wid=10)
        actions_transfer.handle_pane_geometry(['kitten', 'move_pane_next_to', 'right'], 1, boss, w1, tab)
        self.assertEqual(legacy.removed_ids, [101])
        self.assertEqual(legacy.split_add_calls, [(legacy._pair, 102, 101, True, True)])
        self.assertEqual(tab.relayout_count, 1)

    def test_real_kitty_splits_tree_all_directions(self) -> None:
        try:
            from kitty.layout import splits as kitty_splits
        except ImportError:
            self.skipTest('kitty.layout.splits only available under Kitty Python')

        expected_trees = {
            'left': {'horizontal': False, 'one': 20, 'two': {'one': 10, 'two': 30}},
            'right': {'horizontal': False, 'one': 20, 'two': {'one': 30, 'two': 10}},
            'up': {'horizontal': False, 'one': 20, 'two': {'horizontal': False, 'one': 10, 'two': 30}},
            'down': {'horizontal': False, 'one': 20, 'two': {'horizontal': False, 'one': 30, 'two': 10}},
        }
        for direction, want_tree in expected_trees.items():
            with self.subTest(direction=direction):
                layout = kitty_splits.Splits(1, 1, '')
                layout.pairs_root.horizontal = True
                layout.pairs_root.one = 10
                p2 = kitty_splits.Pair(horizontal=False)
                p2.one = 20
                p2.two = 30
                layout.pairs_root.two = p2

                w1 = _FakeWindow(1)
                w2 = _FakeWindow(2)
                w3 = _FakeWindow(3)
                tab = _FakeMoveTab(
                    None,
                    [
                        (w1, _FakeWindowGroup(10)),
                        (w2, _FakeWindowGroup(20)),
                        (w3, _FakeWindowGroup(30)),
                    ],
                    layout=layout,
                )
                boss = _FakeMoveBoss(tab, os_wid=10)
                actions_transfer.handle_pane_geometry(
                    ['kitten', 'move_pane_next_to', direction, '3'], 1, boss, w1, tab,
                )
                self.assertEqual(layout.pairs_root.serialize(), want_tree)
                self.assertEqual(tab.relayout_count, 1)

    def test_tab_bar_visual_select_pill_label(self) -> None:
        try:
            from kitty_mux import tab_bar
        except ImportError:
            self.skipTest('kitty_mux.tab_bar requires Kitty fast_data_types')

        snap = {
            'kb_mode': '__visual_select__',
            'all_tab_managers': [],
            'tm': None,
            'active_win': None,
            'active_ctx': {'host': None},
        }
        shpool_state.set_visual_select_label(10, 'move ← pick')
        with mock.patch.object(tab_bar.mux_plugins, 'collect_pills', return_value=[]), \
             mock.patch.object(tab_bar.mux_config, 'feature_enabled', return_value=False), \
             mock.patch.object(tab_bar.telemetry, 'get_all_notifications', return_value={}):
            pills = tab_bar._build_right_pills_with_meta(10, snapshot=snap)
        mode_texts = [seg[0] for p in pills if p[0] == 5 for seg in p[3]]
        self.assertEqual(len(mode_texts), 1)
        self.assertIn('move ← pick', mode_texts[0])
        self.assertNotIn('__visual_select__', mode_texts[0])

        shpool_state.clear_visual_select_label(10)
        with mock.patch.object(tab_bar.mux_plugins, 'collect_pills', return_value=[]), \
             mock.patch.object(tab_bar.mux_config, 'feature_enabled', return_value=False), \
             mock.patch.object(tab_bar.telemetry, 'get_all_notifications', return_value={}):
            pills_default = tab_bar._build_right_pills_with_meta(10, snapshot=snap)
        mode_texts_default = [seg[0] for p in pills_default if p[0] == 5 for seg in p[3]]
        self.assertEqual(len(mode_texts_default), 1)
        self.assertIn('pick pane', mode_texts_default[0])


if __name__ == '__main__':
    unittest.main()
