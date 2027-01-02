"""Unit tests for alert cycling, notify mode persistence, tab_bar_filter, and tab finder snapshot."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import types
from typing import Any
import unittest
from unittest import mock

_TESTS_DIR = os.path.dirname(os.path.realpath(__file__))
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)
import _bootstrap  # noqa: E402,F401

from kitty_mux import actions_nav
from kitty_mux import ctl_server
from kitty_mux import registry
from kitty_mux import state as shpool_state
from kitty_mux import telemetry


class _FakeWindow:
    def __init__(
        self,
        wid: int,
        *,
        user_vars: dict[str, str] | None = None,
        program_status: list[dict[str, Any]] | None = None,
        title: str = '',
        needs_attention: bool = False,
        destroyed: bool = False,
        os_window_id: int = 1,
        session_name: str = '',
        last_cmd_end_notification: Any = None,
    ) -> None:
        self.id = wid
        self.os_window_id = os_window_id
        self.user_vars: dict[str, str] = dict(user_vars or {})
        self.program_status: list[dict[str, Any]] = list(program_status or [])
        self.title = title or f'win-{wid}'
        self.needs_attention = needs_attention
        self.destroyed = destroyed
        self.created_in_session_name = session_name
        self.last_cmd_end_notification = last_cmd_end_notification
        self.is_focused = False
        self.cwd_of_child = '/tmp'
        self.child = types.SimpleNamespace(
            argv=['/bin/zsh'],
            cmdline=['/bin/zsh'],
            foreground_processes=[],
            foreground_cmdline=[],
        )
        self._tab: Any = None

    def tabref(self) -> Any:
        return self._tab

    def set_user_var(self, key: str, value: str) -> None:
        if value:
            self.user_vars[key] = value
        else:
            self.user_vars.pop(key, None)


class _FakeTab:
    def __init__(
        self,
        tid: int,
        windows: list[_FakeWindow],
        *,
        name: str = '',
        title: str = '',
        session_name: str = '',
    ) -> None:
        self.id = tid
        self.windows = list(windows)
        self.active_window: Any = windows[0] if windows else None
        self.name = name
        self.title = title or name or f'tab-{tid}'
        self.created_in_session_name = session_name
        self.active_session_name = session_name
        self._current_layout_name = 'splits'
        self.layout_history: list[str] = []
        self._tm: Any = None
        for w in self.windows:
            w._tab = self
            if session_name and not w.created_in_session_name:
                w.created_in_session_name = session_name

    def tab_manager_ref(self) -> Any:
        return self._tm

    def goto_layout(self, name: str) -> None:
        self._current_layout_name = name
        self.layout_history.append(name)

    def set_active_window(self, win: Any) -> None:
        if win in self.windows:
            self.active_window = win

    def relayout_borders(self) -> None:
        pass


class _FakeTabManager:
    def __init__(
        self,
        os_window_id: int,
        tabs: list[_FakeTab],
        *,
        active_tab_idx: int | None = 0,
    ) -> None:
        self.os_window_id = os_window_id
        self.tabs = list(tabs)
        for t in self.tabs:
            t._tm = self
            for w in t.windows:
                w.os_window_id = os_window_id
        if tabs and active_tab_idx is not None:
            self.active_tab_idx: int | None = active_tab_idx
            self.active_tab: Any = tabs[active_tab_idx]
        else:
            self.active_tab_idx = active_tab_idx
            self.active_tab = tabs[0] if tabs else None
        self.dirty_count = 0

    def set_active_tab(self, tab: Any) -> None:
        if tab in self.tabs:
            self.active_tab = tab
            self.active_tab_idx = self.tabs.index(tab)

    def mark_tab_bar_dirty(self) -> None:
        self.dirty_count += 1


class _FakeBoss:
    def __init__(self, tab_managers: list[_FakeTabManager], active_tm_idx: int = 0) -> None:
        self.all_tab_managers = list(tab_managers)
        self.os_window_map = {tm.os_window_id: tm for tm in tab_managers}
        self.active_tab_manager = tab_managers[active_tm_idx] if tab_managers else None
        self.window_id_map: dict[int, Any] = {}
        self.all_windows: list[Any] = []
        for tm in tab_managers:
            for t in tm.tabs:
                for w in t.windows:
                    self.window_id_map[w.id] = w
                    self.all_windows.append(w)
        self.notification_manager = None

    @property
    def active_window(self) -> Any:
        if self.active_tab_manager is None or self.active_tab_manager.active_tab is None:
            return None
        return self.active_tab_manager.active_tab.active_window


class _BaseNotifyTest(unittest.TestCase):
    @staticmethod
    def _read_json(path: str) -> Any:
        with open(path, encoding='utf-8') as f:
            return json.load(f)

    def setUp(self) -> None:
        registry.reset_for_tests()
        actions_nav.reset_alert_cycle_for_tests()
        self._pv_tmp = tempfile.TemporaryDirectory(prefix='kmux-pv-test-')
        self._env_patch = mock.patch.dict(os.environ, {'KITTY_MUX_PANE_VARS_DIR': self._pv_tmp.name})
        self._env_patch.start()
        with telemetry._LOCK:
            telemetry._NOTIFICATIONS.clear()

    def tearDown(self) -> None:
        actions_nav._wait_remote_pane_vars_for_tests(timeout=2.0)
        actions_nav.reset_alert_cycle_for_tests()
        with telemetry._LOCK:
            telemetry._NOTIFICATIONS.clear()
        self._env_patch.stop()
        self._pv_tmp.cleanup()
        registry.reset_for_tests()


class TestClassifyAlertTab(_BaseNotifyTest):
    def _mock_agent(self, status_by_wid: dict[int, str] | None = None, grace_wids: set[int] | None = None):
        smap = status_by_wid or {}
        gset = grace_wids or set()
        return (
            mock.patch.object(telemetry, 'effective_agent_status', side_effect=lambda w: smap.get(w.id, '')),
            mock.patch.object(telemetry, 'is_window_in_shpool_attach_grace', side_effect=lambda w: w.id in gset),
        )

    def test_high_and_low_classification_rules(self) -> None:
        w_bell = _FakeWindow(1, needs_attention=True)
        w_notif = _FakeWindow(2)
        telemetry.record_notification(2, 'Build finished')
        w_done = _FakeWindow(3)
        w_input = _FakeWindow(4)
        w_err = _FakeWindow(5)
        w_now = _FakeWindow(6, user_vars={'pin_icon': 'C', 'pin_badge': 'now'})
        w_0m = _FakeWindow(7, user_vars={'pin_icon': 'C', 'pin_badge': '0m'})
        w_prio_hi = _FakeWindow(8, user_vars={'notify_priority': 'high'})

        w_run = _FakeWindow(9, needs_attention=True)  # running suppresses bell from High
        w_num = _FakeWindow(10, user_vars={'pin_icon': 'M', 'pin_badge': '3'})
        w_tbadge = _FakeWindow(11, user_vars={'tab_badge': '2'})
        w_prio_lo = _FakeWindow(12, user_vars={'notify_priority': 'low'})
        w_25m = _FakeWindow(13, user_vars={'pin_icon': 'C', 'pin_badge': '25m'})

        p1, p2 = self._mock_agent({3: 'done', 4: 'needs_input', 5: 'error', 9: 'running'})
        with p1, p2:
            for w in (w_bell, w_notif, w_done, w_input, w_err, w_now, w_0m, w_prio_hi):
                hw, lw = actions_nav._classify_alert_tab(_FakeTab(100 + w.id, [w]))
                self.assertIs(hw, w, f'expected High for wid={w.id}')
                self.assertIsNone(lw, f'expected no Low for wid={w.id}')

            for w in (w_run, w_num, w_tbadge, w_prio_lo):
                hw, lw = actions_nav._classify_alert_tab(_FakeTab(200 + w.id, [w]))
                self.assertIsNone(hw, f'expected no High for wid={w.id}')
                self.assertIs(lw, w, f'expected Low for wid={w.id}')

            # Non-alert countdown (25m) is neither High nor Low (tmux parity)
            self.assertEqual(actions_nav._classify_alert_tab(_FakeTab(300, [w_25m])), (None, None))

    def test_p1_5_title_badge_regex_gated_on_pin_icon(self) -> None:
        w_unpinned_num = _FakeWindow(21, title='man (1)')
        w_unpinned_now = _FakeWindow(22, title='docs (now)')
        w_unpinned_dot = _FakeWindow(23, title='notes·0m')
        w_pinned_now = _FakeWindow(24, title='calendar·now', user_vars={'pin_icon': 'C'})
        w_pinned_0m = _FakeWindow(25, title='calendar·0m', user_vars={'pin_icon': 'C'})
        w_pinned_num = _FakeWindow(26, title='chat (4)', user_vars={'pin_icon': 'M'})
        w_pinned_25m = _FakeWindow(27, title='calendar·25m', user_vars={'pin_icon': 'C'})

        p1, p2 = self._mock_agent()
        with p1, p2:
            self.assertEqual(actions_nav._classify_alert_tab(_FakeTab(1, [w_unpinned_num])), (None, None))
            self.assertEqual(actions_nav._classify_alert_tab(_FakeTab(2, [w_unpinned_now])), (None, None))
            self.assertEqual(actions_nav._classify_alert_tab(_FakeTab(3, [w_unpinned_dot])), (None, None))
            self.assertEqual(actions_nav._classify_alert_tab(_FakeTab(4, [w_pinned_now])), (w_pinned_now, None))
            self.assertEqual(actions_nav._classify_alert_tab(_FakeTab(5, [w_pinned_0m])), (w_pinned_0m, None))
            self.assertEqual(actions_nav._classify_alert_tab(_FakeTab(6, [w_pinned_num])), (None, w_pinned_num))
            self.assertEqual(actions_nav._classify_alert_tab(_FakeTab(7, [w_pinned_25m])), (None, None))

    def test_mute_none_grace_and_split_exclude_order(self) -> None:
        w_none = _FakeWindow(31, needs_attention=True, user_vars={'notify_priority': 'none'})
        w_ok = _FakeWindow(32, needs_attention=True)
        w_grace = _FakeWindow(33, needs_attention=True)
        w_dead = _FakeWindow(34, needs_attention=True, destroyed=True)

        p1, p2 = self._mock_agent({33: 'done'}, grace_wids={33})
        with p1, p2:
            # notify_priority='none' skips only that pane, not its sibling
            self.assertEqual(actions_nav._classify_alert_tab(_FakeTab(10, [w_none, w_ok])), (w_ok, None))
            # attach grace suppresses bell and done
            self.assertEqual(actions_nav._classify_alert_tab(_FakeTab(11, [w_grace])), (None, None))
            # destroyed window ignored
            self.assertEqual(actions_nav._classify_alert_tab(_FakeTab(12, [w_dead])), (None, None))

            # start_after_window + exclude_window rotates split order after active pane
            s1 = _FakeWindow(41, needs_attention=True)
            s2 = _FakeWindow(42, needs_attention=True)
            s3 = _FakeWindow(43, needs_attention=True)
            tab = _FakeTab(13, [s1, s2, s3])
            hw, _ = actions_nav._classify_alert_tab(tab, exclude_window=s2, start_after_window=s2)
            self.assertIs(hw, s3)
            hw2, _ = actions_nav._classify_alert_tab(tab, exclude_window=s3, start_after_window=s3)
            self.assertIs(hw2, s1)


class TestHandleNextAlert(_BaseNotifyTest):
    def test_p0_1_persistent_high_on_active_tab_reaches_pass2_low_tier(self) -> None:
        w1 = _FakeWindow(1, user_vars={'pin_icon': 'C', 'pin_badge': 'now'})
        w2 = _FakeWindow(2)
        t1 = _FakeTab(10, [w1])
        t2 = _FakeTab(20, [w2])
        tm = _FakeTabManager(1, [t1, t2], active_tab_idx=0)
        boss = _FakeBoss([tm])

        with mock.patch.object(telemetry, 'effective_agent_status', side_effect=lambda w: 'running' if w.id == 2 else ''), \
             mock.patch.object(telemetry, 'is_window_in_shpool_attach_grace', return_value=False), \
             mock.patch.object(actions_nav, '_classify_alert_tab', wraps=actions_nav._classify_alert_tab) as spy_cls, \
             mock.patch.object(ctl_server, 'sync_servers_for_boss'), \
             mock.patch.object(shpool_state, 'sync_tab_bar_filter'):
            actions_nav.handle_next_alert(['kitten', 'next_alert'], w1.id, boss, w1, t1)

        self.assertIs(tm.active_tab, t2)
        self.assertIs(t2.active_window, w2)
        # Single-pass classification: t2 classified once (NOT twice across High + Low passes)
        self.assertEqual(spy_cls.call_count, 1)

    def test_p0_1_multi_pane_split_cycling_visits_all_panes_and_tabs(self) -> None:
        p1 = _FakeWindow(11)
        p2 = _FakeWindow(12)
        p3 = _FakeWindow(13)
        p4 = _FakeWindow(21)
        t1 = _FakeTab(100, [p1, p2, p3])
        t2 = _FakeTab(200, [p4])
        tm = _FakeTabManager(1, [t1, t2], active_tab_idx=0)
        boss = _FakeBoss([tm])

        visited: list[tuple[int, int]] = []
        with mock.patch.object(telemetry, 'effective_agent_status', return_value='needs_input'), \
             mock.patch.object(telemetry, 'is_window_in_shpool_attach_grace', return_value=False), \
             mock.patch.object(ctl_server, 'sync_servers_for_boss'), \
             mock.patch.object(shpool_state, 'sync_tab_bar_filter'):
            for _ in range(4):
                cur_t = tm.active_tab
                cur_w = cur_t.active_window
                actions_nav.handle_next_alert(['kitten', 'next_alert'], cur_w.id, boss, cur_w, cur_t)
                visited.append((tm.active_tab.id, tm.active_tab.active_window.id))

        self.assertEqual(visited, [(100, 12), (100, 13), (200, 21), (100, 11)])

    def test_p0_1_active_tab_fallback_clears_stale_or_stays_silent(self) -> None:
        # Case A: clearable stale alert on active pane -> calls clear_tab_alerts, no empty toast
        w_stale = _FakeWindow(51, needs_attention=True)
        t_stale = _FakeTab(500, [w_stale])
        tm_stale = _FakeTabManager(1, [t_stale], active_tab_idx=0)
        boss_stale = _FakeBoss([tm_stale])

        with mock.patch.object(telemetry, 'effective_agent_status', return_value=''), \
             mock.patch.object(telemetry, 'is_window_in_shpool_attach_grace', return_value=False), \
             mock.patch.object(actions_nav.common, 'notify') as m_notify:
            actions_nav.handle_next_alert(['kitten', 'next_alert'], w_stale.id, boss_stale, w_stale, t_stale)

        self.assertFalse(w_stale.needs_attention)
        self.assertGreaterEqual(tm_stale.dirty_count, 1)
        m_notify.assert_not_called()

        # Case B: persistent non-clearable alert on sole active pane -> does not notify
        w_pers = _FakeWindow(52, user_vars={'notify_priority': 'high'})
        t_pers = _FakeTab(501, [w_pers])
        tm_pers = _FakeTabManager(1, [t_pers], active_tab_idx=0)
        boss_pers = _FakeBoss([tm_pers])

        with mock.patch.object(telemetry, 'effective_agent_status', return_value='needs_input'), \
             mock.patch.object(telemetry, 'is_window_in_shpool_attach_grace', return_value=False), \
             mock.patch.object(telemetry, 'clear_tab_alerts') as m_clear, \
             mock.patch.object(actions_nav.common, 'notify') as m_notify:
            actions_nav.handle_next_alert(['kitten', 'next_alert'], w_pers.id, boss_pers, w_pers, t_pers)

        m_clear.assert_not_called()
        m_notify.assert_not_called()

        # Case C: no active alerts anywhere -> does not notify
        w_clean = _FakeWindow(53)
        t_clean = _FakeTab(502, [w_clean])
        tm_clean = _FakeTabManager(1, [t_clean], active_tab_idx=0)
        boss_clean = _FakeBoss([tm_clean])

        with mock.patch.object(telemetry, 'effective_agent_status', return_value=''), \
             mock.patch.object(telemetry, 'is_window_in_shpool_attach_grace', return_value=False), \
             mock.patch.object(telemetry, 'clear_tab_alerts') as m_clear, \
             mock.patch.object(actions_nav.common, 'notify') as m_notify:
            actions_nav.handle_next_alert(['kitten', 'next_alert'], w_clean.id, boss_clean, w_clean, t_clean)

        m_clear.assert_not_called()
        m_notify.assert_not_called()

    def test_p0_2_cross_os_window_traversal_order_and_focus(self) -> None:
        # Win 1: [t1_0 (low), t1_1 (active, clean), t1_2 (low)]
        # Win 2: [t2_0 (low)]
        # Win 3: [t3_0 (high)]
        w1_0 = _FakeWindow(101, user_vars={'notify_priority': 'low'})
        w1_1 = _FakeWindow(102)
        w1_2 = _FakeWindow(103, user_vars={'notify_priority': 'low'})
        w2_0 = _FakeWindow(201, user_vars={'notify_priority': 'low'})
        w3_0 = _FakeWindow(301, needs_attention=True)

        t1_0, t1_1, t1_2 = _FakeTab(10, [w1_0]), _FakeTab(11, [w1_1]), _FakeTab(12, [w1_2])
        t2_0 = _FakeTab(20, [w2_0])
        t3_0 = _FakeTab(30, [w3_0])

        tm1 = _FakeTabManager(1, [t1_0, t1_1, t1_2], active_tab_idx=1)
        tm2 = _FakeTabManager(2, [t2_0], active_tab_idx=0)
        tm3 = _FakeTabManager(3, [t3_0], active_tab_idx=0)
        boss = _FakeBoss([tm1, tm2, tm3], active_tm_idx=0)

        with mock.patch.object(telemetry, 'effective_agent_status', return_value=''), \
             mock.patch.object(telemetry, 'is_window_in_shpool_attach_grace', return_value=False), \
             mock.patch.object(actions_nav.common, 'focus_os_window_safe') as m_focus, \
             mock.patch.object(ctl_server, 'sync_servers_for_boss'), \
             mock.patch.object(shpool_state, 'sync_tab_bar_filter'):
            # High alert in OS Win 3 wins over Low alerts in Win 1 & Win 2
            actions_nav.handle_next_alert(['kitten', 'next_alert'], w1_1.id, boss, w1_1, t1_1)
            self.assertIs(tm3.active_tab, t3_0)
            m_focus.assert_called_once_with(3)

            # Clear High alert in Win 3, replace with Low; trace exact wrap-around order:
            # From Win 1 t1_1 -> Win 1 t1_2 (same OS win, no focus_os_window_safe)
            w3_0.needs_attention = False
            w3_0.user_vars['notify_priority'] = 'low'
            m_focus.reset_mock()
            actions_nav.handle_next_alert(['kitten', 'next_alert'], w1_1.id, boss, w1_1, t1_1)
            self.assertIs(tm1.active_tab, t1_2)
            m_focus.assert_not_called()

            # From Win 1 t1_2 -> Win 2 t2_0 (cross OS win -> focuses 2)
            actions_nav.handle_next_alert(['kitten', 'next_alert'], w1_2.id, boss, w1_2, t1_2)
            self.assertIs(tm2.active_tab, t2_0)
            m_focus.assert_called_once_with(2)

            # Now Win 2 is active; next jump goes to Win 3 t3_0
            boss.active_tab_manager = tm2
            m_focus.reset_mock()
            actions_nav.handle_next_alert(['kitten', 'next_alert'], w2_0.id, boss, w2_0, t2_0)
            self.assertIs(tm3.active_tab, t3_0)
            m_focus.assert_called_once_with(3)

            # Now Win 1 active at t1_2 with NO alerts in Win 2/3 -> wraps to Win 1 t1_0
            boss.active_tab_manager = tm1
            w2_0.user_vars.clear()
            w3_0.user_vars.clear()
            m_focus.reset_mock()
            actions_nav.handle_next_alert(['kitten', 'next_alert'], w1_2.id, boss, w1_2, t1_2)
            self.assertIs(tm1.active_tab, t1_0)
            m_focus.assert_not_called()

    def test_p2_1_none_active_tab_idx_guard(self) -> None:
        w1 = _FakeWindow(1)
        w2 = _FakeWindow(2, needs_attention=True)
        t1, t2 = _FakeTab(10, [w1]), _FakeTab(20, [w2])
        tm = _FakeTabManager(1, [t1, t2], active_tab_idx=None)
        tm.active_tab = t1
        boss = _FakeBoss([tm])

        with mock.patch.object(telemetry, 'effective_agent_status', return_value=''), \
             mock.patch.object(telemetry, 'is_window_in_shpool_attach_grace', return_value=False), \
             mock.patch.object(ctl_server, 'sync_servers_for_boss'), \
             mock.patch.object(shpool_state, 'sync_tab_bar_filter'):
            actions_nav.handle_next_alert(['kitten', 'next_alert'], w1.id, boss, w1, t1)

        self.assertIs(tm.active_tab, t2)

    def test_persistent_high_cycles_through_all_low_tabs_without_ping_pong(self) -> None:
        w_dash1 = _FakeWindow(17, user_vars={'pin_icon': 'R', 'pin_badge': '10'})
        w_dash2 = _FakeWindow(21, user_vars={'pin_icon': 'D', 'pin_badge': '1'})
        # Dual-tier pane: persistent High (needs_input) AND Low (notify_always='1')
        w_blocked = _FakeWindow(24, user_vars={'notify_always': '1'})
        w_run1 = _FakeWindow(25)
        w_run2 = _FakeWindow(33)

        t_dash1 = _FakeTab(17, [w_dash1], name='review-dash')
        t_dash2 = _FakeTab(21, [w_dash2], name='docs-dash')
        t_blocked = _FakeTab(24, [w_blocked], name='blocked-agent')
        t_run1 = _FakeTab(25, [w_run1], name='worker-a')
        t_run2 = _FakeTab(33, [w_run2], name='worker-b')

        tm = _FakeTabManager(1, [t_dash1, t_dash2, t_blocked, t_run1, t_run2], active_tab_idx=4)
        boss = _FakeBoss([tm])

        statuses = {24: 'needs_input', 25: 'running', 33: 'running'}
        visited: list[int] = []
        with mock.patch.object(telemetry, 'effective_agent_status', side_effect=lambda w: statuses.get(w.id, '')), \
             mock.patch.object(telemetry, 'is_window_in_shpool_attach_grace', return_value=False), \
             mock.patch.object(ctl_server, 'sync_servers_for_boss'), \
             mock.patch.object(shpool_state, 'sync_tab_bar_filter'):
            # Lap 1 (started on 33): visits 24 (High) -> 25 -> 17 -> 21, then wraps cleanly to 24
            # Lap 2: visits 25 -> 33 -> 17 -> 21 -> 24 (every alert tab once, no ping-pong or double-visit)
            for _ in range(10):
                cur_t = tm.active_tab
                cur_w = cur_t.active_window
                actions_nav.handle_next_alert(['kitten', 'next_alert'], cur_w.id, boss, cur_w, cur_t)
                visited.append(tm.active_tab.id)

        self.assertEqual(visited, [24, 25, 17, 21, 24, 25, 33, 17, 21, 24])

    def test_multiple_persistent_high_tabs_reach_low_preempt_and_reset(self) -> None:
        w_idle = _FakeWindow(1)
        w_hi1 = _FakeWindow(2, user_vars={'pin_icon': 'C', 'pin_badge': 'now'})
        w_hi2 = _FakeWindow(3)
        w_lo1 = _FakeWindow(4, user_vars={'pin_icon': 'R', 'pin_badge': '4'})
        w_lo2 = _FakeWindow(5)
        t_idle = _FakeTab(1, [w_idle], name='home')
        t_hi1 = _FakeTab(2, [w_hi1], name='cal')
        t_hi2 = _FakeTab(3, [w_hi2], name='blocked')
        t_lo1 = _FakeTab(4, [w_lo1], name='review-dash')
        t_lo2 = _FakeTab(5, [w_lo2], name='worker')

        tm = _FakeTabManager(1, [t_idle, t_hi1, t_hi2, t_lo1, t_lo2], active_tab_idx=0)
        boss = _FakeBoss([tm])

        statuses = {3: 'needs_input', 5: 'running'}
        now_box = [100.0]

        def _press() -> int:
            cur_t = tm.active_tab
            cur_w = cur_t.active_window
            actions_nav.handle_next_alert(['kitten', 'next_alert'], cur_w.id, boss, cur_w, cur_t)
            return tm.active_tab.id

        with mock.patch.object(telemetry, 'effective_agent_status', side_effect=lambda w: statuses.get(w.id, '')), \
             mock.patch.object(telemetry, 'is_window_in_shpool_attach_grace', return_value=False), \
             mock.patch.object(actions_nav.time, 'monotonic', side_effect=lambda: now_box[0]), \
             mock.patch.object(ctl_server, 'sync_servers_for_boss'), \
             mock.patch.object(shpool_state, 'sync_tab_bar_filter'):
            # 1. Two persistent High tabs followed by two Low tabs -> visits ALL 4 before wrapping
            seq = [_press() for _ in range(5)]
            self.assertEqual(seq, [2, 3, 4, 5, 2])

            # 2. Mid-cycle preemption: advance to 3 -> 4 (Low) -> 5 (Low); if 4 becomes High (done),
            #    the very next press preempts immediately to 4!
            self.assertEqual(_press(), 3)
            self.assertEqual(_press(), 4)
            self.assertEqual(_press(), 5)
            statuses[4] = 'done'
            self.assertEqual(_press(), 4)
            # Simulate focus clearing transient 'done' on 4
            statuses.pop(4, None)

            # 3. Manual tab switch resets cycle -> jumps to first High (2)
            tm.set_active_tab(t_lo2)
            self.assertEqual(_press(), 2)

            # 4. Idle timeout resets cycle -> after waiting > timeout on 3, jumps back to High (2)
            self.assertEqual(_press(), 3)
            now_box[0] += actions_nav._ALERT_CYCLE_TIMEOUT_SECONDS + 1.0
            self.assertEqual(_press(), 2)

            # 5. Transient High ('done') cleared on focus can preempt again if a new 'done' arrives
            #    (3 was the starting High pane of this cycle, 2 is current -> new High on 5 wins immediately!)
            statuses[5] = 'done'
            self.assertEqual(_press(), 5)
            statuses[5] = 'running'  # cleared on focus
            self.assertEqual(_press(), 4)
            statuses[5] = 'done'  # new completion arrives mid-cycle!
            self.assertEqual(_press(), 5)

    def test_p1_10_cross_workspace_bookkeeping_canonical_key_history_and_ctl_sync(self) -> None:
        sn_a = shpool_state.make_kitty_session_name('devbox', 'wsA')
        sn_b = shpool_state.make_kitty_session_name('devbox', 'wsB')
        registry.register_os_window_workspace(
            1, host='devbox', ws_id='wsA', ws_name='alpha', client_id='c1', owner_host='mac', session_name=sn_a,
        )
        registry.register_os_window_workspace(
            1, host='devbox', ws_id='wsB', ws_name='beta', client_id='c1', owner_host='mac', session_name=sn_b,
        )

        # Outgoing tab has a stale unregistered session name -> must canonicalize to '__local__'
        w_orphan = _FakeWindow(1, session_name='devbox:stale_ws')
        w_b = _FakeWindow(2, needs_attention=True, session_name=sn_b)
        t_orphan = _FakeTab(101, [w_orphan], session_name='devbox:stale_ws')
        t_b = _FakeTab(102, [w_b], session_name=sn_b)
        tm = _FakeTabManager(1, [t_orphan, t_b], active_tab_idx=0)
        boss = _FakeBoss([tm])

        recorded_history: list[str] = []
        fake_kitty_session = types.ModuleType('kitty.session')
        fake_kitty_session.append_to_session_history = lambda sn: recorded_history.append(sn)  # type: ignore[attr-defined]
        fake_kitty_pkg = sys.modules.get('kitty') or types.ModuleType('kitty')

        with mock.patch.dict(sys.modules, {'kitty': fake_kitty_pkg, 'kitty.session': fake_kitty_session}), \
             mock.patch.object(telemetry, 'effective_agent_status', return_value=''), \
             mock.patch.object(telemetry, 'is_window_in_shpool_attach_grace', return_value=False), \
             mock.patch.object(ctl_server, 'sync_servers_for_boss') as m_ctl_sync, \
             mock.patch.object(shpool_state, 'sync_tab_bar_filter') as m_filter:
            actions_nav.handle_next_alert(['kitten', 'next_alert'], w_orphan.id, boss, w_orphan, t_orphan)

        self.assertIs(tm.active_tab, t_b)
        self.assertEqual(shpool_state.get_session_active_tab(1, '__local__'), 101)
        self.assertIsNone(shpool_state.get_session_active_tab(1, 'devbox:stale_ws'))
        self.assertEqual(recorded_history, [sn_b])
        m_filter.assert_called_once_with(boss)
        m_ctl_sync.assert_called_once_with(boss)


class TestToggleNotifyModeAndPinTab(_BaseNotifyTest):
    def test_p0_5_p2_2_cycle_toast_clear_alerts_tab_manager_ref_and_local_persistence(self) -> None:
        w1 = _FakeWindow(
            1,
            user_vars={'pin_icon': 'C', 'notify_priority': 'none'},
            needs_attention=True,
            os_window_id=2,
        )
        w2 = _FakeWindow(2, program_status=[{'state': 'done', 'app': 'agent'}], os_window_id=2)
        telemetry.record_notification(1, 'Alert')
        registry.register_pane(1, host='local', session='kmux_lw1_p1', ws_id='lw1', ws_name='main')
        registry.register_pane(2, host='local', session='kmux_lw1_p2', ws_id='lw1', ws_name='main')

        # Pre-seed pane-vars on disk (simulating app-owned notify_priority='none' + pin_icon)
        actions_nav._persist_local_pane_vars('kmux_lw1_p1', {'pin_icon': 'C', 'notify_priority': 'none'})

        t_other = _FakeTab(10, [_FakeWindow(99, os_window_id=1)])
        t_target = _FakeTab(20, [w1, w2])
        tm1 = _FakeTabManager(1, [t_other])
        tm2 = _FakeTabManager(2, [t_target])
        # Active OS window is tm1, while toggle targets t_target on tm2!
        boss = _FakeBoss([tm1, tm2], active_tm_idx=0)

        toasts: list[tuple[str, str]] = []
        with mock.patch.object(actions_nav.common, 'notify', side_effect=lambda _b, _wid, ttl, body: toasts.append((ttl, body))), \
             mock.patch.object(actions_nav.ws_sync, 'schedule_save') as m_sched:
            # 1. regular (or app priority='none') -> muted (app notify_priority preserved!)
            actions_nav.handle_toggle_notify_mode(['kitten', 'toggle_notify_mode'], w1.id, boss, w1, t_target)
            self.assertEqual(w1.user_vars.get('notify_suppress'), '1')
            self.assertEqual(w2.user_vars.get('notify_suppress'), '1')
            self.assertNotIn('notify_always', w1.user_vars)
            self.assertEqual(w1.user_vars.get('notify_priority'), 'none')
            # Alerts cleared immediately on mute
            self.assertFalse(w1.needs_attention)
            self.assertIsNone(telemetry.get_notification(1))
            self.assertEqual(w2.program_status, [])
            # Both tm2 (owning tab manager) and tm1 dirtied, and manifest save scheduled
            self.assertGreaterEqual(tm2.dirty_count, 1)
            self.assertGreaterEqual(tm1.dirty_count, 1)
            m_sched.assert_called_with(boss, 2)
            # Persisted durably to local pane-vars (pin_icon & app notify_priority preserved)
            pv1 = self._read_json(os.path.join(self._pv_tmp.name, 'kmux_lw1_p1.json'))
            pv2 = self._read_json(os.path.join(self._pv_tmp.name, 'kmux_lw1_p2.json'))
            self.assertEqual(pv1, {'pin_icon': 'C', 'notify_priority': 'none', 'notify_suppress': '1'})
            self.assertEqual(pv2, {'notify_suppress': '1'})

            # 2. muted -> always (notify_always='1', decoupled from app notify_priority)
            actions_nav.handle_toggle_notify_mode(['kitten', 'toggle_notify_mode'], w1.id, boss, w1, t_target)
            self.assertNotIn('notify_suppress', w1.user_vars)
            self.assertEqual(w1.user_vars.get('notify_always'), '1')
            self.assertEqual(w2.user_vars.get('notify_always'), '1')
            self.assertEqual(w1.user_vars.get('notify_priority'), 'none')
            pv1 = self._read_json(os.path.join(self._pv_tmp.name, 'kmux_lw1_p1.json'))
            pv2 = self._read_json(os.path.join(self._pv_tmp.name, 'kmux_lw1_p2.json'))
            self.assertEqual(pv1, {'pin_icon': 'C', 'notify_priority': 'none', 'notify_always': '1'})
            self.assertEqual(pv2, {'notify_always': '1'})

            # 3. always -> regular
            actions_nav.handle_toggle_notify_mode(['kitten', 'toggle_notify_mode'], w1.id, boss, w1, t_target)
            self.assertNotIn('notify_suppress', w1.user_vars)
            self.assertNotIn('notify_always', w1.user_vars)
            self.assertEqual(w1.user_vars.get('notify_priority'), 'none')
            pv1 = self._read_json(os.path.join(self._pv_tmp.name, 'kmux_lw1_p1.json'))
            self.assertEqual(pv1, {'pin_icon': 'C', 'notify_priority': 'none'})
            # Empty pane-vars file removed cleanly
            self.assertFalse(os.path.exists(os.path.join(self._pv_tmp.name, 'kmux_lw1_p2.json')))

        self.assertEqual(
            toasts,
            [
                ('Tab Notifications', 'Muted (suppressed)'),
                ('Tab Notifications', 'Always in alert cycle (low priority)'),
                ('Tab Notifications', 'Regular'),
            ],
        )

    def test_p0_5_remote_pane_vars_mux_only_serialized_and_script_execution(self) -> None:
        w = _FakeWindow(71, user_vars={})
        registry.register_pane(71, host='devbox', session='kmux_r1_p1', ws_id='r1', ws_name='dev')
        tab = _FakeTab(70, [w])
        tm = _FakeTabManager(1, [tab])
        boss = _FakeBoss([tm])

        captured: list[tuple[list[str], str]] = []
        first_started = threading.Event()
        allow_first_finish = threading.Event()

        def _fake_run(argv: list[str], **kwargs: Any) -> Any:
            captured.append((list(argv), str(kwargs.get('input') or '')))
            if len(captured) == 1:
                first_started.set()
                allow_first_finish.wait(timeout=2.0)
            return mock.Mock(returncode=0, stdout='', stderr='')

        with mock.patch.object(actions_nav.subprocess, 'run', side_effect=_fake_run), \
             mock.patch.object(actions_nav.common, 'notify'):
            # First toggle: regular -> muted (starts worker thread, blocks inside _fake_run)
            actions_nav.handle_toggle_notify_mode(['kitten', 'toggle_notify_mode'], w.id, boss, w, tab)
            self.assertTrue(first_started.wait(timeout=2.0))
            # Rapid second toggle while first SSH is in flight: muted -> always
            actions_nav.handle_toggle_notify_mode(['kitten', 'toggle_notify_mode'], w.id, boss, w, tab)
            allow_first_finish.set()
            actions_nav._wait_remote_pane_vars_for_tests(timeout=2.0)

        self.assertEqual(len(captured), 2)
        for argv, _payload in captured:
            self.assertIn('ControlMaster=no', argv)
            self.assertIn('BatchMode=yes', argv)
            self.assertTrue(any(arg.startswith('ProxyCommand=') for arg in argv))
            self.assertIn('--', argv)
            self.assertIn('devbox', argv)
        # First write muted, second write strictly ordered AFTER first with always
        self.assertEqual(
            json.loads(captured[0][1]),
            {'kmux_r1_p1': {'notify_suppress': '1', 'notify_always': ''}},
        )
        self.assertEqual(
            json.loads(captured[1][1]),
            {'kmux_r1_p1': {'notify_suppress': '', 'notify_always': '1'}},
        )

        # End-to-end test the remote Python snippet itself locally against a temp pane-vars dir
        py_bin = shutil.which('python3') or '/usr/bin/python3'
        with tempfile.TemporaryDirectory(prefix='kmux-rem-pv-') as rdir:
            env = dict(os.environ, KITTY_MUX_PANE_VARS_DIR=rdir)
            r1 = subprocess.run(
                [py_bin, '-c', actions_nav._REMOTE_PERSIST_PANE_VARS_SRC],
                input=json.dumps({'kmux_r1_p1': {'notify_suppress': '', 'notify_always': '1'}}),
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(r1.returncode, 0, r1.stderr)
            pv_path = os.path.join(rdir, 'kmux_r1_p1.json')
            self.assertEqual(self._read_json(pv_path), {'notify_always': '1'})

            r2 = subprocess.run(
                [py_bin, '-c', actions_nav._REMOTE_PERSIST_PANE_VARS_SRC],
                input=json.dumps({'kmux_r1_p1': {'notify_suppress': '', 'notify_always': ''}}),
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(r2.returncode, 0, r2.stderr)
            self.assertFalse(os.path.exists(pv_path))

    def test_p2_3_handle_pin_tab_persists_and_clears_pane_vars(self) -> None:
        w1 = _FakeWindow(81, user_vars={})
        w2 = _FakeWindow(82, user_vars={'pin_icon': 'C'})
        registry.register_pane(81, host='local', session='kmux_p1_p1', ws_id='p1', ws_name='w')
        registry.register_pane(82, host='local', session='kmux_p1_p2', ws_id='p1', ws_name='w')
        tab = _FakeTab(80, [w1, w2])
        tm = _FakeTabManager(1, [tab])
        boss = _FakeBoss([tm])

        actions_nav._persist_local_pane_vars('kmux_p1_p1', {'pin_badge': '2'})
        actions_nav._persist_local_pane_vars('kmux_p1_p2', {'pin_icon': 'C'})

        with mock.patch.object(actions_nav.ws_sync, 'schedule_save'):
            # Pinning persists pin_icon to pane-vars
            actions_nav.handle_pin_tab(['kitten', 'pin_tab', 'C'], w1.id, boss, w1, tab)
            self.assertEqual(w1.user_vars.get('pin_icon'), 'C')
            self.assertEqual(
                self._read_json(os.path.join(self._pv_tmp.name, 'kmux_p1_p1.json')),
                {'pin_badge': '2', 'pin_icon': 'C'},
            )
            # Unpinning clears pin_icon from user_vars AND pane-vars across all live panes
            actions_nav.handle_pin_tab(['kitten', 'pin_tab', ''], w1.id, boss, w1, tab)

        self.assertNotIn('pin_icon', w1.user_vars)
        self.assertNotIn('pin_icon', w2.user_vars)
        pv1 = self._read_json(os.path.join(self._pv_tmp.name, 'kmux_p1_p1.json'))
        self.assertEqual(pv1, {'pin_badge': '2'})
        self.assertFalse(os.path.exists(os.path.join(self._pv_tmp.name, 'kmux_p1_p2.json')))


class TestSyncTabBarFilter(_BaseNotifyTest):
    def test_p1_10_cross_os_window_local_tabs_do_not_leak(self) -> None:
        # OS Win 1: active workspace devbox:wsA + hidden local tab (id=102)
        w_ws_a = _FakeWindow(11, session_name='devbox:wsA', os_window_id=1)
        w_loc1 = _FakeWindow(12, session_name='', os_window_id=1)
        t_ws_a = _FakeTab(101, [w_ws_a], session_name='devbox:wsA')
        t_loc1 = _FakeTab(102, [w_loc1], session_name='')
        tm1 = _FakeTabManager(1, [t_ws_a, t_loc1], active_tab_idx=0)

        # OS Win 2: active local tabs (id=201, id=202) + hidden workspace devbox:wsB (id=203)
        w_loc2a = _FakeWindow(21, session_name='', os_window_id=2)
        w_loc2b = _FakeWindow(22, session_name='', os_window_id=2)
        w_ws_b = _FakeWindow(23, session_name='devbox:wsB', os_window_id=2)
        t_loc2a = _FakeTab(201, [w_loc2a], session_name='')
        t_loc2b = _FakeTab(202, [w_loc2b], session_name='')
        t_ws_b = _FakeTab(203, [w_ws_b], session_name='devbox:wsB')
        tm2 = _FakeTabManager(2, [t_loc2a, t_loc2b, t_ws_b], active_tab_idx=0)

        boss = _FakeBoss([tm1, tm2], active_tm_idx=0)
        expr = shpool_state.sync_tab_bar_filter(boss)

        self.assertEqual(expr, 'session:^devbox:wsA$ or id:201 or id:202')
        self.assertNotIn('session:^$', expr)
        # Local tabs retain empty created_in_session_name (no Kitty session pollution)
        self.assertEqual(t_loc1.created_in_session_name, '')
        self.assertEqual(t_loc2a.created_in_session_name, '')

        # If running inside Kitty runtime, verify Kitty's own query parser filters accurately
        try:
            from kitty.search_query_parser import search as kitty_search
            import re as _re
        except ImportError:
            return

        all_by_id = {t.id: t for t in (t_ws_a, t_loc1, t_loc2a, t_loc2b, t_ws_b)}

        def _get_matches(loc: str, q: str, cands: set[int]) -> set[int]:
            out: set[int] = set()
            for tid in cands:
                t = all_by_id[tid]
                if loc == 'id' and q == str(t.id):
                    out.add(tid)
                elif loc == 'session' and _re.search(q, t.created_in_session_name) is not None:
                    out.add(tid)
            return out

        win1_visible = kitty_search(expr, ('id', 'session'), {101, 102}, _get_matches)
        win2_visible = kitty_search(expr, ('id', 'session'), {201, 202, 203}, _get_matches)
        self.assertEqual(win1_visible, {101})
        self.assertEqual(win2_visible, {201, 202})

    def test_single_and_homogeneous_os_windows_preserve_session_expressions(self) -> None:
        # Both OS windows showing local tabs -> clean session:^$
        t1 = _FakeTab(101, [_FakeWindow(1, session_name='')], session_name='')
        t2 = _FakeTab(201, [_FakeWindow(2, session_name='')], session_name='')
        boss_loc = _FakeBoss([_FakeTabManager(1, [t1]), _FakeTabManager(2, [t2])])
        self.assertEqual(shpool_state.sync_tab_bar_filter(boss_loc), 'session:^$')

        # Workspace active with hidden local tab in same single OS window -> workspace only
        t_ws = _FakeTab(301, [_FakeWindow(3, session_name='devbox:wsA')], session_name='devbox:wsA')
        t_hl = _FakeTab(302, [_FakeWindow(4, session_name='')], session_name='')
        boss_ws = _FakeBoss([_FakeTabManager(1, [t_ws, t_hl], active_tab_idx=0)])
        self.assertEqual(shpool_state.sync_tab_bar_filter(boss_ws), 'session:^devbox:wsA$')

        # Empty boss -> session:~
        self.assertEqual(shpool_state.sync_tab_bar_filter(_FakeBoss([])), 'session:~')


class TestBuildTabsSnapshot(_BaseNotifyTest):
    def test_p2_4_tabs_snapshot_exposes_alert_agent_mute_and_tab_badge(self) -> None:
        w_alert = _FakeWindow(1, user_vars={'tab_badge': '2'})
        w_alert_sib = _FakeWindow(2, needs_attention=True)
        w_muted = _FakeWindow(3, user_vars={'notify_suppress': '1'}, needs_attention=True)
        w_none = _FakeWindow(4, user_vars={'notify_priority': 'none'}, needs_attention=True)
        w_unpinned_now = _FakeWindow(5, title='man (now)')
        w_pinned_now = _FakeWindow(6, title='cal·now', user_vars={'pin_icon': 'C'})

        t1 = _FakeTab(10, [w_alert, w_alert_sib], name='work')
        t2 = _FakeTab(20, [w_muted], name='muted')
        t3 = _FakeTab(30, [w_none], name='keep')
        t4 = _FakeTab(40, [w_unpinned_now], name='man (now)')
        t5 = _FakeTab(50, [w_pinned_now], name='cal·now')
        tm = _FakeTabManager(1, [t1, t2, t3, t4, t5], active_tab_idx=0)
        boss = _FakeBoss([tm])

        st_map = {1: 'running', 2: 'needs_input', 3: 'done'}
        with mock.patch.object(telemetry, 'effective_agent_status', side_effect=lambda w: st_map.get(w.id, '')), \
             mock.patch.object(telemetry, 'is_window_in_shpool_attach_grace', return_value=False), \
             mock.patch.object(shpool_state, 'detect_remote_context', return_value={'host': None, 'session': None, 'cwd': '/tmp'}):
            snap = actions_nav._build_tabs_snapshot(boss, cur_ow=1)

        by_id = {row['tab_id']: row for row in snap}
        self.assertEqual(by_id[10]['agent_status'], 'needs_input')
        self.assertTrue(by_id[10]['has_alert'])
        self.assertFalse(by_id[10]['notify_suppress'])
        self.assertEqual(by_id[10]['tab_badge'], '2')

        self.assertTrue(by_id[20]['notify_suppress'])
        self.assertFalse(by_id[20]['has_alert'])
        self.assertEqual(by_id[20]['agent_status'], 'done')

        self.assertFalse(by_id[30]['has_alert'])
        self.assertEqual(by_id[30]['notify_priority'], 'none')

        self.assertFalse(by_id[40]['has_alert'])
        self.assertEqual(by_id[40]['pin_badge'], '')

        self.assertTrue(by_id[50]['has_alert'])
        self.assertEqual(by_id[50]['pin_badge'], 'now')


class TestZoomUnzoomOnAlertJump(_BaseNotifyTest):
    def test_next_alert_unzooms_stack_tab_when_jumping_from_another_tab_to_hidden_pane(self) -> None:
        w_cur = _FakeWindow(1)
        w_zoomed = _FakeWindow(2)
        w_hidden_alert = _FakeWindow(3, needs_attention=True)

        t_cur = _FakeTab(10, [w_cur], name='home')
        t_zoomed = _FakeTab(20, [w_zoomed, w_hidden_alert], name='work')
        t_zoomed._current_layout_name = 'stack'
        t_zoomed.active_window = w_zoomed

        # Record exact order: goto_layout('splits') must happen BEFORE set_active_window(w_hidden_alert)
        events: list[tuple[str, Any]] = []
        orig_goto = t_zoomed.goto_layout
        orig_set_win = t_zoomed.set_active_window

        def rec_goto(name: str) -> None:
            events.append(('goto_layout', name))
            orig_goto(name)

        def rec_set_win(win: Any) -> None:
            events.append(('set_active_window', win.id))
            orig_set_win(win)

        t_zoomed.goto_layout = rec_goto  # type: ignore[method-assign]
        t_zoomed.set_active_window = rec_set_win  # type: ignore[method-assign]

        tm = _FakeTabManager(1, [t_cur, t_zoomed], active_tab_idx=0)
        boss = _FakeBoss([tm])

        with mock.patch.object(telemetry, 'effective_agent_status', return_value=''), \
             mock.patch.object(telemetry, 'is_window_in_shpool_attach_grace', return_value=False), \
             mock.patch.object(actions_nav.common, 'focus_os_window_safe'), \
             mock.patch.object(actions_nav.ctl_server, 'sync_servers_for_boss'):
            actions_nav.handle_next_alert(['kitten', 'next_alert'], w_cur.id, boss, w_cur, t_cur)

        self.assertIs(tm.active_tab, t_zoomed)
        self.assertIs(t_zoomed.active_window, w_hidden_alert)
        self.assertEqual(t_zoomed._current_layout_name, 'splits')
        self.assertEqual(events, [('goto_layout', 'splits'), ('set_active_window', w_hidden_alert.id)])

    def test_next_alert_unzooms_stack_tab_when_jumping_within_same_zoomed_tab(self) -> None:
        w_zoomed = _FakeWindow(10)
        w_hidden_alert = _FakeWindow(11, needs_attention=True)
        t_zoomed = _FakeTab(20, [w_zoomed, w_hidden_alert], name='work')
        t_zoomed._current_layout_name = 'stack'
        t_zoomed.active_window = w_zoomed

        tm = _FakeTabManager(1, [t_zoomed], active_tab_idx=0)
        boss = _FakeBoss([tm])

        with mock.patch.object(telemetry, 'effective_agent_status', return_value=''), \
             mock.patch.object(telemetry, 'is_window_in_shpool_attach_grace', return_value=False), \
             mock.patch.object(actions_nav.common, 'focus_os_window_safe'), \
             mock.patch.object(actions_nav.ctl_server, 'sync_servers_for_boss'):
            actions_nav.handle_next_alert(['kitten', 'next_alert'], w_zoomed.id, boss, w_zoomed, t_zoomed)

        self.assertIs(t_zoomed.active_window, w_hidden_alert)
        self.assertEqual(t_zoomed._current_layout_name, 'splits')
        self.assertEqual(t_zoomed.layout_history, ['splits'])

    def test_next_alert_preserves_zoom_when_alert_is_on_already_zoomed_pane(self) -> None:
        w_cur = _FakeWindow(1)
        w_zoomed_alert = _FakeWindow(2, needs_attention=True)
        w_other = _FakeWindow(3)

        t_cur = _FakeTab(10, [w_cur], name='home')
        t_zoomed = _FakeTab(20, [w_zoomed_alert, w_other], name='work')
        t_zoomed._current_layout_name = 'stack'
        t_zoomed.active_window = w_zoomed_alert

        tm = _FakeTabManager(1, [t_cur, t_zoomed], active_tab_idx=0)
        boss = _FakeBoss([tm])

        with mock.patch.object(telemetry, 'effective_agent_status', return_value=''), \
             mock.patch.object(telemetry, 'is_window_in_shpool_attach_grace', return_value=False), \
             mock.patch.object(actions_nav.common, 'focus_os_window_safe'), \
             mock.patch.object(actions_nav.ctl_server, 'sync_servers_for_boss'):
            actions_nav.handle_next_alert(['kitten', 'next_alert'], w_cur.id, boss, w_cur, t_cur)

        self.assertIs(tm.active_tab, t_zoomed)
        self.assertIs(t_zoomed.active_window, w_zoomed_alert)
        self.assertEqual(t_zoomed._current_layout_name, 'stack')
        self.assertEqual(t_zoomed.layout_history, [])


class TestAuxPaneAndLowPriorityCycling(_BaseNotifyTest):
    def test_toggle_notify_mode_always_skips_and_clears_aux_panes(self) -> None:
        w_main = _FakeWindow(1, user_vars={'shpool_session': 'kmux_w1_p1'})
        w_aux = _FakeWindow(
            2,
            title='vcs-dash',
            user_vars={'shpool_session': 'kmux_w1_p2', 'kmux_aux_pane': '1', 'notify_priority': 'low'},
        )
        registry.register_pane(1, host='local', session='kmux_w1_p1', ws_id='w1', ws_name='main')
        registry.register_pane(2, host='local', session='kmux_w1_p2', ws_id='w1', ws_name='main')
        tab = _FakeTab(10, [w_main, w_aux], name='work')
        tm = _FakeTabManager(1, [tab])
        boss = _FakeBoss([tm])

        with mock.patch.object(actions_nav.common, 'notify'):
            # First toggle: always -> regular (clears stale notify_priority on aux too)
            actions_nav.handle_toggle_notify_mode(['kitten', 'toggle_notify_mode'], 1, boss, w_main, tab)
            self.assertNotIn('notify_priority', w_aux.user_vars)
            # Second toggle: regular -> muted (mutes BOTH main and aux)
            actions_nav.handle_toggle_notify_mode(['kitten', 'toggle_notify_mode'], 1, boss, w_main, tab)
            self.assertEqual(w_main.user_vars.get('notify_suppress'), '1')
            self.assertEqual(w_aux.user_vars.get('notify_suppress'), '1')
            # Third toggle: muted -> always (sets notify_always='1' ONLY on non-aux, clears aux)
            actions_nav.handle_toggle_notify_mode(['kitten', 'toggle_notify_mode'], 1, boss, w_main, tab)
            self.assertEqual(w_main.user_vars.get('notify_always'), '1')
            self.assertNotIn('notify_always', w_aux.user_vars)
            self.assertNotIn('notify_priority', w_aux.user_vars)
            self.assertNotIn('notify_suppress', w_aux.user_vars)

    def test_notify_always_survives_app_notify_priority_clear_and_overrides_none(self) -> None:
        from kitty_mux import kmux_ctl, tab_model

        w = _FakeWindow(31, user_vars={'shpool_session': 'kmux_w1_p31'})
        registry.register_pane(31, host='local', session='kmux_w1_p31', ws_id='w1', ws_name='main')
        tab = _FakeTab(30, [w], name='doc-tab')
        tm = _FakeTabManager(1, [tab])
        boss = _FakeBoss([tm])

        with mock.patch.object(actions_nav.common, 'notify'), \
             mock.patch.object(actions_nav.ws_sync, 'schedule_save'):
            # Toggle twice: regular -> muted -> always
            actions_nav.handle_toggle_notify_mode(['kitten', 'toggle_notify_mode'], 31, boss, w, tab)
            actions_nav.handle_toggle_notify_mode(['kitten', 'toggle_notify_mode'], 31, boss, w, tab)
        self.assertEqual(w.user_vars.get('notify_always'), '1')
        self.assertNotIn('notify_priority', w.user_vars)

        # Simulate app reporting a passive badge (`notify_priority='low'`, `tab_badge='D1'`)
        # and then clearing its transient priority (`notify_priority=''`, `tab_badge=''`).
        w.user_vars['tab_badge'] = 'D1'
        w.user_vars['notify_priority'] = 'low'
        kmux_ctl.persist_pane_vars('kmux_w1_p31', {'tab_badge': 'D1', 'notify_priority': 'low'}, pane_vars_dir=self._pv_tmp.name)
        w.user_vars.pop('tab_badge', None)
        w.user_vars.pop('notify_priority', None)
        kmux_ctl.persist_pane_vars('kmux_w1_p31', {'tab_badge': '', 'notify_priority': ''}, pane_vars_dir=self._pv_tmp.name)

        # User's `notify_always` MUST remain intact in user_vars AND pane-vars!
        self.assertEqual(w.user_vars.get('notify_always'), '1')
        self.assertEqual(self._read_json(os.path.join(self._pv_tmp.name, 'kmux_w1_p31.json')), {'notify_always': '1'})
        summary = tab_model.summarize_tab(windows=[w], active_window=w)
        self.assertTrue(summary['notify_always'])
        self.assertTrue(summary['has_low_alert'])
        self.assertEqual(actions_nav._classify_alert_window(w, 'doc-tab'), (False, True))

        # User's `notify_always='1'` overrides app-level `notify_priority='none'`
        w.user_vars['notify_priority'] = 'none'
        summary_none = tab_model.summarize_tab(windows=[w], active_window=w)
        self.assertTrue(summary_none['notify_always'])
        self.assertTrue(summary_none['has_low_alert'])
        self.assertEqual(actions_nav._classify_alert_window(w, 'doc-tab'), (False, True))

        # App passive alert (`tab_badge` + `notify_priority='low'`) without `notify_always`
        # must NOT fool toggle_notify_mode into thinking the tab is already Always.
        w_app = _FakeWindow(32, user_vars={'shpool_session': 'kmux_w1_p32', 'tab_badge': 'D1', 'notify_priority': 'low'})
        registry.register_pane(32, host='local', session='kmux_w1_p32', ws_id='w1', ws_name='main')
        tab_app = _FakeTab(31, [w_app], name='passive-doc')
        tm_app = _FakeTabManager(1, [tab_app])
        boss_app = _FakeBoss([tm_app])
        with mock.patch.object(actions_nav.common, 'notify'), \
             mock.patch.object(actions_nav.ws_sync, 'schedule_save'):
            actions_nav.handle_toggle_notify_mode(['kitten', 'toggle_notify_mode'], 32, boss_app, w_app, tab_app)
        self.assertEqual(w_app.user_vars.get('notify_suppress'), '1')
        self.assertEqual(w_app.user_vars.get('notify_priority'), 'low')

    def test_next_alert_skips_same_tab_aux_and_bare_low_priority_splits(self) -> None:
        w_agent = _FakeWindow(10, user_vars={'shpool_session': 'kmux_w1_p1', 'notify_priority': 'low'})
        w_aux = _FakeWindow(
            11,
            title='vcs-dash',
            user_vars={'shpool_session': 'kmux_w1_p2', 'kmux_aux_pane': '1', 'notify_priority': 'low'},
        )
        w_sib = _FakeWindow(12, user_vars={'shpool_session': 'kmux_w1_p3', 'notify_priority': 'low'})
        w_other = _FakeWindow(20, user_vars={'shpool_session': 'kmux_w1_p4', 'notify_priority': 'low'})

        t_cur = _FakeTab(1, [w_agent, w_aux, w_sib], name='work')
        t_cur.active_window = w_agent
        t_other = _FakeTab(2, [w_other], name='next')
        tm = _FakeTabManager(1, [t_cur, t_other], active_tab_idx=0)
        boss = _FakeBoss([tm])

        with mock.patch.object(telemetry, 'effective_agent_status', return_value=''), \
             mock.patch.object(telemetry, 'is_window_in_shpool_attach_grace', return_value=False), \
             mock.patch.object(actions_nav.common, 'focus_os_window_safe'), \
             mock.patch.object(ctl_server, 'sync_servers_for_boss'), \
             mock.patch.object(shpool_state, 'sync_tab_bar_filter'):
            # Must jump to t_other instead of bouncing to w_aux or w_sib in t_cur
            actions_nav.handle_next_alert(['kitten', 'next_alert'], w_agent.id, boss, w_agent, t_cur)
            self.assertIs(tm.active_tab, t_other)
            self.assertIs(t_other.active_window, w_other)

        # If a non-aux sibling has a real per-pane Low item (e.g. tab_badge), still jump to it
        tm.set_active_tab(t_cur)
        t_cur.active_window = w_agent
        w_sib.user_vars['tab_badge'] = '1'
        with mock.patch.object(telemetry, 'effective_agent_status', return_value=''), \
             mock.patch.object(telemetry, 'is_window_in_shpool_attach_grace', return_value=False), \
             mock.patch.object(actions_nav.common, 'focus_os_window_safe'), \
             mock.patch.object(ctl_server, 'sync_servers_for_boss'), \
             mock.patch.object(shpool_state, 'sync_tab_bar_filter'):
            actions_nav.handle_next_alert(['kitten', 'next_alert'], w_agent.id, boss, w_agent, t_cur)
            self.assertIs(tm.active_tab, t_cur)
            self.assertIs(t_cur.active_window, w_sib)

    def test_next_alert_into_tab_with_aux_badge_focuses_primary_non_aux_pane(self) -> None:
        w_cur = _FakeWindow(1)
        w_other_aux = _FakeWindow(
            2,
            title='vcs-dash',
            user_vars={'shpool_session': 'kmux_w2_p1', 'kmux_aux_pane': '1', 'tab_badge': '\uf0e55'},
        )
        w_other_main = _FakeWindow(3, user_vars={'shpool_session': 'kmux_w2_p2'})
        t_cur = _FakeTab(10, [w_cur], name='cur')
        t_other = _FakeTab(20, [w_other_aux, w_other_main], name='other')
        tm = _FakeTabManager(1, [t_cur, t_other], active_tab_idx=0)
        boss = _FakeBoss([tm])

        with mock.patch.object(telemetry, 'effective_agent_status', return_value=''), \
             mock.patch.object(telemetry, 'is_window_in_shpool_attach_grace', return_value=False), \
             mock.patch.object(actions_nav.common, 'focus_os_window_safe'), \
             mock.patch.object(ctl_server, 'sync_servers_for_boss'), \
             mock.patch.object(shpool_state, 'sync_tab_bar_filter'):
            actions_nav.handle_next_alert(['kitten', 'next_alert'], w_cur.id, boss, w_cur, t_cur)
            self.assertIs(tm.active_tab, t_other)
            self.assertIs(t_other.active_window, w_other_main)

    def test_hotkeys_panel_removes_unbound_map_override(self) -> None:
        from kitty_mux import hotkeys_panel

        with tempfile.TemporaryDirectory(prefix='kmux-hk-test-') as td:
            inc = os.path.join(td, 'defaults.conf')
            main = os.path.join(td, 'kitty.conf')
            with open(inc, 'w', encoding='utf-8') as f:
                f.write(
                    'map cmd+a kitten kitty_mux/kitten.py next_alert\n'
                    'map cmd+shift+a kitten kitty_mux/kitten.py toggle_notify_mode\n'
                )
            with open(main, 'w', encoding='utf-8') as f:
                f.write(
                    f'include {inc}\n'
                    'map cmd+a no_op\n'
                    'map cmd+d kitten kitty_mux/kitten.py next_alert\n'
                )
            parsed = hotkeys_panel.parse_kitty_hotkeys(main)
            tools = dict((desc, keys) for keys, desc in parsed.get('tools', []))
            keys_str = tools.get('Jump to next alerted tab / agent', '')
            self.assertIn('D', keys_str)
            self.assertNotIn('A', keys_str)


if __name__ == '__main__':
    unittest.main()
