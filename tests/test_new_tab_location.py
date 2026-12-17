"""Tests for `kmux new-tab --location` tab placement and pinned-tab group handling."""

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

from kitty_mux import ctl_server, kmux_ctl, registry


class _FakeTab:
    def __init__(
        self,
        tid: int,
        wins: list[object],
        *,
        session_name: str = 'devbox:w1',
        name: str = '',
    ) -> None:
        self.id = tid
        self.windows = list(wins)
        self.active_window = wins[0] if wins else None
        self.created_in_session_name = session_name
        self.active_session_name = session_name
        self.name = name
        self.title = name

    def set_title(self, title: str) -> None:
        self.title = title


class _FakeTabManager:
    """Simulates Kitty's `TabManager` including C-backed `swap_tabs` + `_active_tab_idx`."""

    def __init__(self, os_window_id: int, tabs: list[_FakeTab], active_idx: int = 0) -> None:
        self.os_window_id = os_window_id
        self.tabs: list[_FakeTab] = list(tabs)
        self._active_tab_idx = active_idx
        self.swap_calls: list[tuple[int, int]] = []
        self.history: list[int] = []
        self.set_active_idx_calls: list[tuple[int, bool]] = []
        self.dirty_count = 0

    @property
    def active_tab(self) -> _FakeTab | None:
        if 0 <= self._active_tab_idx < len(self.tabs):
            return self.tabs[self._active_tab_idx]
        return None

    def swap_tabs(self, idx: int, nidx: int) -> None:
        self.swap_calls.append((idx, nidx))
        if idx != nidx:
            self.tabs[idx], self.tabs[nidx] = self.tabs[nidx], self.tabs[idx]

    def _set_active_tab(self, idx: int, store_in_history: bool = True) -> None:
        self.set_active_idx_calls.append((idx, store_in_history))
        if store_in_history and 0 <= self._active_tab_idx < len(self.tabs) and idx != self._active_tab_idx:
            self.history.append(self.tabs[self._active_tab_idx].id)
        self._active_tab_idx = idx

    def set_active_tab(self, tab: _FakeTab) -> bool:
        try:
            idx = self.tabs.index(tab)
        except ValueError:
            return False
        self._set_active_tab(idx, store_in_history=True)
        return True

    def mark_tab_bar_dirty(self) -> None:
        self.dirty_count += 1


def _make_win(
    wid: int,
    *,
    os_window_id: int = 1,
    session_name: str = 'devbox:w1',
    user_vars: dict[str, str] | None = None,
) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        id=wid,
        os_window_id=os_window_id,
        destroyed=False,
        user_vars=dict(user_vars or {}),
        created_in_session_name=session_name,
    )


def _bind_tab(tab: _FakeTab, tm: _FakeTabManager) -> _FakeTab:
    tab.tab_manager_ref = lambda: tm
    for w in tab.windows:
        w.tabref = lambda t=tab: t
    return tab


class TestNewTabLocationCLI(unittest.TestCase):
    def test_cli_parses_location_and_target(self) -> None:
        captured: list[dict[str, object]] = []

        def fake_rpc(req: dict[str, object], timeout: float = 18.0) -> dict[str, object]:
            captured.append(dict(req))
            return {'ok': True, 'window_id': 9, 'session': 'kmux_w1_p9'}

        with mock.patch.object(kmux_ctl, '_rpc_call', side_effect=fake_rpc), \
             contextlib.redirect_stdout(io.StringIO()):
            rc_default = kmux_ctl.main(['new-tab', '--json', '--', 'echo', 'hi'])
            rc_after = kmux_ctl.main(['new-tab', '--location', 'after', '--json', '--', 'echo', 'hi'])
            rc_neighbor = kmux_ctl.main(['new-tab', '--location', 'neighbor', '--json'])
            rc_before = kmux_ctl.main(['new-tab', '--location', 'before', '--target', 'kmux_w1_p2', '--json'])
            rc_first = kmux_ctl.main(['new-tab', '--location', 'first', '--json'])
            rc_last = kmux_ctl.main(['new-tab', '--location', 'last', '--json'])

        self.assertEqual([rc_default, rc_after, rc_neighbor, rc_before, rc_first, rc_last], [0] * 6)
        self.assertNotIn('location', captured[0])
        self.assertNotIn('target', captured[0])
        self.assertEqual(captured[1]['location'], 'after')
        self.assertEqual(captured[2]['location'], 'neighbor')
        self.assertEqual(captured[3]['location'], 'before')
        self.assertEqual(captured[3]['target'], 'kmux_w1_p2')
        self.assertEqual(captured[4]['location'], 'first')
        self.assertEqual(captured[5]['location'], 'last')

    def test_cli_rejects_invalid_location(self) -> None:
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as ctx:
                kmux_ctl.main(['new-tab', '--location', 'middle'])
        self.assertEqual(ctx.exception.code, 2)


