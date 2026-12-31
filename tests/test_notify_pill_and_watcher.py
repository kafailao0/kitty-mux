"""Unit tests for notification pill parity, watcher/ctl_server pipeline, attach grace, ssh pane-vars, and telemetry (P0-2..P0-4, P1-1..P1-12, P2-1..P2-4)."""

from __future__ import annotations

import argparse
import base64
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import types
import unittest
from typing import Any
from unittest import mock

_PKG_DIR = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
_PKG_PARENT = os.path.dirname(_PKG_DIR)
if _PKG_PARENT not in sys.path:
    sys.path.insert(0, _PKG_PARENT)

from kitty_mux import actions_common
from kitty_mux import ctl_server
from kitty_mux import kmux_ctl
from kitty_mux import mux as shpool_mux
from kitty_mux import plugins as mux_plugins
from kitty_mux import registry
from kitty_mux import ssh as mux_ssh
from kitty_mux import state as shpool_state
from kitty_mux import telemetry


class _FakeWin:
    def __init__(
        self,
        wid: int,
        *,
        user_vars: dict[str, str] | None = None,
        program_status: list[dict[str, Any]] | None = None,
        is_focused: bool = False,
        needs_attention: bool = False,
        destroyed: bool = False,
        title: str = '',
        created_at: int = 0,
        cmdline: list[str] | None = None,
        fg_procs: list[dict[str, Any]] | None = None,
        os_window_id: int = 1,
        session_name: str = '',
    ) -> None:
        self.id = wid
        self.user_vars = dict(user_vars or {})
        self.program_status: list[dict[str, Any]] = list(program_status or [])
        self.is_focused = is_focused
        self.needs_attention = needs_attention
        self.destroyed = destroyed
        self.title = title or f'win-{wid}'
        self.created_at = created_at
        self.os_window_id = os_window_id
        self.created_in_session_name = session_name
        self.child = types.SimpleNamespace(
            argv=list(cmdline or ['/bin/zsh']),
            foreground_processes=list(fg_procs or []),
            cwd='/tmp',
            foreground_cwd='/tmp',
        )
        self.cwd_of_child = '/tmp'
        self.last_cmd_end_notification: Any = None
        self._tab: Any = None

    def tabref(self) -> Any:
        return self._tab

    def set_user_var(self, k: str, v: str | None) -> None:
        if v is None or v == '':
            self.user_vars.pop(k, None)
        else:
            self.user_vars[k] = v


class _FakeTab:
    def __init__(
        self,
        tid: int,
        windows: list[_FakeWin],
        *,
        name: str = '',
        title: str = '',
        layout_name: str = 'splits',
        session_name: str = '',
        active_window: _FakeWin | None = None,
    ) -> None:
        self.id = tid
        self.windows = list(windows)
        self.active_window = active_window or (windows[0] if windows else None)
        self.name = name
        self.title = title or name or f'tab-{tid}'
        self.current_layout = types.SimpleNamespace(name=layout_name)
        self._current_layout_name = layout_name
        self.session_name = session_name
        self.active_session_name = session_name
        self.relayout_calls = 0
        for w in self.windows:
            w._tab = self
            if session_name and not w.created_in_session_name:
                w.created_in_session_name = session_name

    def relayout_borders(self) -> None:
        self.relayout_calls += 1


class _FakeTM:
    def __init__(self, os_wid: int, tabs: list[_FakeTab], *, active_tab: _FakeTab | None = None) -> None:
        self.os_window_id = os_wid
        self.tabs = list(tabs)
        self.active_tab = active_tab or (tabs[0] if tabs else None)
        self.active_window = self.active_tab.active_window if self.active_tab else None
        self.dirty_count = 0

    def mark_tab_bar_dirty(self) -> None:
        self.dirty_count += 1


class _FakeBoss:
    def __init__(self, tms: list[_FakeTM], nm: Any = None) -> None:
        self.all_tab_managers = list(tms)
        self.os_window_map = {tm.os_window_id: tm for tm in tms}
        self.active_tab_manager = tms[0] if tms else None
        self.active_window = tms[0].active_window if tms else None
        self.window_id_map: dict[int, _FakeWin] = {}
        self.all_windows: list[_FakeWin] = []
        for tm in tms:
            for t in tm.tabs:
                for w in t.windows:
                    self.window_id_map[w.id] = w
                    self.all_windows.append(w)
        self.notification_manager = nm


class _FakeScreen:
    def __init__(self, columns: int = 120) -> None:
        self.columns = columns
        self.cursor = types.SimpleNamespace(x=0, fg=0, bg=0, bold=False, italic=False)
        self.drawn: list[tuple[str, int, int, bool]] = []

    def draw(self, text: str) -> None:
        self.drawn.append((text, self.cursor.fg, self.cursor.bg, self.cursor.bold))
        self.cursor.x += len(text)


class _FakeNotifMgr:
    def __init__(self) -> None:
        self.sent: list[tuple[Any, int]] = []
        self.closed: list[Any] = []
        self.purged: list[Any] = []
        self.in_progress_notification_commands: dict[int, Any] = {}
        self._next_id = 1

    def create_notification_cmd(self) -> Any:
        return types.SimpleNamespace(title='', body='', only_when=None, identifier='')

    def notify_with_command(self, cmd: Any, channel_id: int, *args: Any, **kwargs: Any) -> int:
        nid = self._next_id
        self._next_id += 1
        cmd.channel_id = channel_id
        self.sent.append((cmd, channel_id))
        self.in_progress_notification_commands[nid] = cmd
        return nid

    def close_notification(self, nid: Any) -> None:
        self.closed.append(nid)
        self.in_progress_notification_commands.pop(nid, None)

    def purge_notification(self, cmd: Any) -> None:
        self.purged.append(cmd)


