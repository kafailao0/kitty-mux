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
        self.assertIn('map --mode move_pane ,', conf)
        self.assertIn('map --mode move_pane .', conf)
        self.assertIn('map --mode move_pane t', conf)
        self.assertIn('join_pane_pick', conf)
        for n in range(1, 10):
            self.assertIn(f'map --mode move_pane {n}', conf)
            self.assertIn(f'join_pane {n}', conf)


if __name__ == '__main__':
    unittest.main()