class TestNewTabLocationServer(unittest.TestCase):
    def setUp(self) -> None:
        registry.reset_for_tests(disable_snapshots=True)
        ctl_server.reset_for_tests()

    def tearDown(self) -> None:
        ctl_server.reset_for_tests()
        registry.reset_for_tests(disable_snapshots=True)

    def test_validate_launch_request_location(self) -> None:
        for raw, expected in (
            (None, 'last'),
            ('', 'last'),
            ('last', 'last'),
            ('after', 'after'),
            ('AFTER', 'after'),
            ('neighbor', 'after'),
            ('before', 'before'),
            ('first', 'first'),
        ):
            req = {} if raw is None else {'location': raw}
            v, err = ctl_server._validate_launch_request('new_tab', req)
            self.assertEqual(err, '', f'Unexpected error for location={raw!r}')
            assert v is not None
            self.assertEqual(v['location'], expected)

        for bad in ('middle', 'end', 123, True):
            v, err = ctl_server._validate_launch_request('new_tab', {'location': bad})
            self.assertIsNone(v)
            self.assertIn('invalid location', err)

    def _setup_workspace(
        self,
        tab_specs: list[dict[str, object]],
        *,
        active_idx: int = 0,
    ) -> tuple[types.SimpleNamespace, _FakeTabManager, list[_FakeTab], dict[int, object]]:
        ws_seen: set[str] = set()
        tabs: list[_FakeTab] = []
        win_map: dict[int, object] = {}
        next_wid = 10
        for idx, spec in enumerate(tab_specs):
            ws_id = str(spec.get('ws_id', 'w1'))
            sname = f'devbox:{ws_id}'
            if ws_id not in ws_seen:
                ws_seen.add(ws_id)
                registry.register_os_window_workspace(
                    1,
                    host='devbox',
                    ws_id=ws_id,
                    ws_name=ws_id,
                    client_id='cid1',
                    owner_host='mac',
                    session_name=sname,
                )
            panes_spec = spec.get('panes')
            if panes_spec is None:
                panes_spec = [{
                    'session': spec.get('session', f'kmux_{ws_id}_p{idx + 1}'),
                    'pin_icon': spec.get('pin_icon', ''),
                }]
            wins = []
            for p in panes_spec:
                wid = next_wid
                next_wid += 1
                uv: dict[str, str] = {}
                sess = str(p.get('session') or '')
                if sess:
                    uv['shpool_session'] = sess
                    uv['shpool_host'] = 'devbox'
                    uv['shpool_ws_id'] = ws_id
                pin = str(p.get('pin_icon') or '')
                if pin:
                    uv['pin_icon'] = pin
                if p.get('aux'):
                    uv['kmux_aux_pane'] = '1'
                w = _make_win(wid, session_name=sname, user_vars=uv)
                wins.append(w)
                win_map[wid] = w
                if sess:
                    registry.register_pane(wid, host='devbox', session=sess, ws_id=ws_id, ws_name=ws_id)
            tab = _FakeTab(
                int(spec.get('tid', 100 + idx)),
                wins,
                session_name=sname,
                name=str(spec.get('name', '')),
            )
            tabs.append(tab)

        tm = _FakeTabManager(1, tabs, active_idx=active_idx)
        for t in tabs:
            _bind_tab(t, tm)
        boss = types.SimpleNamespace(
            all_tab_managers=[tm],
            os_window_map={1: tm},
            window_id_map=win_map,
            active_window=tm.active_tab.active_window if tm.active_tab else None,
            active_tab=tm.active_tab,
        )
        return (boss, tm, tabs, win_map)

    def _run_new_tab(
        self,
        boss: types.SimpleNamespace,
        tm: _FakeTabManager,
        req: dict[str, object],
        *,
        new_tid: int = 999,
        new_wid: int = 999,
    ) -> dict[str, object]:
        def fake_launch(_boss, launch_args, *, op, target_tab, orig_win, use_os_panel=False, child_death_callback=None):
            self.assertEqual(op, 'new_tab')
            keep_focus = '--keep-focus' in launch_args
            sname = ''
            for a in launch_args:
                if a.startswith('--add-to-session='):
                    sname = a.split('=', 1)[1]
            nw = _make_win(new_wid, session_name=sname)
            nt = _FakeTab(new_tid, [nw], session_name=sname)
            _bind_tab(nt, tm)
            prev_active = tm.active_tab
            tm.tabs.append(nt)
            if not keep_focus:
                tm.set_active_tab(nt)
            elif prev_active is not None:
                # Mirror Kitty: --keep-focus leaves active_tab unchanged
                self.assertIs(tm.active_tab, prev_active)
            boss.window_id_map[new_wid] = nw
            return nw

        with mock.patch.object(ctl_server, '_invoke_kitty_launch', side_effect=fake_launch), \
             mock.patch.object(ctl_server, '_flush_workspace_save_from_bg'), \
             mock.patch.object(ctl_server.ws_sync, 'schedule_save'), \
             mock.patch.object(ctl_server.shpool_state, 'sync_tab_bar_filter'):
            return ctl_server._op_launch(boss, 'devbox', 'new_tab', req)

    def test_locations_unpinned_tabs(self) -> None:
        # default / last -> end
        boss, tm, tabs, _ = self._setup_workspace([
            {'tid': 1, 'session': 'kmux_w1_p1'},
            {'tid': 2, 'session': 'kmux_w1_p2'},
            {'tid': 3, 'session': 'kmux_w1_p3'},
        ], active_idx=0)
        res = self._run_new_tab(boss, tm, {'caller_session': 'kmux_w1_p1'})
        self.assertTrue(res['ok'])
        self.assertEqual([t.id for t in tm.tabs], [1, 2, 3, 999])
        self.assertEqual(tm.active_tab.id, 999)

        # after (from tab 1) -> between 1 and 2
        boss, tm, tabs, _ = self._setup_workspace([
            {'tid': 1, 'session': 'kmux_w1_p1'},
            {'tid': 2, 'session': 'kmux_w1_p2'},
            {'tid': 3, 'session': 'kmux_w1_p3'},
        ], active_idx=0)
        res = self._run_new_tab(boss, tm, {'caller_session': 'kmux_w1_p1', 'location': 'after'})
        self.assertTrue(res['ok'])
        self.assertEqual([t.id for t in tm.tabs], [1, 999, 2, 3])
        self.assertEqual(tm.active_tab.id, 999)
        self.assertEqual(tm.swap_calls, [(3, 2), (2, 1)])
        self.assertEqual(tm.history, [1])  # single history entry from 1 -> 999, no extra pollution

        # neighbor alias (from tab 2) -> between 2 and 3
        boss, tm, tabs, _ = self._setup_workspace([
            {'tid': 1, 'session': 'kmux_w1_p1'},
            {'tid': 2, 'session': 'kmux_w1_p2'},
            {'tid': 3, 'session': 'kmux_w1_p3'},
        ], active_idx=1)
        res = self._run_new_tab(boss, tm, {'caller_session': 'kmux_w1_p2', 'location': 'neighbor'})
        self.assertTrue(res['ok'])
        self.assertEqual([t.id for t in tm.tabs], [1, 2, 999, 3])
        self.assertEqual(tm.active_tab.id, 999)

        # before (from tab 2) -> between 1 and 2
        boss, tm, tabs, _ = self._setup_workspace([
            {'tid': 1, 'session': 'kmux_w1_p1'},
            {'tid': 2, 'session': 'kmux_w1_p2'},
            {'tid': 3, 'session': 'kmux_w1_p3'},
        ], active_idx=1)
        res = self._run_new_tab(boss, tm, {'caller_session': 'kmux_w1_p2', 'location': 'before'})
        self.assertTrue(res['ok'])
        self.assertEqual([t.id for t in tm.tabs], [1, 999, 2, 3])
        self.assertEqual(tm.active_tab.id, 999)

        # first -> index 0
        boss, tm, tabs, _ = self._setup_workspace([
            {'tid': 1, 'session': 'kmux_w1_p1'},
            {'tid': 2, 'session': 'kmux_w1_p2'},
            {'tid': 3, 'session': 'kmux_w1_p3'},
        ], active_idx=2)
        res = self._run_new_tab(boss, tm, {'caller_session': 'kmux_w1_p3', 'location': 'first'})
        self.assertTrue(res['ok'])
        self.assertEqual([t.id for t in tm.tabs], [999, 1, 2, 3])
        self.assertEqual(tm.active_tab.id, 999)

    def test_pinned_tab_group_is_never_split(self) -> None:
        specs = [
            {'tid': 1, 'session': 'kmux_w1_p1', 'pin_icon': 'A'},
            {'tid': 2, 'session': 'kmux_w1_p2', 'pin_icon': 'B'},
            # Multi-pane unnamed tab where secondary sibling is pinned -> renders as pinned tab
            {
                'tid': 3,
                'name': '',
                'panes': [
                    {'session': 'kmux_w1_p3'},
                    {'session': 'kmux_w1_p3b', 'pin_icon': 'C'},
                ],
            },
            # Explicitly named multi-pane tab with stale secondary pin_icon -> NOT pinned
            {
                'tid': 4,
                'name': 'work',
                'panes': [
                    {'session': 'kmux_w1_p4'},
                    {'session': 'kmux_w1_p4b', 'pin_icon': 'X'},
                ],
            },
            {'tid': 5, 'session': 'kmux_w1_p5'},
        ]

        # Calling `after` from P1 (tid=1) skips P2 (2) and multi-pane pinned P3 (3), landing before work (4)
        boss, tm, _, _ = self._setup_workspace(specs, active_idx=0)
        res = self._run_new_tab(boss, tm, {'caller_session': 'kmux_w1_p1', 'location': 'after'})
        self.assertTrue(res['ok'])
        self.assertEqual([t.id for t in tm.tabs], [1, 2, 3, 999, 4, 5])

        # Calling `after` from multi-pane pinned P3 (tid=3, via its non-pinned pane) also lands between 3 and 4
        boss, tm, _, _ = self._setup_workspace(specs, active_idx=2)
        res = self._run_new_tab(boss, tm, {'caller_session': 'kmux_w1_p3', 'location': 'after'})
        self.assertTrue(res['ok'])
        self.assertEqual([t.id for t in tm.tabs], [1, 2, 3, 999, 4, 5])

        # Calling `after` from explicitly named tab 4 (unpinned) lands between 4 and 5
        boss, tm, _, _ = self._setup_workspace(specs, active_idx=3)
        res = self._run_new_tab(boss, tm, {'caller_session': 'kmux_w1_p4', 'location': 'after'})
        self.assertTrue(res['ok'])
        self.assertEqual([t.id for t in tm.tabs], [1, 2, 3, 4, 999, 5])

        # Calling `before` from P2 (tid=2) skips backward past P1 (1) so pinned group is not split
        boss, tm, _, _ = self._setup_workspace(specs, active_idx=1)
        res = self._run_new_tab(boss, tm, {'caller_session': 'kmux_w1_p2', 'location': 'before'})
        self.assertTrue(res['ok'])
        self.assertEqual([t.id for t in tm.tabs], [999, 1, 2, 3, 4, 5])

        # All tabs pinned -> `after` lands at the end after the last pinned tab
        boss, tm, _, _ = self._setup_workspace([
            {'tid': 1, 'session': 'kmux_w1_p1', 'pin_icon': 'A'},
            {'tid': 2, 'session': 'kmux_w1_p2', 'pin_icon': 'B'},
        ], active_idx=0)
        res = self._run_new_tab(boss, tm, {'caller_session': 'kmux_w1_p1', 'location': 'after'})
        self.assertTrue(res['ok'])
        self.assertEqual([t.id for t in tm.tabs], [1, 2, 999])

    def test_interleaved_multi_session_tabs_stay_session_scoped(self) -> None:
        # w1 tabs: 1(pin), 3(pin), 5(unpinned), 6(unpinned)
        # w2 tabs interleaved at positions 1 and 3: 2, 4
        specs = [
            {'tid': 1, 'ws_id': 'w1', 'session': 'kmux_w1_p1', 'pin_icon': 'A'},
            {'tid': 2, 'ws_id': 'w2', 'session': 'kmux_w2_p1'},
            {'tid': 3, 'ws_id': 'w1', 'session': 'kmux_w1_p2', 'pin_icon': 'B'},
            {'tid': 4, 'ws_id': 'w2', 'session': 'kmux_w2_p2'},
            {'tid': 5, 'ws_id': 'w1', 'session': 'kmux_w1_p3'},
            {'tid': 6, 'ws_id': 'w1', 'session': 'kmux_w1_p4'},
        ]
        boss, tm, _, _ = self._setup_workspace(specs, active_idx=0)
        res = self._run_new_tab(boss, tm, {'caller_session': 'kmux_w1_p1', 'location': 'after'})
        self.assertTrue(res['ok'])
        w1_order = [t.id for t in tm.tabs if t.created_in_session_name == 'devbox:w1']
        w2_order = [t.id for t in tm.tabs if t.created_in_session_name == 'devbox:w2']
        self.assertEqual(w1_order, [1, 3, 999, 5, 6])
        self.assertEqual(w2_order, [2, 4])

        # `first` in w2 places new tab before w2's first tab (tid=2), leaving w1 untouched
        boss, tm, _, _ = self._setup_workspace(specs, active_idx=3)
        res = self._run_new_tab(boss, tm, {'caller_session': 'kmux_w2_p2', 'location': 'first'})
        self.assertTrue(res['ok'])
        w1_order = [t.id for t in tm.tabs if t.created_in_session_name == 'devbox:w1']
        w2_order = [t.id for t in tm.tabs if t.created_in_session_name == 'devbox:w2']
        self.assertEqual(w1_order, [1, 3, 5, 6])
        self.assertEqual(w2_order, [999, 2, 4])

    def test_background_caller_and_dont_take_focus_keeps_active_tab_synced(self) -> None:
        # Active tab is tid=3 (index 2); caller is background tab tid=1 (index 0)
        boss, tm, _, _ = self._setup_workspace([
            {'tid': 1, 'session': 'kmux_w1_p1'},
            {'tid': 2, 'session': 'kmux_w1_p2'},
            {'tid': 3, 'session': 'kmux_w1_p3'},
        ], active_idx=2)

        # dont_take_focus=True with location='after' from tid=1 inserts at index 1, shifting tid=3 from index 2 -> 3
        res = self._run_new_tab(
            boss,
            tm,
            {'caller_session': 'kmux_w1_p1', 'location': 'after', 'dont_take_focus': True},
        )
        self.assertTrue(res['ok'])
        self.assertEqual([t.id for t in tm.tabs], [1, 999, 2, 3])
        # Active tab MUST still be tid=3 (at its shifted index 3), with zero history pollution!
        self.assertEqual(tm.active_tab.id, 3)
        self.assertEqual(tm._active_tab_idx, 3)
        self.assertEqual(tm.history, [])
        self.assertEqual(tm.set_active_idx_calls, [(3, False)])

    def test_nested_os_panel_overlay_resolves_originating_tab_and_places_after(self) -> None:
        boss, tm, tabs, win_map = self._setup_workspace([
            {'tid': 1, 'session': 'kmux_w1_p1'},
            {'tid': 2, 'session': 'kmux_w1_p2'},
            {'tid': 3, 'session': 'kmux_w1_p3'},
        ], active_idx=0)
        orig_wid = tabs[0].windows[0].id

        # Simulate nested floating os-panel overlay O2 whose kmux_caller_wid propagated from tab 1
        w_ov2 = _make_win(
            88,
            os_window_id=9,
            session_name='',
            user_vars={'kmux_ephemeral_panel': '1', 'kmux_caller_wid': str(orig_wid)},
        )
        t_ov2 = _FakeTab(900, [w_ov2], session_name='')
        tm_ov2 = _FakeTabManager(9, [t_ov2], active_idx=0)
        _bind_tab(t_ov2, tm_ov2)
        boss.all_tab_managers.append(tm_ov2)
        boss.os_window_map[9] = tm_ov2
        win_map[88] = w_ov2
        boss.active_window = w_ov2
        registry.register_pane(88, host='devbox', session='', pane_token='ov2-tok', ctl_host='devbox')

        res = self._run_new_tab(
            boss,
            tm,
            {'caller_token': 'ov2-tok', 'caller_wid': orig_wid, 'location': 'after'},
        )
        self.assertTrue(res['ok'])
        self.assertEqual([t.id for t in tm.tabs], [1, 999, 2, 3])
        self.assertEqual(tm.active_tab.id, 999)

    def test_explicit_target_anchors_new_tab_placement(self) -> None:
        boss, tm, _, _ = self._setup_workspace([
            {'tid': 1, 'session': 'kmux_w1_p1'},
            {'tid': 2, 'session': 'kmux_w1_p2'},
            {'tid': 3, 'session': 'kmux_w1_p3'},
        ], active_idx=0)
        # Caller is tab 1, but explicit --target points to tab 2 -> inserts between 2 and 3
        res = self._run_new_tab(
            boss,
            tm,
            {'caller_session': 'kmux_w1_p1', 'target': 'kmux_w1_p2', 'location': 'after'},
        )
        self.assertTrue(res['ok'])
        self.assertEqual([t.id for t in tm.tabs], [1, 2, 999, 3])
        self.assertEqual(tm.active_tab.id, 999)


if __name__ == '__main__':
    unittest.main()