class TestRightPillAndTabStyling(unittest.TestCase):
    def setUp(self) -> None:
        registry.reset_for_tests()
        with telemetry._LOCK:
            telemetry._NOTIFICATIONS.clear()
            telemetry._ATTACH_GRACE_TS.clear()
            telemetry._ACTIVE_GRACE_WIDS.clear()

    def _import_tab_bar(self) -> Any:
        try:
            from kitty_mux import tab_bar
            return tab_bar
        except ImportError:
            self.skipTest('requires Kitty runtime')

    def test_right_pill_aggregates_globally_and_filters_destroyed_and_muted(self) -> None:
        tab_bar = self._import_tab_bar()
        w1 = _FakeWin(1, is_focused=True, os_window_id=1)
        w2_done = _FakeWin(2, user_vars={'agent_status': 'done'}, os_window_id=2)
        w3_dead = _FakeWin(3, user_vars={'agent_status': 'error'}, needs_attention=True, destroyed=True, os_window_id=2)
        w4_muted_a = _FakeWin(4, user_vars={'notify_suppress': '1', 'agent_status': 'done'}, os_window_id=2)
        w5_muted_b = _FakeWin(5, needs_attention=True, os_window_id=2)
        w6_none = _FakeWin(
            6,
            user_vars={'notify_priority': 'none', 'agent_status': 'done', 'tab_badge': '\uf0e59'},
            needs_attention=True,
            os_window_id=2,
        )

        t1 = _FakeTab(10, [w1])
        t2 = _FakeTab(20, [w2_done, w3_dead])
        t3 = _FakeTab(30, [w4_muted_a, w5_muted_b])
        t4 = _FakeTab(40, [w6_none])
        tm1 = _FakeTM(1, [t1])
        tm2 = _FakeTM(2, [t2, t3, t4])
        boss = _FakeBoss([tm1, tm2])

        with mock.patch.object(tab_bar, 'get_boss', return_value=boss), \
             mock.patch.object(telemetry, 'effective_agent_status', side_effect=lambda w: w.user_vars.get('agent_status', '')), \
             mock.patch.object(telemetry, 'detect_remote_context', return_value={'host': None, 'session': None, 'cwd': '/tmp'}), \
             mock.patch.object(tab_bar.mux_config, 'feature_enabled', return_value=False), \
             mock.patch.object(tab_bar.mux_plugins, 'collect_pills', return_value=[]):
            snap = tab_bar._build_os_window_snapshot(1)
            pills = tab_bar._build_right_pills(1, snapshot=snap)

        self.assertEqual(len(pills), 1)
        segs, bg = pills[0]
        self.assertEqual(bg, tab_bar.C_YELLOW)
        self.assertEqual(segs[0][0], f'{tab_bar.ICON_BELL} \u27141')
        self.assertNotIn('\u2716', segs[0][0])
        self.assertNotIn('\uf0e5', segs[0][0])

    def test_right_pill_high_priority_and_pin_badge_0m_now_and_vcs_badges(self) -> None:
        tab_bar = self._import_tab_bar()
        # 1. notify_priority='high' triggers yellow numeric fallback pill
        w_hi = _FakeWin(11, user_vars={'notify_priority': 'high'})
        tm_hi = _FakeTM(1, [_FakeTab(101, [w_hi])])
        boss_hi = _FakeBoss([tm_hi])
        with mock.patch.object(tab_bar, 'get_boss', return_value=boss_hi), \
             mock.patch.object(telemetry, 'effective_agent_status', return_value=''), \
             mock.patch.object(telemetry, 'detect_remote_context', return_value={'host': None, 'session': None, 'cwd': '/tmp'}), \
             mock.patch.object(tab_bar.mux_config, 'feature_enabled', return_value=False), \
             mock.patch.object(tab_bar.mux_plugins, 'collect_pills', return_value=[]):
            pills = tab_bar._build_right_pills(1, snapshot=tab_bar._build_os_window_snapshot(1))
        self.assertEqual(pills[0][1], tab_bar.C_YELLOW)
        self.assertEqual(pills[0][0][0][0], f'{tab_bar.ICON_BELL} 1')

        # 2. Pinned title fallback '0m' triggers yellow; unpinned '(now)' is ignored!
        w_pin0m = _FakeWin(12, user_vars={'pin_icon': '\U000f00ed'}, title='calendar·0m')
        w_unpin = _FakeWin(13, user_vars={}, title='docs (now)')
        tm_p = _FakeTM(1, [_FakeTab(102, [w_pin0m]), _FakeTab(103, [w_unpin])])
        boss_p = _FakeBoss([tm_p])
        with mock.patch.object(tab_bar, 'get_boss', return_value=boss_p), \
             mock.patch.object(telemetry, 'effective_agent_status', return_value=''), \
             mock.patch.object(telemetry, 'detect_remote_context', return_value={'host': None, 'session': None, 'cwd': '/tmp'}), \
             mock.patch.object(tab_bar.mux_config, 'feature_enabled', return_value=False), \
             mock.patch.object(tab_bar.mux_plugins, 'collect_pills', return_value=[]):
            pills_p = tab_bar._build_right_pills(1, snapshot=tab_bar._build_os_window_snapshot(1))
        self.assertEqual(pills_p[0][1], tab_bar.C_YELLOW)
        self.assertEqual(pills_p[0][0][0][0], f'{tab_bar.ICON_BELL} 1')

        # 3. VCS tab_badge counts appear in normal grey pill in tmux order
        w_vcs1 = _FakeWin(14, user_vars={'tab_badge': '\uf0e53'})
        w_vcs2 = _FakeWin(15, user_vars={'tab_badge': '\uf0e52 \uf4274', 'agent_status': 'running'})
        tm_v = _FakeTM(1, [_FakeTab(104, [w_vcs1, w_vcs2])])
        boss_v = _FakeBoss([tm_v])
        with mock.patch.object(tab_bar, 'get_boss', return_value=boss_v), \
             mock.patch.object(telemetry, 'effective_agent_status', side_effect=lambda w: w.user_vars.get('agent_status', '')), \
             mock.patch.object(telemetry, 'detect_remote_context', return_value={'host': None, 'session': None, 'cwd': '/tmp'}), \
             mock.patch.object(tab_bar.mux_config, 'feature_enabled', return_value=False), \
             mock.patch.object(tab_bar.mux_plugins, 'collect_pills', return_value=[]):
            pills_v = tab_bar._build_right_pills(1, snapshot=tab_bar._build_os_window_snapshot(1))
        self.assertEqual(pills_v[0][1], tab_bar.C_SURFACE1)
        self.assertEqual(pills_v[0][0][0][0], f'{tab_bar.ICON_BELL} \u27261 \uf0e55 \uf4274')

    def test_right_pill_per_pane_focused_split_and_focused_error(self) -> None:
        tab_bar = self._import_tab_bar()
        # Focused split has needs_input -> grey; unfocused split in SAME active tab has needs_input -> yellow!
        w_foc = _FakeWin(21, user_vars={'agent_status': 'needs_input'}, is_focused=True)
        w_sib = _FakeWin(22, user_vars={}, is_focused=False)
        t_split = _FakeTab(201, [w_foc, w_sib], active_window=w_foc)
        tm = _FakeTM(1, [t_split])
        boss = _FakeBoss([tm])

        with mock.patch.object(tab_bar, 'get_boss', return_value=boss), \
             mock.patch.object(telemetry, 'effective_agent_status', side_effect=lambda w: w.user_vars.get('agent_status', '')), \
             mock.patch.object(telemetry, 'detect_remote_context', return_value={'host': None, 'session': None, 'cwd': '/tmp'}), \
             mock.patch.object(tab_bar.mux_config, 'feature_enabled', return_value=False), \
             mock.patch.object(tab_bar.mux_plugins, 'collect_pills', return_value=[]):
            pills_foc = tab_bar._build_right_pills(1, snapshot=tab_bar._build_os_window_snapshot(1))
        self.assertEqual(pills_foc[0][1], tab_bar.C_SURFACE1)
        self.assertEqual(pills_foc[0][0][0][0], f'{tab_bar.ICON_BELL} ?1')

        # Now unfocused split in active tab hits needs_input -> MUST be yellow (aligned with watcher.py)
        w_foc.user_vars['agent_status'] = ''
        w_sib.user_vars['agent_status'] = 'needs_input'
        with mock.patch.object(tab_bar, 'get_boss', return_value=boss), \
             mock.patch.object(telemetry, 'effective_agent_status', side_effect=lambda w: w.user_vars.get('agent_status', '')), \
             mock.patch.object(telemetry, 'detect_remote_context', return_value={'host': None, 'session': None, 'cwd': '/tmp'}), \
             mock.patch.object(tab_bar.mux_config, 'feature_enabled', return_value=False), \
             mock.patch.object(tab_bar.mux_plugins, 'collect_pills', return_value=[]):
            pills_sib = tab_bar._build_right_pills(1, snapshot=tab_bar._build_os_window_snapshot(1))
        self.assertEqual(pills_sib[0][1], tab_bar.C_YELLOW)

        # Focused error -> grey (never stuck yellow); unfocused error -> yellow
        w_foc.user_vars['agent_status'] = 'error'
        w_sib.user_vars['agent_status'] = ''
        with mock.patch.object(tab_bar, 'get_boss', return_value=boss), \
             mock.patch.object(telemetry, 'effective_agent_status', side_effect=lambda w: w.user_vars.get('agent_status', '')), \
             mock.patch.object(telemetry, 'detect_remote_context', return_value={'host': None, 'session': None, 'cwd': '/tmp'}), \
             mock.patch.object(tab_bar.mux_config, 'feature_enabled', return_value=False), \
             mock.patch.object(tab_bar.mux_plugins, 'collect_pills', return_value=[]):
            pills_ferr = tab_bar._build_right_pills(1, snapshot=tab_bar._build_os_window_snapshot(1))
        self.assertEqual(pills_ferr[0][1], tab_bar.C_SURFACE1)

        w_foc.user_vars['agent_status'] = ''
        w_sib.user_vars['agent_status'] = 'error'
        with mock.patch.object(tab_bar, 'get_boss', return_value=boss), \
             mock.patch.object(telemetry, 'effective_agent_status', side_effect=lambda w: w.user_vars.get('agent_status', '')), \
             mock.patch.object(telemetry, 'detect_remote_context', return_value={'host': None, 'session': None, 'cwd': '/tmp'}), \
             mock.patch.object(tab_bar.mux_config, 'feature_enabled', return_value=False), \
             mock.patch.object(tab_bar.mux_plugins, 'collect_pills', return_value=[]):
            pills_uerr = tab_bar._build_right_pills(1, snapshot=tab_bar._build_os_window_snapshot(1))
        self.assertEqual(pills_uerr[0][1], tab_bar.C_YELLOW)

    def test_right_tray_eviction_order_preserves_kb_mode_and_notify(self) -> None:
        tab_bar = self._import_tab_bar()
        w_alert = _FakeWin(31, user_vars={'agent_status': 'done'})
        tm = _FakeTM(1, [_FakeTab(301, [w_alert])])
        boss = _FakeBoss([tm])

        plugin_pills = [
            (15, [('QUOTA 50%', tab_bar.C_TEXT, False)], tab_bar.C_SURFACE1),
            (30, [('DEV ok', tab_bar.C_TEXT, False)], tab_bar.C_SURFACE1),
            (40, [('AUTH 6d', tab_bar.C_TEXT, False)], tab_bar.C_SURFACE1),
        ]
        sys_metrics = {'ok': True, 'cpu_pct': 20, 'ram_pct': 40, 'disk_pct': 50}
        with mock.patch.object(tab_bar, 'get_boss', return_value=boss), \
             mock.patch.object(tab_bar, '_active_keyboard_mode', return_value='prefix'), \
             mock.patch.object(telemetry, 'effective_agent_status', return_value='done'), \
             mock.patch.object(telemetry, 'detect_remote_context', return_value={'host': None, 'session': None, 'cwd': '/tmp'}), \
             mock.patch.object(telemetry, 'ensure_poller_started'), \
             mock.patch.object(telemetry, 'get_host_telemetry', return_value=sys_metrics), \
             mock.patch.object(tab_bar.mux_config, 'feature_enabled', return_value=True), \
             mock.patch.object(tab_bar.mux_plugins, 'collect_pills', return_value=plugin_pills):
            snap = tab_bar._build_os_window_snapshot(1)
            entries = tab_bar._build_right_pills_with_meta(1, snapshot=snap)

        # Full display order: kb_mode(5), notify(10), quota(15), sysstat(20), dev(30), auth(40)
        self.assertEqual([e[0] for e in entries], [5, 10, 15, 20, 30, 40])

        # Narrow bar: fit only 2 pills -> MUST keep kb_mode(5) and notify(10), dropping sysstat/plugins first!
        kb_w = tab_bar._pill_width(entries[0][3])
        notify_w = tab_bar._pill_width(entries[1][3])
        kept = tab_bar._fit_right_pills(entries, kb_w + 1 + notify_w + 1)
        self.assertEqual(len(kept), 2)
        self.assertEqual(kept[0][0][0][0], tab_bar.ICON_PREFIX)
        self.assertIn('\u27141', kept[1][0][0][0])

        # Verify _draw_right_tray actually renders them onto a narrow screen
        scr = _FakeScreen(columns=40)
        scr.cursor.x = 25
        with mock.patch.object(tab_bar, '_build_right_pills_with_meta', return_value=entries):
            tab_bar._draw_right_tray(scr, 0, tab_end=25, os_window_id=1, snapshot=snap)
        rendered = ''.join(t for t, _, _, _ in scr.drawn)
        self.assertIn(tab_bar.ICON_PREFIX, rendered)
        self.assertIn('\u27141', rendered)
        self.assertNotIn('QUOTA', rendered)

    def test_tab_summary_and_pill_respect_notify_priority_none_and_multipan_pin_badge(self) -> None:
        tab_bar = self._import_tab_bar()
        # 1. notify_priority='none': no bell/notif/alert/activity dot, and NOT dimmed!
        w_none = _FakeWin(41, user_vars={'notify_priority': 'none', 'agent_status': 'done'}, needs_attention=True)
        telemetry.record_notification(41, 'Noise', '')
        tab_none = _FakeTab(401, [w_none], name='keep')
        tbd_none = types.SimpleNamespace(
            tab_id=401,
            title='keep',
            layout_name='splits',
            num_windows=1,
            needs_attention=True,
            is_active=False,
            has_activity_since_last_focus=True,
        )
        with mock.patch.object(tab_bar, '_get_tab_obj', return_value=tab_none), \
             mock.patch.object(telemetry, 'detect_remote_context', return_value={'host': None, 'session': None, 'cwd': '/tmp'}), \
             mock.patch.object(telemetry, 'effective_agent_status', return_value='done'):
            info = tab_bar._tab_summary(tbd_none)
        self.assertEqual(info['notify_priority'], 'none')
        self.assertFalse(info['notify_suppress'])
        self.assertFalse(info['has_bell'])
        self.assertFalse(info['has_alert_agent'])
        self.assertFalse(info['has_unread_notif'])

        scr = _FakeScreen(columns=80)
        tab_bar._draw_single_tab_pill(scr, 0, tbd_none, 1, 20, info, kb_mode='', chip_accent=tab_bar.C_TEAL)
        rendered_text = ''.join(t for t, _, _, _ in scr.drawn)
        bgs = {bg for _, _, bg, _ in scr.drawn}
        fgs = {fg for _, fg, _, _ in scr.drawn}
        self.assertNotIn('●', rendered_text)
        self.assertNotIn(tab_bar.C_YELLOW, bgs)
        self.assertNotIn(tab_bar.C_OVERLAY0, fgs)

        # 2. Multi-pane pin_badge prefers '0m' over '5', and ignores destroyed pane bells
        w_p1 = _FakeWin(42, user_vars={'pin_icon': '\U000f00ed', 'pin_badge': '5'})
        w_p2 = _FakeWin(43, user_vars={'pin_icon': '\U000f00ed', 'pin_badge': '0m'})
        w_dead = _FakeWin(44, needs_attention=True, destroyed=True)
        tab_mp = _FakeTab(402, [w_p1, w_p2, w_dead], name='calendar')
        tbd_mp = types.SimpleNamespace(
            tab_id=402,
            title='calendar',
            layout_name='splits',
            num_windows=2,
            needs_attention=False,
            is_active=False,
            has_activity_since_last_focus=False,
        )
        with mock.patch.object(tab_bar, '_get_tab_obj', return_value=tab_mp), \
             mock.patch.object(telemetry, 'detect_remote_context', return_value={'host': None, 'session': None, 'cwd': '/tmp'}), \
             mock.patch.object(telemetry, 'effective_agent_status', return_value=''):
            info_mp = tab_bar._tab_summary(tbd_mp)
        self.assertEqual(info_mp['pin_badge'], '0m')
        self.assertTrue(info_mp['has_pin_alert'])
        self.assertFalse(info_mp['has_bell'])

    def test_left_workspace_chip_hidden_session_alert_indicator(self) -> None:
        tab_bar = self._import_tab_bar()
        shpool_state.register_os_window_workspace(
            1, host='devbox', ws_id='w1', ws_name='one', client_id='c1', owner_host='mac', session_name='devbox:w1'
        )
        shpool_state.register_os_window_workspace(
            1, host='devbox', ws_id='w2', ws_name='two', client_id='c1', owner_host='mac', session_name='devbox:w2'
        )
        shpool_state.register_os_window_workspace(
            1, host='devbox', ws_id='w3', ws_name='three', client_id='c1', owner_host='mac', session_name='devbox:w3'
        )
        w1 = _FakeWin(51, session_name='devbox:w1', is_focused=True)
        w2 = _FakeWin(52, session_name='devbox:w2', user_vars={'agent_status': 'done'})
        w3 = _FakeWin(53, session_name='devbox:w3', user_vars={'notify_suppress': '1', 'agent_status': 'done'})
        t1 = _FakeTab(501, [w1], session_name='devbox:w1')
        t2 = _FakeTab(502, [w2], session_name='devbox:w2')
        t3 = _FakeTab(503, [w3], session_name='devbox:w3')
        tm = _FakeTM(1, [t1, t2, t3], active_tab=t1)
        snap = {
            'tm': tm,
            'active_tab': t1,
            'agent_status_by_wid': {51: '', 52: 'done', 53: 'done'},
        }
        fake_chip = {
            'is_workspace': True,
            'host': 'devbox',
            'ws_id': 'w1',
            'ws_name': 'one',
            'session_name': 'devbox:w1',
            'session_index': 1,
            'session_count': 3,
            'detached': False,
            'taken_over_by': '',
            'label': 'devbox:one',
        }
        with mock.patch.object(tab_bar.ws_tab_helper, 'get_workspace_chip_info', return_value=fake_chip):
            segs1, _bg1 = tab_bar._build_left_workspace_pill(1, w1, {'host': 'devbox', 'session': 'p1', 'cwd': None})
        # Session pill stays clean (no notification bell icon — alerts live in the right-tray pill)
        self.assertNotIn(tab_bar.ICON_BELL, segs1[0][0])

    def test_overlay_in_pane_flag_uses_native_overlay_not_os_panel(self) -> None:
        # 1. CLI parses --in-pane and forwards in_pane=True in RPC payload
        sent_reqs: list[dict] = []
        with mock.patch.object(kmux_ctl, '_rpc_call', side_effect=lambda req, **_kw: (sent_reqs.append(req) or {'ok': True})):
            rc = kmux_ctl.main(['overlay', '--in-pane', '--wait', '--title', 'Links', '--', 'link_picker', '--popup', '/tmp/s'])
        self.assertEqual(rc, 0)
        self.assertEqual(len(sent_reqs), 1)
        self.assertTrue(sent_reqs[0].get('in_pane'))
        self.assertEqual(sent_reqs[0].get('op'), 'overlay')

        # 2. ctl_server._op_launch uses --type=overlay (not --type=os-panel) when in_pane=True even if os-panel is available
        registry.register_pane(10, host='devbox', session='kmux_w1_p1', ws_id='w1', ws_name='dev')
        w1 = _FakeWin(10, session_name='devbox:w1', is_focused=True)
        tab1 = _FakeTab(100, [w1], session_name='devbox:w1')
        w1.tabref = lambda: tab1
        tm = _FakeTM(1, [tab1], active_tab=tab1)
        boss = types.SimpleNamespace(
            all_tab_managers=[tm],
            os_window_map={1: tm},
            window_id_map={10: w1},
            active_window=w1,
            active_tab=tab1,
        )
        launched: list[list[str]] = []

        def _fake_launch(_boss, launch_args, **_kw):
            launched.append(list(launch_args))
            nw = _FakeWin(20, session_name='devbox:w1')
            nw.tabref = lambda: tab1
            return nw

        with mock.patch.object(ctl_server, '_can_use_os_panel', return_value=True), \
             mock.patch.object(ctl_server, '_invoke_kitty_launch', side_effect=_fake_launch), \
             mock.patch.object(ctl_server.shpool_state, 'sync_tab_bar_filter'):
            res_pane = ctl_server._op_launch(
                boss, 'devbox', 'overlay',
                {'caller_session': 'kmux_w1_p1', 'in_pane': True, 'cmd': ['link_picker', '--popup', '/tmp/s']},
            )
            res_modal = ctl_server._op_launch(
                boss, 'devbox', 'overlay',
                {'caller_session': 'kmux_w1_p1', 'in_pane': False, 'cmd': ['vcs_dash', '--popup', '/tmp/m']},
            )
        self.assertTrue(res_pane['ok'])
        self.assertTrue(res_modal['ok'])
        self.assertIn('--type=overlay', launched[0])
        self.assertIn('--var=kmux_aux_pane=1', launched[0])
        self.assertNotIn('--type=os-panel', launched[0])
        self.assertIn('--type=os-panel', launched[1])


class TestCtlSetVarWatcherAndReload(unittest.TestCase):
    def setUp(self) -> None:
        registry.reset_for_tests()
        with telemetry._LOCK:
            telemetry._NOTIFICATIONS.clear()
            telemetry._ATTACH_GRACE_TS.clear()
            telemetry._ACTIVE_GRACE_WIDS.clear()

    def test_ctl_set_var_rejects_removed_agent_and_notify_msg_and_dirties_all_os_windows(self) -> None:
        registry.register_pane(10, host='devbox', session='kmux_w1_p1', ws_id='w1', ws_name='one', ctl_host='devbox')
        registry.register_pane(11, host='devbox', session='kmux_w1_p2', ws_id='w1', ws_name='one', ctl_host='devbox')
        w_unfoc = _FakeWin(10, is_focused=False, os_window_id=1)
        w_foc = _FakeWin(11, is_focused=True, os_window_id=2)
        tm1 = _FakeTM(1, [_FakeTab(1, [w_unfoc])])
        tm2 = _FakeTM(2, [_FakeTab(2, [w_foc])])
        boss = _FakeBoss([tm1, tm2])

        # Removed legacy vars are rejected via set-var (agent status uses native OSC 7501)
        res_ag = ctl_server._op_set_var(boss, 'devbox', {'key': 'agent_status', 'value': 'done', 'target': 'kmux_w1_p1'})
        self.assertFalse(res_ag['ok'])
        res_nm = ctl_server._op_set_var(boss, 'devbox', {'key': 'notify_msg', 'value': 'Build failed', 'target': 'kmux_w1_p1'})
        self.assertFalse(res_nm['ok'])

        # Valid pane var (tab_badge) succeeds and dirties BOTH OS windows
        res_tb = ctl_server._op_set_var(boss, 'devbox', {'key': 'tab_badge', 'value': '3', 'target': 'kmux_w1_p1'})
        self.assertTrue(res_tb['ok'])
        self.assertEqual(w_unfoc.user_vars.get('tab_badge'), '3')
        self.assertGreater(tm1.dirty_count, 0)
        self.assertGreater(tm2.dirty_count, 0)

    def test_osc7501_program_status_notifications_cwd_change_and_plugin_hook(self) -> None:
        try:
            from kitty.notifications import OnlyWhen
            from kitty_mux import watcher
        except ImportError:
            self.skipTest('requires Kitty runtime')

        watcher._LAST_PROGRAM_STATUS.clear()
        nm = _FakeNotifMgr()
        registry.register_pane(10, host='devbox', session='kmux_w1_p1', ws_id='w1', ws_name='one', ctl_host='devbox')
        registry.register_pane(11, host='devbox', session='kmux_w1_p2', ws_id='w1', ws_name='one', ctl_host='devbox')
        w_unfoc = _FakeWin(10, is_focused=False, os_window_id=1, user_vars={'remote_cwd': '/home/alice/repo-a'})
        w_foc = _FakeWin(11, is_focused=True, os_window_id=2, user_vars={'remote_cwd': '/home/alice/repo-b'})
        tm1 = _FakeTM(1, [_FakeTab(1, [w_unfoc])])
        tm2 = _FakeTM(2, [_FakeTab(2, [w_foc])])
        boss = _FakeBoss([tm1, tm2], nm=nm)
        watcher._hook_notification_manager(boss, force=True)

        plugin_events: list[dict[str, Any]] = []
        with mock.patch.object(
            watcher.mux_plugins,
            'dispatch_lifecycle',
            side_effect=lambda hook, _b, _w, data: plugin_events.append({'hook': hook, **data}) or False,
        ):
            # 1. working -> done on unfocused pane records alert, pops unfocused OS notification, & notifies plugins
            w_unfoc.program_status = [{'state': 'working', 'app': 'agent', 'msg': 'Fix build'}]
            watcher.on_program_status_change(boss, w_unfoc, {'program_status': list(w_unfoc.program_status)})
            self.assertEqual(len(nm.sent), 0)

            w_unfoc.program_status = [{'state': 'done', 'app': 'agent', 'msg': 'Fix build'}]
            watcher.on_program_status_change(boss, w_unfoc, {'program_status': list(w_unfoc.program_status)})
            notif = telemetry.get_notification(10)
            self.assertIsNotNone(notif)
            self.assertEqual(notif['kind'], 'done')
            self.assertEqual(notif['body'], 'Fix build')
            self.assertEqual(len(nm.sent), 1)
            sent_cmd, sent_wid = nm.sent[0]
            self.assertEqual(sent_wid, 10)
            self.assertEqual(sent_cmd.only_when, OnlyWhen.unfocused)
            self.assertEqual(sent_cmd.identifier, 'kmux-prog-10')
            self.assertEqual(sent_cmd.body, 'Fix build')
            self.assertGreater(tm1.dirty_count, 0)
            self.assertGreater(tm2.dirty_count, 0)
            self.assertEqual(plugin_events[-1]['hook'], 'on_program_status_change')
            self.assertEqual(plugin_events[-1]['prev_status'], 'running')
            self.assertEqual(plugin_events[-1]['status'], 'done')

            # 2. Duplicate identical done report does NOT spam a second OS notification
            watcher.on_program_status_change(boss, w_unfoc, {'program_status': list(w_unfoc.program_status)})
            self.assertEqual(len(nm.sent), 1)

            # 3. blocked with kind=permission emits Permission needed desktop notification
            w_unfoc.program_status = [{'state': 'blocked', 'kind': 'permission', 'app': 'agent', 'msg': 'Run tests?'}]
            watcher.on_program_status_change(boss, w_unfoc, {'program_status': list(w_unfoc.program_status)})
            self.assertEqual(len(nm.sent), 2)
            self.assertIn('Permission needed', nm.sent[1][0].title)
            self.assertEqual(telemetry.get_notification(10)['kind'], 'needs_input')

            # 4. working clears stale notification, bell, and closes in-progress desktop notification
            w_unfoc.needs_attention = True
            w_unfoc.program_status = [{'state': 'working', 'app': 'agent', 'msg': 'Running tests'}]
            watcher.on_program_status_change(boss, w_unfoc, {'program_status': list(w_unfoc.program_status)})
            self.assertIsNone(telemetry.get_notification(10))
            self.assertFalse(w_unfoc.needs_attention)
            self.assertTrue(len(nm.closed) >= 1)

            # 5. Focused error clears unseen program_status immediately and emits NO desktop notification
            prev_sent = len(nm.sent)
            w_foc.program_status = [{'state': 'error', 'app': 'agent', 'msg': 'Oops'}]
            watcher.on_program_status_change(boss, w_foc, {'program_status': list(w_foc.program_status)})
            self.assertEqual(w_foc.program_status, [])
            self.assertIsNone(telemetry.get_notification(11))
            self.assertEqual(len(nm.sent), prev_sent)

            # 6. Attach-grace suppresses done alert and clears unseen program_status
            telemetry.record_window_attach(10)
            w_unfoc.program_status = [{'state': 'done', 'app': 'agent', 'msg': 'Replayed'}]
            watcher.on_program_status_change(boss, w_unfoc, {'program_status': list(w_unfoc.program_status)})
            self.assertEqual(w_unfoc.program_status, [])
            self.assertIsNone(telemetry.get_notification(10))
            self.assertEqual(len(nm.sent), prev_sent)

            # 7. Native OSC 7 on_cwd_change updates remote_cwd mirror, telemetry CWD, and tab bars
            tm1.dirty_count = 0
            watcher._LAST_REPORTED_CWD.clear()
            with mock.patch.object(watcher, 'schedule_workspace_save') as m_save:
                watcher.on_cwd_change(boss, w_unfoc, {'cwd': '/home/alice/repo-c', 'host': 'devbox'})
                self.assertEqual(w_unfoc.user_vars.get('remote_cwd'), '/home/alice/repo-c')
                self.assertEqual(telemetry.get_cached_session_cwd('devbox', 'kmux_w1_p1'), '/home/alice/repo-c')
                self.assertEqual(tm1.dirty_count, 1)
                self.assertEqual(m_save.call_count, 1)

                # 8. Repeated identical OSC 7 (every shell prompt) does NOT spam workspace save or redraws
                watcher.on_cwd_change(boss, w_unfoc, {'cwd': '/home/alice/repo-c', 'host': 'devbox'})
                self.assertEqual(tm1.dirty_count, 1)
                self.assertEqual(m_save.call_count, 1)

                # Changing to a different CWD DOES save and dirty tab bars
                watcher.on_cwd_change(boss, w_unfoc, {'cwd': '/home/alice/repo-d', 'host': 'devbox'})
                self.assertEqual(w_unfoc.user_vars.get('remote_cwd'), '/home/alice/repo-d')
                self.assertEqual(tm1.dirty_count, 2)
                self.assertEqual(m_save.call_count, 2)

            # 9. Multi-record OSC 7501: focused sub-task 'done' clears only 'done' & preserves root 'running'
            w_foc.program_status = [
                {'id': 'root', 'state': 'working', 'app': 'agent', 'msg': 'Main task'},
                {'id': 'root/sub', 'state': 'done', 'app': 'agent', 'msg': 'Sub-task'},
            ]
            watcher.on_program_status_change(boss, w_foc, {'program_status': list(w_foc.program_status)})
            self.assertEqual(len(w_foc.program_status), 1)
            self.assertEqual(w_foc.program_status[0]['state'], 'working')
            self.assertEqual(watcher._LAST_PROGRAM_STATUS.get(11), ('running', '', 'Main task'))

            # Subsequent root completion sees prev_status == 'running'
            w_foc.program_status = [{'id': 'root', 'state': 'done', 'app': 'agent', 'msg': 'Main task'}]
            watcher.on_program_status_change(boss, w_foc, {'program_status': list(w_foc.program_status)})
            self.assertEqual(plugin_events[-1]['prev_status'], 'running')
            self.assertEqual(plugin_events[-1]['status'], 'done')
            self.assertNotIn(11, watcher._LAST_PROGRAM_STATUS)

            # 10. _seed_program_status_cache restores running/blocked state after reload_config
            watcher._LAST_PROGRAM_STATUS.clear()
            w_unfoc.program_status = [{'state': 'working', 'app': 'agent', 'msg': 'Active run'}]
            watcher._seed_program_status_cache(boss)
            self.assertEqual(watcher._LAST_PROGRAM_STATUS.get(10), ('running', '', 'Active run'))

            # on_focus_change syncs _LAST_PROGRAM_STATUS when clearing unfocused done alert
            telemetry.clear_window_attach(10)
            w_unfoc.program_status = [{'state': 'done', 'app': 'agent', 'msg': 'Finished'}]
            watcher.on_program_status_change(boss, w_unfoc, {'program_status': list(w_unfoc.program_status)})
            self.assertEqual(watcher._LAST_PROGRAM_STATUS.get(10), ('done', '', 'Finished'))
            watcher.on_focus_change(boss, w_unfoc, {'focused': True})
            self.assertEqual(w_unfoc.program_status, [])
            self.assertNotIn(10, watcher._LAST_PROGRAM_STATUS)

    def test_watcher_none_deletion_workspaces_gate_sync_and_internal_toast_isolation(self) -> None:
        try:
            from kitty.notifications import OnlyWhen
            from kitty_mux import watcher
        except ImportError:
            self.skipTest('requires Kitty runtime')

        nm = _FakeNotifMgr()
        w_unfoc = _FakeWin(20, is_focused=False, program_status=[{'state': 'done', 'app': 'agent'}])
        w_muted = _FakeWin(21, is_focused=True, user_vars={'notify_suppress': '1'})
        tm = _FakeTM(1, [_FakeTab(1, [w_unfoc]), _FakeTab(2, [w_muted])])
        boss = _FakeBoss([tm], nm=nm)

        # 1. pin_badge with val=None and non-empty val dirties tab bars even when workspaces disabled
        tm.dirty_count = 0
        with mock.patch.object(watcher.mux_config, 'feature_enabled', return_value=False):
            watcher.on_set_user_var(boss, w_unfoc, {'key': 'pin_badge', 'value': '3'})
            watcher.on_set_user_var(boss, w_unfoc, {'key': 'pin_badge', 'value': None})
        self.assertGreater(tm.dirty_count, 0)

        # 2. _sync_local_agent_states clears dead done/needs_input AND focused error program_status
        w_dead_done = _FakeWin(22, program_status=[{'state': 'done', 'app': 'agent'}], is_focused=False)
        w_dead_ni = _FakeWin(23, program_status=[{'state': 'blocked', 'app': 'agent'}], is_focused=False)
        w_foc_err = _FakeWin(24, program_status=[{'state': 'error', 'app': 'agent'}], is_focused=True)
        telemetry.record_notification(22, 'Done', '', kind='done')
        boss2 = _FakeBoss([_FakeTM(1, [_FakeTab(3, [w_dead_done, w_dead_ni, w_foc_err])])])
        with mock.patch.object(
            telemetry,
            'effective_agent_status',
            side_effect=lambda w: '' if w.id in (22, 23) else 'error',
        ):
            changed = watcher._sync_local_agent_states(boss2)
        self.assertTrue(changed)
        self.assertEqual(w_dead_done.program_status, [])
        self.assertEqual(w_dead_ni.program_status, [])
        self.assertIsNone(telemetry.get_notification(22))
        self.assertEqual(w_foc_err.program_status, [])

        # 3. _hook_notification_manager: internal toasts NEVER leak into _NOTIFICATIONS
        watcher._hook_notification_manager(boss, force=True)
        boss.active_window = w_unfoc
        mux_plugins.notify(boss, 'Tunnel Dropped', 'Reconnecting', window_id=20)
        actions_common.notify(boss, 20, 'Tab Notifications', 'Muted')
        self.assertEqual(len(nm.sent), 2)
        self.assertTrue(all(cmd.identifier.startswith('kmux-internal:') for cmd, _ in nm.sent))
        self.assertIsNone(telemetry.get_notification(20))

        # 4. Non-internal OSC 99 on focused muted pane (only_when != always) is suppressed!
        cmd_muted = types.SimpleNamespace(title='Ping', body='', only_when=OnlyWhen.unset, identifier='ext-1')
        res_m = nm.notify_with_command(cmd_muted, 21)
        self.assertIsNone(res_m)
        self.assertIsNone(telemetry.get_notification(21))

        # 5. Non-internal OSC 99 with OnlyWhen.always on muted unfocused pane passes orig but skips _NOTIFICATIONS
        w_muted.is_focused = False
        cmd_always = types.SimpleNamespace(title='Force', body='', only_when=OnlyWhen.always, identifier='ext-2')
        res_a = nm.notify_with_command(cmd_always, 21)
        self.assertIsNotNone(res_a)
        self.assertIsNone(telemetry.get_notification(21))

        # 6. Normal OSC 99 on unfocused unmuted pane records in _NOTIFICATIONS
        cmd_ok = types.SimpleNamespace(title='Build OK', body='All green', only_when=OnlyWhen.unfocused, identifier='ext-3')
        with mock.patch.object(telemetry, 'effective_agent_status', return_value=''):
            res_ok = nm.notify_with_command(cmd_ok, 20)
        self.assertIsNotNone(res_ok)
        self.assertEqual(telemetry.get_notification(20)['title'], 'Build OK')

    def test_reload_watcher_preserves_timer_and_rehooks_notifications(self) -> None:
        try:
            from kitty_mux import actions_admin
            from kitty_mux import watcher
        except ImportError:
            self.skipTest('requires Kitty runtime')
        self.assertIn('kitty_mux.watcher', actions_admin.RELOAD_MODULES)

        nm = _FakeNotifMgr()
        w = _FakeWin(30)
        old_watchers = object()
        new_watchers = object()
        w.watchers = old_watchers
        boss = _FakeBoss([_FakeTM(1, [_FakeTab(1, [w])])], nm=nm)
        boss._kitty_mux_watcher_timer_started = True

        # Calling on_load when already loaded does NOT call add_timer again and re-hooks nm cleanly
        with mock.patch.object(watcher, 'add_timer') as m_timer:
            watcher.on_load(boss, {})
        m_timer.assert_not_called()
        self.assertEqual(getattr(nm, '_kitty_mux_notify_hook_rev', 0), 6)

        # Re-hooking preserves original unwrapped function (no double wrapping)
        orig_fn = nm._kitty_mux_orig_notify_with_command
        watcher._hook_notification_manager(boss, force=True)
        self.assertIs(nm._kitty_mux_orig_notify_with_command, orig_fn)

        # _reload_watcher_module updates existing windows whose watchers pointed to old_ans
        import kitty.launch as _kl
        import kitty.window as _kw
        fake_gw = mock.Mock(return_value=new_watchers)
        fake_gw.ans = old_watchers
        fake_gw.options_spec = {'kitty_mux/watcher.py': None}
        fake_wm = {os.path.realpath(watcher.__file__): {'on_load': lambda *a: None}}
        with mock.patch.object(_kl, 'watcher_modules', fake_wm), \
             mock.patch.object(_kw, 'global_watchers', fake_gw), \
             mock.patch.object(actions_admin.importlib, 'reload', return_value=watcher):
            actions_admin._reload_watcher_module(boss)
        self.assertEqual(fake_wm, {})
        self.assertIsNone(fake_gw.options_spec)
        self.assertIs(w.watchers, new_watchers)


class TestTelemetryZoomGraceAndAgents(unittest.TestCase):
    def setUp(self) -> None:
        registry.reset_for_tests()
        with telemetry._LOCK:
            telemetry._NOTIFICATIONS.clear()
            telemetry._ATTACH_GRACE_TS.clear()
            telemetry._ACTIVE_GRACE_WIDS.clear()

    def test_clear_tab_alerts_zoomed_stack_preserves_hidden_pane_and_internal_toasts(self) -> None:
        nm = _FakeNotifMgr()
        w_vis = _FakeWin(61, program_status=[{'state': 'done', 'app': 'agent'}], needs_attention=True)
        w_hid = _FakeWin(62, program_status=[{'state': 'error', 'app': 'agent'}], needs_attention=True)
        telemetry.record_notification(61, 'Vis', '')
        telemetry.record_notification(62, 'Hid', '')
        cmd_vis = types.SimpleNamespace(channel_id=61, identifier='ext-vis')
        cmd_int = types.SimpleNamespace(channel_id=61, identifier='kmux-internal:1234')
        cmd_hid = types.SimpleNamespace(channel_id=62, identifier='ext-hid')
        nm.in_progress_notification_commands = {1: cmd_vis, 2: cmd_int, 3: cmd_hid}

        tab_stack = _FakeTab(601, [w_vis, w_hid], layout_name='stack', active_window=w_vis)
        boss = _FakeBoss([_FakeTM(1, [tab_stack])], nm=nm)

        # Default (all_panes=False): zoomed stack tab clears ONLY w_vis; w_hid keeps all alerts!
        dirty = telemetry.clear_tab_alerts(boss, tab_stack, fallback_window=w_vis)
        self.assertTrue(dirty)
        self.assertFalse(w_vis.needs_attention)
        self.assertIsNone(telemetry.get_notification(61))
        self.assertEqual(w_vis.program_status, [])
        self.assertIn(1, nm.closed)
        self.assertNotIn(2, nm.closed)  # internal toast untouched
        self.assertNotIn(3, nm.closed)  # hidden stacked pane toast untouched
        # Hidden pane alerts preserved!
        self.assertTrue(w_hid.needs_attention)
        self.assertIsNotNone(telemetry.get_notification(62))
        self.assertEqual(w_hid.program_status[0]['state'], 'error')

        # all_panes=True (e.g. mute tab) clears hidden stacked pane too
        dirty2 = telemetry.clear_tab_alerts(boss, tab_stack, all_panes=True)
        self.assertTrue(dirty2)
        self.assertFalse(w_hid.needs_attention)
        self.assertIsNone(telemetry.get_notification(62))
        self.assertEqual(w_hid.program_status, [])
        self.assertIn(3, nm.closed)

    def test_attach_grace_tracks_reconnect_signal_and_expiry_redraw(self) -> None:
        # Registered via registry (no shpool_* user_vars needed!), created long ago
        registry.register_pane(71, host='devbox', session='kmux_w1_p1', ws_id='w1', ws_name='one')
        old_ns = time.time_ns() - int(3600 * 1e9)
        w = _FakeWin(71, created_at=old_ns)
        boss = _FakeBoss([_FakeTM(1, [_FakeTab(701, [w])])])

        self.assertFalse(telemetry.is_window_in_shpool_attach_grace(w))

        # Reconnect signal via local ctl socket updates last_attach_ts
        res = ctl_server._op_signal(boss, 'local', {'op': 'signal', 'window_id': 71, 'kind': 'pane_attach', 'payload': ''})
        self.assertTrue(res['ok'])
        self.assertTrue(telemetry.is_window_in_shpool_attach_grace(w))
        self.assertFalse(telemetry.consume_expired_attach_grace([w]))

        # Simulate grace expiry -> consume_expired_attach_grace returns True ONCE to trigger tab bar dirty
        with telemetry._LOCK:
            telemetry._ATTACH_GRACE_TS[71] = time.monotonic() - (telemetry.SHPOOL_ATTACH_ALERT_GRACE_SECONDS + 1.0)
        self.assertFalse(telemetry.is_window_in_shpool_attach_grace(w))
        self.assertTrue(telemetry.consume_expired_attach_grace([w]))
        self.assertFalse(telemetry.consume_expired_attach_grace([w]))

    def test_agent_cmd_matching_restricts_to_executable_and_interpreter_script(self) -> None:
        cmds = {'claude', 'myagent', 'aider'}
        # Non-matches: arbitrary file arguments and unrelated binaries/scripts under an agent data dir must NEVER false-positive
        self.assertFalse(telemetry._is_remote_agent_cmd('nvim', 'nvim /Users/alice/.config/myagent/cli/statusline.py', cmds))
        self.assertFalse(telemetry._is_remote_agent_cmd('less', 'less /tmp/claude/out.log', cmds))
        self.assertFalse(telemetry._is_remote_agent_cmd('python3', 'python3 /home/alice/report.py /tmp/claude/data.txt', cmds))
        self.assertFalse(telemetry._is_remote_agent_cmd('git', 'git --work-tree=/tmp/claude status', cmds))
        self.assertFalse(telemetry._is_remote_agent_cmd(
            'verify_tool',
            '/home/alice/.config/myagent/work/11111111-2222-3333-4444-555555555555/scratch/verify_tool --poll-interval 0',
            cmds,
        ))
        self.assertFalse(telemetry._is_remote_agent_cmd(
            'env',
            'env USER=verify /home/alice/.config/myagent/work/11111111-2222-3333-4444-555555555555/scratch/verify_tool',
            cmds,
        ))
        self.assertFalse(telemetry._is_remote_agent_cmd(
            'helper_bin',
            '/home/alice/.config/myagent/helper_bin --serve',
            cmds,
        ))
        self.assertFalse(telemetry._is_remote_agent_cmd(
            'python3',
            'python3 /home/alice/.config/myagent/work/11111111-2222-3333-4444-555555555555/scratch/verify.py',
            cmds,
        ))
        self.assertFalse(telemetry._is_remote_agent_cmd(
            'python3',
            'python3 /Users/alice/.config/myagent/cli/statusline.py',
            cmds,
        ))

        # True matches: direct exec, interpreter script (parent or bin/dist grandparent), -m module, env wrapper, --app_data_dir
        self.assertTrue(telemetry._is_remote_agent_cmd('claude', 'claude --resume', cmds))
        self.assertTrue(telemetry._is_remote_agent_cmd('node', 'node --max-old-space-size=4096 /opt/lib/claude/cli.js --help', cmds))
        self.assertTrue(telemetry._is_remote_agent_cmd('node', 'node /opt/lib/claude/bin/cli.js --resume', cmds))
        self.assertTrue(telemetry._is_remote_agent_cmd('node', 'node /opt/lib/claude/dist/cli.js', cmds))
        self.assertTrue(telemetry._is_remote_agent_cmd('python3', 'python3 -m aider --dark', cmds))
        self.assertTrue(telemetry._is_remote_agent_cmd('env', 'env FOO=1 node /opt/claude/cli.js', cmds))
        self.assertTrue(telemetry._is_remote_agent_cmd('cli_bin', '/opt/bin/cli_bin --app_data_dir=myagent', cmds))

        # Enriched local non-zmx detection
        w_node = _FakeWin(81, fg_procs=[{'cmdline': ['node', '/opt/claude/cli.js']}])
        w_nvim = _FakeWin(82, fg_procs=[{'cmdline': ['nvim', '/Users/alice/.config/myagent/cli/statusline.py']}])
        w_scratch = _FakeWin(84, fg_procs=[{'cmdline': ['/home/alice/.config/myagent/work/abc/scratch/verify_tool']}])
        w_statusline = _FakeWin(85, fg_procs=[{'cmdline': ['python3', '/Users/alice/.config/myagent/cli/statusline.py']}])
        self.assertTrue(telemetry._is_local_agent_running(w_node, cmds))
        self.assertFalse(telemetry._is_local_agent_running(w_nvim, cmds))
        self.assertFalse(telemetry._is_local_agent_running(w_scratch, cmds))
        self.assertFalse(telemetry._is_local_agent_running(w_statusline, cmds))

    def test_local_zmx_cold_start_preserves_running_status(self) -> None:
        w_zmx = _FakeWin(
            83,
            program_status=[{'state': 'working', 'app': 'claude'}],
            cmdline=['/usr/bin/python3', '/opt/kitty_mux/ssh.py', '--session=kmux_lw1_p1', '--', 'local'],
        )
        ctx = {'host': 'local', 'session': 'kmux_lw1_p1', 'cwd': '/tmp'}
        cfg = {'statusbar': {'agent_commands': ['claude']}}
        # Cold start (metrics=None or empty session_cmds) preserves running instead of wiping
        with mock.patch.object(telemetry, 'detect_remote_context', return_value=ctx), \
             mock.patch.object(telemetry.mux_config, 'load_config', return_value=cfg), \
             mock.patch.object(telemetry, 'get_host_telemetry', return_value=None):
            self.assertEqual(telemetry.effective_agent_status(w_zmx), 'running')
        with mock.patch.object(telemetry, 'detect_remote_context', return_value=ctx), \
             mock.patch.object(telemetry.mux_config, 'load_config', return_value=cfg), \
             mock.patch.object(telemetry, 'get_host_telemetry', return_value={'session_cmds': {}}):
            self.assertEqual(telemetry.effective_agent_status(w_zmx), 'running')
        # Once telemetry populates SESS_IDLE, clears to ''
        with mock.patch.object(telemetry, 'detect_remote_context', return_value=ctx), \
             mock.patch.object(telemetry.mux_config, 'load_config', return_value=cfg), \
             mock.patch.object(telemetry, 'get_host_telemetry', return_value={'session_cmds': {'kmux_lw1_p1': ('', '')}}):
            self.assertEqual(telemetry.effective_agent_status(w_zmx), '')

    def test_persist_pane_vars_local_and_remote_mux_only(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.dict(os.environ, {'KITTY_MUX_PANE_VARS_DIR': td}):
                ok = telemetry.persist_pane_vars('local', 'kmux_a1_p1', {'notify_suppress': '1', 'notify_priority': ''})
                self.assertTrue(ok)
                with open(os.path.join(td, 'kmux_a1_p1.json'), encoding='utf-8') as f:
                    self.assertEqual(json.load(f), {'notify_suppress': '1'})

        captured: list[list[str]] = []

        def _fake_run(argv: list[str], **_kw: Any) -> Any:
            captured.append(argv)
            return types.SimpleNamespace(returncode=0)

        with mock.patch.object(telemetry.subprocess, 'run', side_effect=_fake_run):
            ok_rem = telemetry.persist_pane_vars('devbox', 'kmux_a1_p2', {'notify_priority': 'low'}, background=False)
        self.assertTrue(ok_rem)
        self.assertEqual(len(captured), 1)
        joined = ' '.join(captured[0])
        self.assertIn('ControlMaster=no', joined)
        self.assertIn('ProxyCommand=/usr/bin/false', joined)
        self.assertIn('BatchMode=yes', joined)


class TestSshReplayKmuxCtlAndMux(unittest.TestCase):
    def test_emit_kitty_user_var_uses_st_terminator(self) -> None:
        buf = io.StringIO()
        buf.isatty = lambda: True  # type: ignore[method-assign]
        with mock.patch.object(mux_ssh, 'sys', types.SimpleNamespace(stdout=buf)), \
             mock.patch.dict(os.environ, {'KITTY_WINDOW_ID': '42'}):
            mux_ssh._emit_kitty_user_var('pin_badge', '3')
        out = buf.getvalue()
        self.assertEqual(out, '\x1b]1337;SetUserVar=pin_badge=Mw==\x1b\\')
        self.assertNotIn('\x07', out)

    def test_local_pane_vars_replay_fail_closed_and_clear_missing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.dict(os.environ, {'KITTY_MUX_PANE_VARS_DIR': td}):
                kmux_ctl.persist_pane_vars('kmux_r1_p1', {'pin_badge': '3', 'notify_suppress': '1'})
                pv_file = os.path.join(td, 'kmux_r1_p1.json')

                # already_live=None (zmx list failure) -> FAIL CLOSED: file preserved, nothing emitted
                emitted: list[tuple[str, str]] = []
                with mock.patch.object(mux_ssh, '_emit_kitty_user_var', side_effect=lambda k, v: emitted.append((k, v))):
                    mux_ssh._replay_local_pane_vars('kmux_r1_p1', already_live=None, clear_missing=True)
                self.assertEqual(emitted, [])
                self.assertTrue(os.path.isfile(pv_file))

                # already_live=True, clear_missing=True -> emits present keys AND empty clears for absent keys
                with mock.patch.object(mux_ssh, '_emit_kitty_user_var', side_effect=lambda k, v: emitted.append((k, v))):
                    mux_ssh._replay_local_pane_vars('kmux_r1_p1', already_live=True, clear_missing=True)
                emap = dict(emitted)
                self.assertEqual(emap['pin_badge'], '3')
                self.assertEqual(emap['notify_suppress'], '1')
                self.assertEqual(emap['tab_badge'], '')
                self.assertEqual(emap['notify_priority'], '')
                self.assertEqual(emap['tab_name'], '')
                self.assertEqual(emap['pin_icon'], '')

                # When file is absent (all vars cleared while detached), clear_missing still clears all keys
                os.unlink(pv_file)
                emitted.clear()
                with mock.patch.object(mux_ssh, '_emit_kitty_user_var', side_effect=lambda k, v: emitted.append((k, v))):
                    mux_ssh._replay_local_pane_vars('kmux_r1_p1', already_live=True, clear_missing=True)
                self.assertEqual(set(dict(emitted).keys()), set(kmux_ctl.PERSISTED_PANE_VARS))
                self.assertTrue(all(v == '' for _, v in emitted))

    def test_remote_pane_vars_replay_shell_snippet_fail_closed_st_and_clears(self) -> None:
        cmd = mux_ssh._build_ssh_cmd('/usr/bin/ssh', 'devbox', 'kmux_r2_p1', False, None, 5, is_reconnect=True)
        remote_cmdline = cmd[-1]
        self.assertIn('KMUX_IS_RECONNECT=1', remote_cmdline)
        self.assertNotIn('chr(7)', remote_cmdline)

        # Extract the sh -c payload and run it against a stub zmx binary in a temp HOME
        marker = " sh -c '"
        idx = remote_cmdline.index(marker)
        import shlex as _shlex
        parts = _shlex.split(remote_cmdline)
        sh_script = parts[-1]
        # Replace zmx attach at the end with exit 0 so we execute the exact pane_vars_replay_snip!
        test_script = sh_script.replace('"$b" attach', 'true')

        with tempfile.TemporaryDirectory() as td:
            pv_dir = os.path.join(td, '.local', 'state', 'kitty-mux', 'pane-vars')
            os.makedirs(pv_dir, exist_ok=True)
            pv_file = os.path.join(pv_dir, 'kmux_r2_p1.json')
            with open(pv_file, 'w', encoding='utf-8') as f:
                json.dump({'pin_badge': '7'}, f)

            fake_bin = os.path.join(td, 'bin')
            os.makedirs(fake_bin, exist_ok=True)
            fake_zmx = os.path.join(fake_bin, 'zmx')

            def _write_fake_zmx(body: str) -> None:
                with open(fake_zmx, 'w', encoding='utf-8') as zf:
                    zf.write('#!/bin/sh\n' + body + '\n')
                os.chmod(fake_zmx, stat.S_IRWXU)

            base_env = {
                'HOME': td,
                'PATH': f"{fake_bin}:/usr/bin:/bin:/opt/homebrew/bin:/usr/local/bin",
                'KMUX_SESSION': 'kmux_r2_p1',
                'KMUX_LABELS': 'managed_by=kmux',
                'KMUX_IS_RECONNECT': '1',
            }

            # Case 1: zmx list fails (exit 1) -> FAIL CLOSED (file MUST survive!)
            _write_fake_zmx('if [ "$1" = "list" ]; then exit 1; fi; exit 0')
            r1 = subprocess.run(['/bin/sh', '-c', test_script], env=base_env, capture_output=True, text=True, check=False)
            self.assertEqual(r1.returncode, 0)
            self.assertTrue(os.path.isfile(pv_file))
            self.assertEqual(r1.stdout, '')

            # Case 2: zmx list exits 0 with session present -> ST terminator, saved key + empty clears
            # for dynamic alert/badge vars while preserving pin_icon & tab_name across SSH reconnect!
            _write_fake_zmx('if [ "$1" = "list" ]; then echo "kmux_r2_p1"; exit 0; fi; exit 0')
            r2 = subprocess.run(['/bin/sh', '-c', test_script], env=base_env, capture_output=True, text=True, check=False)
            self.assertEqual(r2.returncode, 0)
            self.assertNotIn('\x07', r2.stdout)
            b64_7 = base64.b64encode(b'7').decode('ascii')
            self.assertIn(f'\x1b]1337;SetUserVar=pin_badge={b64_7}\x1b\\', r2.stdout)
            self.assertIn('\x1b]1337;SetUserVar=tab_badge=\x1b\\', r2.stdout)
            self.assertIn('\x1b]1337;SetUserVar=notify_suppress=\x1b\\', r2.stdout)
            self.assertIn('\x1b]1337;SetUserVar=notify_priority=\x1b\\', r2.stdout)
            self.assertNotIn('\x1b]1337;SetUserVar=pin_icon=\x1b\\', r2.stdout)
            self.assertNotIn('\x1b]1337;SetUserVar=tab_name=\x1b\\', r2.stdout)

            # Case 2b: when pin_icon & tab_name ARE present in pane-vars, reconnect still replays them
            with open(pv_file, 'w', encoding='utf-8') as f:
                json.dump({'pin_icon': '\U000f01ee', 'tab_name': 'mail', 'pin_badge': '7'}, f)
            r2b = subprocess.run(['/bin/sh', '-c', test_script], env=base_env, capture_output=True, text=True, check=False)
            self.assertEqual(r2b.returncode, 0)
            b64_pin = base64.b64encode('\U000f01ee'.encode('utf-8')).decode('ascii')
            b64_name = base64.b64encode(b'mail').decode('ascii')
            self.assertIn(f'\x1b]1337;SetUserVar=pin_icon={b64_pin}\x1b\\', r2b.stdout)
            self.assertIn(f'\x1b]1337;SetUserVar=tab_name={b64_name}\x1b\\', r2b.stdout)
            self.assertIn(f'\x1b]1337;SetUserVar=pin_badge={b64_7}\x1b\\', r2b.stdout)

            # Case 3: zmx list exits 0 WITHOUT session -> prunes stale file!
            _write_fake_zmx('if [ "$1" = "list" ]; then echo "other_sess"; exit 0; fi; exit 0')
            r3 = subprocess.run(['/bin/sh', '-c', test_script], env=base_env, capture_output=True, text=True, check=False)
            self.assertEqual(r3.returncode, 0)
            self.assertFalse(os.path.isfile(pv_file))

    def test_resolve_window_cwd_and_watcher_sync_eliminate_stale_remote_cwd(self) -> None:
        w = _FakeWin(
            73,
            user_vars={'remote_cwd': '/srv/src/dev1/repo', 'shpool_session': 'kmux_ws1_p24'},
        )
        fake_ctx = {'host': 'devbox', 'session': 'kmux_ws1_p24', 'cwd': '/srv/src/dev1/repo'}
        fake_metrics = {'ok': True, 'session_cwds': {'kmux_ws1_p24': '/srv/src/grad/repo'}}

        with (
            mock.patch.object(telemetry, 'detect_remote_context', return_value=fake_ctx),
            mock.patch.object(telemetry, 'get_host_telemetry', return_value=fake_metrics),
        ):
            # Single canonical resolver prefers live /proc session_cwds over stale remote_cwd
            self.assertEqual(telemetry.resolve_window_cwd(w), '/srv/src/grad/repo')

            try:
                from kitty_mux import watcher as mux_watcher
            except ImportError:
                mux_watcher = None
            if mux_watcher is not None:
                # Watcher syncs live session_cwds back into window.user_vars['remote_cwd']
                boss = types.SimpleNamespace(all_windows=[w])
                self.assertTrue(mux_watcher._sync_live_cwds_to_user_vars(boss))
                self.assertEqual(w.user_vars['remote_cwd'], '/srv/src/grad/repo')
                # Second tick with same CWD is a no-op (no unnecessary redraws)
                self.assertFalse(mux_watcher._sync_live_cwds_to_user_vars(boss))
            else:
                w.user_vars['remote_cwd'] = '/srv/src/grad/repo'

        # When telemetry later expires (e.g. SSH disconnect >45s), fallback reads synced grad CWD
        synced_ctx = {'host': 'devbox', 'session': 'kmux_ws1_p24', 'cwd': w.user_vars['remote_cwd']}
        with (
            mock.patch.object(telemetry, 'detect_remote_context', return_value=synced_ctx),
            mock.patch.object(telemetry, 'get_host_telemetry', return_value=None),
        ):
            self.assertEqual(telemetry.resolve_window_cwd(w), '/srv/src/grad/repo')

    def test_kmux_ctl_set_var_validation_and_shpool_session_fallback(self) -> None:
        # 1. _rpc_call forwards SHPOOL_SESSION as caller_session when ZMX_SESSION/KMUX_SESSION unset
        sent_reqs: list[dict[str, Any]] = []

        class _FakeSock:
            def __init__(self, *_a: Any) -> None:
                pass
            def settimeout(self, _t: float) -> None:
                pass
            def connect(self, _p: str) -> None:
                pass
            def sendall(self, data: bytes) -> None:
                sent_reqs.append(json.loads(data.decode('utf-8')))
            def recv(self, _n: int) -> bytes:
                return b'{"ok":true}\n'
            def close(self) -> None:
                pass

        with tempfile.TemporaryDirectory() as td:
            fake_sock = os.path.join(td, 'kmux-ctl.sock')
            open(fake_sock, 'w', encoding='utf-8').close()
            env = {'KMUX_CTL_SOCK': fake_sock, 'SHPOOL_SESSION': 'legacy_s1'}
            with mock.patch.dict(os.environ, env, clear=True), \
                 mock.patch.object(kmux_ctl.socket, 'socket', _FakeSock):
                res = kmux_ctl._rpc_call({'op': 'ping'})
            self.assertTrue(res['ok'])
            self.assertEqual(sent_reqs[0].get('caller_session'), 'legacy_s1')

        # 2. cmd_set_var does NOT write junk pane-vars file on typo target when Kitty rejects & zmx not live
        with tempfile.TemporaryDirectory() as pv_td:
            with mock.patch.dict(os.environ, {'KITTY_MUX_PANE_VARS_DIR': pv_td}), \
                 mock.patch.object(kmux_ctl, '_rpc_call', return_value={'ok': False, 'error': "target 'typo_s' not found on host devbox"}), \
                 mock.patch.object(kmux_ctl, '_is_live_zmx_session', return_value=False), \
                 mock.patch.object(sys, 'stdout', io.StringIO()):
                rc_typo = kmux_ctl.cmd_set_var(argparse.Namespace(key='pin_badge', value='3', target='typo_s', json=True))
            self.assertEqual(rc_typo, 1)
            self.assertFalse(os.path.exists(os.path.join(pv_td, 'typo_s.json')))

            # Live detached zmx session DOES persist even if Kitty returned not found
            with mock.patch.dict(os.environ, {'KITTY_MUX_PANE_VARS_DIR': pv_td}), \
                 mock.patch.object(kmux_ctl, '_rpc_call', return_value={'ok': False, 'error': "target 'det_s1' not found on host devbox"}), \
                 mock.patch.object(kmux_ctl, '_is_live_zmx_session', return_value=True), \
                 mock.patch.object(sys, 'stdout', io.StringIO()):
                rc_det = kmux_ctl.cmd_set_var(argparse.Namespace(key='pin_badge', value='4', target='det_s1', json=True))
            self.assertEqual(rc_det, 1)
            self.assertTrue(os.path.isfile(os.path.join(pv_td, 'det_s1.json')))

            # Rejected non-writable key NEVER persists
            with mock.patch.dict(os.environ, {'KITTY_MUX_PANE_VARS_DIR': pv_td}), \
                 mock.patch.object(kmux_ctl, '_rpc_call', return_value={'ok': False, 'error': "key 'pin_badge' is not writable via set_var"}), \
                 mock.patch.object(sys, 'stdout', io.StringIO()):
                rc_rej = kmux_ctl.cmd_set_var(argparse.Namespace(key='pin_badge', value='9', target='rej_s', json=True))
            self.assertEqual(rc_rej, 1)
            self.assertFalse(os.path.exists(os.path.join(pv_td, 'rej_s.json')))

    def test_mux_serialize_tab_name_user_var_fallback(self) -> None:
        registry.reset_for_tests()
        w1 = _FakeWin(91, user_vars={'tab_name': 'Calendar', 'shpool_host': 'devbox', 'shpool_session': 'kmux_w1_p1', 'shpool_ws_id': 'w1'}, session_name='devbox:w1')
        w2 = _FakeWin(92, user_vars={'tab_name': 'Ignored', 'shpool_host': 'devbox', 'shpool_session': 'kmux_w1_p2', 'shpool_ws_id': 'w1'}, session_name='devbox:w1')
        registry.register_pane(91, host='devbox', session='kmux_w1_p1', ws_id='w1', ws_name='one')
        registry.register_pane(92, host='devbox', session='kmux_w1_p2', ws_id='w1', ws_name='one')
        t1 = _FakeTab(901, [w1], name='', session_name='devbox:w1')
        t2 = _FakeTab(902, [w2], name='ExplicitName', session_name='devbox:w1')
        tm = _FakeTM(1, [t1, t2], active_tab=t1)
        ws_meta = {
            'host': 'devbox',
            'ws_id': 'w1',
            'ws_name': 'one',
            'client_id': 'c1',
            'owner_host': 'mac',
            'session_name': 'devbox:w1',
            'generation': 1,
            'rev': 1,
            'next_pane_seq': 3,
        }
        res = shpool_mux.serialize_tab_manager_to_workspace(tm, ws_meta)
        self.assertIsNotNone(res)
        self.assertEqual(res['tabs'][0]['title'], 'Calendar')
        self.assertEqual(res['tabs'][1]['title'], 'ExplicitName')


if __name__ == '__main__':
    unittest.main()
