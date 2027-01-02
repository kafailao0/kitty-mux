"""Unit tests for kmux-popup UI improvements and P2-4 alert/agent/mute indicators."""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import threading
import time
import unittest
from typing import Any
from unittest import mock

_TESTS_DIR = os.path.dirname(os.path.realpath(__file__))
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)
import _bootstrap  # noqa: F401,E402

from kitty_mux import config as mux_config
from kitty_mux import kmux
from kitty_mux import kmux_render
from kitty_mux import kmux_tree
from kitty_mux import panel_proto
from kitty_mux import remote_context
from kitty_mux import tui_term

_ANSI_RE = re.compile(r'\033\[[0-9;?]*[A-Za-z]')


def _strip_ansi(s: str) -> str:
    return _ANSI_RE.sub('', s)


def _sample_session(
    *,
    host: str = 'devbox',
    ws_id: str = 'w1',
    ws_name: str = 'main',
    tabs: list[dict[str, Any]] | None = None,
    attached_here: bool = True,
    os_wid: int | None = 1,
    win_num: int = 1,
    is_active: bool = True,
    is_focused: bool = True,
    **extra: Any,
) -> dict[str, Any]:
    sname = f'{host}:{ws_id}'
    skey = f'open:{os_wid}:{sname}' if attached_here else f'avail:{host}:{ws_id}'
    tab_list = tabs if tabs is not None else [{
        'kind': 'tab',
        'parent_key': skey,
        'attached_here': attached_here,
        'snapshot_verified': True,
        'is_shpool': True,
        'os_wid': os_wid,
        'host': host,
        'ws_id': ws_id,
        'ws_name': ws_name,
        'session_name': sname,
        'tab_id': 101,
        'tab_idx': 0,
        'title': 'alpha',
        'raw_title': 'alpha',
        'cwd': '~/alpha',
        'panes_count': 1,
        'is_active': is_active,
        'pin_icon': '',
        'pin_badge': '',
        'tab_badge': '',
        'agent_icons': '',
        'agent_statuses': [],
        'has_bell': False,
        'has_alert': False,
        'notify_suppress': False,
        'notify_priority': '',
        'is_zoomed': False,
    }]
    sess: dict[str, Any] = {
        'kind': 'session',
        'session_key': skey,
        'os_wid': os_wid,
        'win_num': win_num,
        'in_current_win': True,
        'attached_here': attached_here,
        'snapshot_verified': True,
        'is_shpool': True,
        'host': host,
        'ws_id': ws_id,
        'ws_name': ws_name,
        'session_name': sname,
        'color': 'blue',
        'tab_id': 101,
        'tabs_count': len(tab_list),
        'panes_count': sum(int(t.get('panes_count') or 1) for t in tab_list),
        'is_active': is_active,
        'is_focused': is_focused,
        'detached': not attached_here,
        'owner_host': '',
        'summary': '',
        'tabs': tab_list,
    }
    sess.update(extra)
    kmux_tree._finalize_session_indicators(sess)
    return sess


class TestKmuxHeaderAndTooltips(unittest.TestCase):
    def test_header_shows_by_host_and_by_window(self) -> None:
        st = kmux_tree.TuiState([kmux_tree.HostEntry(alias='devbox')], None, start_in_tree=True)
        st.host_groups = [{'host': 'devbox', 'os_icon': '', 'sessions': [_sample_session()]}]

        frame_host = _strip_ansi(kmux_render.render_tui(st, 80, 24))
        self.assertIn('Sessions · by host', frame_host)
        self.assertNotIn('Sessions · by window', frame_host)

        st.group_by = 'window'
        frame_win = _strip_ansi(kmux_render.render_tui(st, 80, 24))
        self.assertIn('Sessions · by window', frame_win)
        self.assertNotIn('Sessions · by host', frame_win)

    def test_redundant_inline_tooltips_removed(self) -> None:
        st = kmux_tree.TuiState(
            [kmux_tree.HostEntry(alias='devbox'), kmux_tree.HostEntry(alias='offlinebox')],
            None,
            start_in_tree=True,
        )
        st.host_groups = [{'host': 'devbox', 'os_icon': '', 'sessions': [_sample_session()]}]

        # Host view: no [n] new or [H] connect or + Other host…
        frame_host = _strip_ansi(kmux_render.render_tui(st, 84, 24))
        self.assertNotIn('[n] new', frame_host)
        self.assertNotIn('[H] connect', frame_host)
        self.assertNotIn('Other host', frame_host)
        self.assertNotIn('[K/J] reorder', frame_host)

        # Window view: no [K/J] reorder inline on window_header, but footer still has K/J reorder
        st.group_by = 'window'
        frame_win = _strip_ansi(kmux_render.render_tui(st, 84, 24))
        self.assertNotIn('[K/J] reorder', frame_win)
        self.assertNotIn('Other host', frame_win)
        lines = [ln for ln in frame_win.split('\r\n') if ln.strip()]
        win_hdr_lines = [ln for ln in lines if 'Window 1' in ln]
        self.assertTrue(win_hdr_lines)
        self.assertNotIn('reorder', win_hdr_lines[0])
        footer_text = '\n'.join(lines[-2:])
        self.assertIn('K/J reorder', footer_text)
        self.assertIn('d detach', footer_text)

    def test_session_footer_wraps_to_show_detach_and_all_actions(self) -> None:
        st = kmux_tree.TuiState([kmux_tree.HostEntry(alias='devbox')], None, start_in_tree=True)
        sess_att = _sample_session(
            host='devbox',
            ws_id='w1',
            ws_name='main',
            attached_here=True,
        )
        sess_det = _sample_session(
            host='devbox',
            ws_id='w2',
            ws_name='bg',
            attached_here=False,
            os_wid=None,
            win_num=0,
        )
        sess_local = _sample_session(
            host='local',
            ws_id='',
            ws_name='local',
            is_shpool=False,
            attached_here=True,
            session_name='__local__',
        )
        st.host_groups = [
            {'host': 'devbox', 'os_icon': '', 'sessions': [sess_att, sess_det]},
            {'host': 'local', 'os_icon': '', 'sessions': [sess_local]},
        ]
        st.expanded_sessions.add(sess_att['session_key'])

        items = st.filtered_tree()
        idx_att = next(i for i, it in enumerate(items) if it.get('kind') == 'session' and it.get('ws_name') == 'main')
        idx_tab = next(i for i, it in enumerate(items) if it.get('kind') == 'tab' and it.get('title') == 'alpha')
        idx_det = next(i for i, it in enumerate(items) if it.get('kind') == 'session' and it.get('ws_name') == 'bg')
        idx_local = next(i for i, it in enumerate(items) if it.get('kind') == 'session' and not it.get('is_shpool'))

        # Attached managed session (by host) at default 82x40 panel shows d detach + all trailing hints
        st.tree_idx = idx_att
        frame_att = _strip_ansi(kmux_render.render_tui(st, 82, 40))
        hdr_row_att = st.ui_buttons['search_tabs'][0]
        footer_att = '\n'.join([ln for ln in frame_att.split('\r\n') if ln.strip()][-2:])
        for tok in ('Enter jump', 'Space expand', 'Tab all', 'm move', 'd detach', 'e rename', 'x kill', 'c color', 'v by win'):
            self.assertIn(tok, footer_att)

        # Attached tab row shows tab-valid actions (no inapplicable d detach) and keeps stable vertical layout
        st.tree_idx = idx_tab
        frame_tab = _strip_ansi(kmux_render.render_tui(st, 82, 40))
        hdr_row_tab = st.ui_buttons['search_tabs'][0]
        self.assertEqual(hdr_row_tab, hdr_row_att)
        footer_tab = [ln for ln in frame_tab.split('\r\n') if ln.strip()][-1]
        self.assertIn('Enter jump', footer_tab)
        self.assertIn('m move', footer_tab)
        self.assertNotIn('d detach', footer_tab)

        # Detached/unattached session shows x kill and v by win (no longer truncated)
        st.tree_idx = idx_det
        frame_det = _strip_ansi(kmux_render.render_tui(st, 82, 40))
        footer_det = '\n'.join([ln for ln in frame_det.split('\r\n') if ln.strip()][-2:])
        for tok in ('Enter attach…', 'A attach all', 'e rename', 'x kill', 'v by win'):
            self.assertIn(tok, footer_det)

        # Local unmanaged session omits inapplicable d detach / c color / x kill
        st.tree_idx = idx_local
        frame_local = _strip_ansi(kmux_render.render_tui(st, 82, 40))
        footer_local = [ln for ln in frame_local.split('\r\n') if ln.strip()][-1]
        self.assertIn('Enter jump', footer_local)
        self.assertNotIn('d detach', footer_local)

        # Attached managed session (by window) shows K/J reorder + d detach + all trailing hints
        st.group_by = 'window'
        items_w = st.filtered_tree()
        st.tree_idx = next(i for i, it in enumerate(items_w) if it.get('kind') == 'session' and it.get('ws_name') == 'main')
        frame_win = _strip_ansi(kmux_render.render_tui(st, 82, 40))
        footer_win = '\n'.join([ln for ln in frame_win.split('\r\n') if ln.strip()][-2:])
        for tok in ('Enter jump', 'K/J reorder', 'm move', 'd detach', 'e rename', 'x kill', 'c color', 'v by host'):
            self.assertIn(tok, footer_win)

        # Every wrapped footer line strictly respects box_w
        wrapped = kmux_render.fit_footer_lines(
            [('Enter', 'jump'), ('Space', 'expand'), ('d', 'detach'), ('x', 'kill')],
            28,
            max_lines=2,
        )
        self.assertEqual(len(wrapped), 2)
        for ln in wrapped:
            self.assertLessEqual(kmux_render.vis_len(ln), 28)


class TestDisconnectedHostsInline(unittest.TestCase):
    def test_disconnected_hosts_appear_inline_without_other_hosts(self) -> None:
        hosts = [
            kmux_tree.HostEntry(alias='local', hostname='macbook (this machine)', user='alice'),
            kmux_tree.HostEntry(alias='devbox', hostname='10.0.0.10', user='alice'),
            kmux_tree.HostEntry(alias='archbox', hostname='archbox.local', user='alice'),
            kmux_tree.HostEntry(alias='gitforge.example', hostname='gitforge.example', user='git'),
        ]
        st = kmux_tree.TuiState(hosts, None, start_in_tree=True)
        st.host_groups = [{'host': 'devbox', 'os_icon': '', 'sessions': [_sample_session(host='devbox')]}]

        items = st.filtered_tree()
        kinds = [it.get('kind') for it in items]
        self.assertNotIn('other_host', kinds)

        host_headers = {it['host']: it for it in items if it.get('kind') == 'host_header'}
        self.assertIn('devbox', host_headers)
        self.assertIn('local', host_headers)
        self.assertIn('archbox', host_headers)
        # Git-only remote skipped by default unless searched explicitly
        self.assertNotIn('gitforge.example', host_headers)

        self.assertFalse(host_headers['devbox']['disconnected'])
        self.assertEqual(host_headers['devbox']['session_count'], 1)
        self.assertFalse(host_headers['local']['disconnected'])
        self.assertEqual(host_headers['local']['session_count'], 0)
        self.assertTrue(host_headers['archbox']['disconnected'])
        self.assertEqual(host_headers['archbox']['session_count'], 0)

        # Rendered output shows archbox as disconnected and local as no workspaces
        frame = _strip_ansi(kmux_render.render_tui(st, 80, 24))
        self.assertIn('archbox', frame)
        self.assertIn('disconnected', frame)
        self.assertIn('no workspaces', frame)
        self.assertNotIn('Other host', frame)

        # Filter matches disconnected keyword and explicit git remote
        st.tree_filter = 'offline'
        filtered_off = [it['host'] for it in st.filtered_tree() if it.get('kind') == 'host_header']
        self.assertEqual(filtered_off, ['archbox'])

        st.tree_filter = 'gitforge'
        filtered_git = [it['host'] for it in st.filtered_tree() if it.get('kind') == 'host_header']
        self.assertEqual(filtered_git, ['gitforge.example'])

    def test_probed_empty_remote_host_not_marked_disconnected(self) -> None:
        st = kmux_tree.TuiState([kmux_tree.HostEntry(alias='buildbox')], None, start_in_tree=True)
        st.host_groups = []
        st.remote_fetched_at['buildbox'] = time.time()
        st.remote_ws_cache['buildbox'] = []

        items = st.filtered_tree()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]['kind'], 'host_header')
        self.assertEqual(items[0]['host'], 'buildbox')
        self.assertFalse(items[0]['disconnected'])
        frame = _strip_ansi(kmux_render.render_tui(st, 80, 20))
        self.assertIn('no workspaces', frame)
        self.assertNotIn('disconnected', frame)

    def test_disconnected_host_actions_enter_new_reset_and_esc_return_to_tree(self) -> None:
        hosts = [
            kmux_tree.HostEntry(alias='devbox'),
            kmux_tree.HostEntry(alias='archbox', user='alice'),
        ]
        with mock.patch.object(kmux, 'discover_ssh_hosts', return_value=hosts):
            ctrl = kmux._TuiController()
        st = ctrl.st
        st.host_groups = [{'host': 'devbox', 'os_icon': '', 'sessions': [_sample_session(host='devbox')]}]
        try:
            items = st.filtered_tree()
            disc_idx = next(
                i for i, it in enumerate(items)
                if it.get('kind') == 'host_header' and it.get('host') == 'archbox'
            )
            st.tree_idx = disc_idx

            # Context-aware footer on disconnected host row shows connect/new/reset SSH
            frame_disc = _strip_ansi(kmux_render.render_tui(st, 80, 24))
            footer_line = [ln for ln in frame_disc.split('\r\n') if ln.strip()][-1]
            self.assertIn('Enter connect', footer_line)
            self.assertIn('n new', footer_line)
            self.assertIn('R reset SSH', footer_line)

            # Pressing 'n' on disconnected host opens prompt_new targeting that host
            ctrl._handle_tree_event('CHAR:n')
            self.assertEqual(st.mode, 'prompt_new')
            self.assertEqual(st.host, 'archbox')
            self.assertEqual(st.attach_target, 'current')
            st.mode = 'normal'

            # Pressing 'N' on disconnected host targets new window
            ctrl._handle_tree_event('CHAR:N')
            self.assertEqual(st.mode, 'prompt_new')
            self.assertEqual(st.host, 'archbox')
            self.assertEqual(st.attach_target, 'new')
            st.mode = 'normal'

            # Pressing 'H' prompts directly for custom host (no hosts submenu!)
            ctrl._handle_tree_event('CHAR:H')
            self.assertEqual(st.mode, 'prompt_host')
            self.assertEqual(st.view, 'tree')
            st.mode = 'normal'

            # Pressing 'R' on disconnected host resets SSH ControlMaster directly
            reset_calls: list[str] = []
            done_reset = threading.Event()
            with mock.patch.object(kmux, 'reset_control_master', side_effect=lambda h: (reset_calls.append(h), f'Reset {h}')[1]), \
                 mock.patch.object(kmux.time, 'sleep'), \
                 mock.patch.object(ctrl, 'refresh_tree'), \
                 mock.patch.object(ctrl, 'start_remote_tree_sync', side_effect=lambda: done_reset.set()):
                ctrl._handle_tree_event('CHAR:R')
                self.assertTrue(done_reset.wait(timeout=2.0))
            self.assertEqual(reset_calls, ['archbox'])
            orig_notify = ctrl.notify

            # Pressing Enter on disconnected host stays in main tree, wakes inline & expands sessions
            gate = threading.Event()
            done_conn = threading.Event()
            remote_rows = [
                {'id': 'ws9', 'name': 'lab', 'tabs_count': 1, 'panes_count': 1, 'attached_panes': 0},
                {'id': 'ws10', 'name': 'ops', 'tabs_count': 2, 'panes_count': 2, 'attached_panes': 0},
            ]

            def _fake_list_ws(h: str) -> tuple[list[dict[str, Any]], str | None]:
                gate.wait(timeout=2.0)
                return (remote_rows, None)

            def _fake_query_tree(**kwargs: Any) -> tuple[list[dict[str, Any]], None, None]:
                r_cache = kwargs.get('remote_ws_by_host') or {}
                groups = [{'host': 'devbox', 'os_icon': '', 'sessions': [_sample_session(host='devbox')]}]
                if r_cache.get('archbox'):
                    groups.append({
                        'host': 'archbox',
                        'os_icon': '',
                        'sessions': [
                            _sample_session(
                                host='archbox',
                                ws_id=r['id'],
                                ws_name=r['name'],
                                attached_here=False,
                                detached=True,
                                os_wid=None,
                                win_num=0,
                                in_current_win=False,
                                is_active=False,
                            )
                            for r in r_cache['archbox']
                        ],
                    })
                return (groups, None, None)

            def _notify_conn() -> None:
                orig_notify()
                if 'archbox' not in st.connecting_hosts:
                    done_conn.set()

            ctrl.notify = _notify_conn
            with mock.patch.object(kmux.shpool_mux, 'list_workspaces', side_effect=_fake_list_ws), \
                 mock.patch.object(kmux, 'query_host_tree', side_effect=_fake_query_tree), \
                 mock.patch.object(kmux_tree, 'save_remote_ws_cache'):
                ctrl._handle_tree_event('ENTER')
                # Must stay on main tree (no workspaces submenu) with inline 'connecting…' badge
                self.assertEqual(st.view, 'tree')
                self.assertIn('archbox', st.connecting_hosts)
                frame_conn = _strip_ansi(kmux_render.render_tui(st, 80, 24))
                self.assertIn('connecting…', frame_conn)
                # Non-blocking: second Enter while connecting shows toast instead of spawning duplicate
                ctrl._handle_tree_event('ENTER')
                self.assertIn('Already connecting', st.toast)
                gate.set()
                self.assertTrue(done_conn.wait(timeout=2.0))

            self.assertEqual(st.view, 'tree')
            self.assertNotIn('archbox', st.connecting_hosts)
            self.assertEqual(st.remote_ws_cache.get('archbox'), remote_rows)
            self.assertIn('archbox', st.remote_fetched_at)
            after_items = st.filtered_tree()
            # Cursor automatically moved from archbox host_header to its first expanded session ('lab')
            self.assertEqual(after_items[st.tree_idx]['kind'], 'session')
            self.assertEqual(after_items[st.tree_idx]['host'], 'archbox')
            self.assertEqual(after_items[st.tree_idx]['ws_name'], 'lab')
            ctrl.notify = orig_notify
        finally:
            ctrl.wake.close()

    def test_inline_connect_preserves_cursor_when_user_navigates_away_and_handles_empty_error_and_custom_host(self) -> None:
        hosts = [
            kmux_tree.HostEntry(alias='devbox'),
            kmux_tree.HostEntry(alias='archbox', user='alice'),
        ]
        with mock.patch.object(kmux, 'discover_ssh_hosts', return_value=hosts):
            ctrl = kmux._TuiController()
        st = ctrl.st
        st.host_groups = [{'host': 'devbox', 'os_icon': '', 'sessions': [_sample_session(host='devbox')]}]
        try:
            # 1. Navigate away while archbox connects -> cursor stays on devbox session, toast announces connection
            gate = threading.Event()
            done_c = threading.Event()
            orig_notify = ctrl.notify

            def _notify_c() -> None:
                orig_notify()
                if 'archbox' not in st.connecting_hosts:
                    done_c.set()

            ctrl.notify = _notify_c
            remote_rows = [{'id': 'ws1', 'name': 'work', 'tabs_count': 1, 'panes_count': 1, 'attached_panes': 0}]

            def _fake_q(**kwargs: Any) -> tuple[list[dict[str, Any]], None, None]:
                r_cache = kwargs.get('remote_ws_by_host') or {}
                groups = [{'host': 'devbox', 'os_icon': '', 'sessions': [_sample_session(host='devbox')]}]
                if r_cache.get('archbox'):
                    groups.append({
                        'host': 'archbox',
                        'os_icon': '',
                        'sessions': [
                            _sample_session(
                                host='archbox', ws_id='ws1', ws_name='work',
                                attached_here=False, detached=True, os_wid=None, win_num=0,
                                in_current_win=False, is_active=False,
                            )
                        ],
                    })
                return (groups, None, None)

            items = st.filtered_tree()
            st.tree_idx = next(i for i, it in enumerate(items) if it.get('host') == 'archbox')
            with mock.patch.object(kmux.shpool_mux, 'list_workspaces', side_effect=lambda _h: (gate.wait(2.0), (remote_rows, None))[1]), \
                 mock.patch.object(kmux, 'query_host_tree', side_effect=_fake_q), \
                 mock.patch.object(kmux_tree, 'save_remote_ws_cache'):
                ctrl._handle_tree_event('ENTER')
                # Move cursor up to devbox session while archbox is still waking
                st.tree_idx = 1
                self.assertEqual(st.filtered_tree()[st.tree_idx]['host'], 'devbox')
                gate.set()
                self.assertTrue(done_c.wait(timeout=2.0))
            self.assertEqual(st.filtered_tree()[st.tree_idx]['host'], 'devbox')
            self.assertIn('Connected to archbox', st.toast)

            # 2. Error connecting keeps host disconnected and sets error toast
            done_err = threading.Event()
            ctrl.notify = lambda: (orig_notify(), done_err.set() if 'custombox' not in st.connecting_hosts else None)
            st.group_by = 'window'
            st.mode = 'prompt_host'
            st.input_buf = 'custombox'
            with mock.patch.object(kmux.shpool_mux, 'list_workspaces', return_value=([], 'ssh timeout')):
                ctrl._handle_prompt_event('ENTER')
                self.assertEqual(st.view, 'tree')
                self.assertEqual(st.group_by, 'host')
                self.assertIn('custombox', st.custom_hosts)
                self.assertTrue(done_err.wait(timeout=2.0))
            self.assertEqual(st.toast_kind, 'err')
            self.assertIn('ssh timeout', st.toast)

            # 3. Connected 0-workspace host + Enter opens prompt_new
            st.remote_fetched_at['custombox'] = time.time()
            st.remote_ws_cache['custombox'] = []
            items3 = st.filtered_tree()
            st.tree_idx = next(i for i, it in enumerate(items3) if it.get('kind') == 'host_header' and it.get('host') == 'custombox')
            ctrl._handle_tree_event('ENTER')
            self.assertEqual(st.mode, 'prompt_new')
            self.assertEqual(st.host, 'custombox')
            ctrl.notify = orig_notify
        finally:
            ctrl.wake.close()

    def test_attach_and_move_unified_window_picker(self) -> None:
        hosts = [kmux_tree.HostEntry(alias='devbox'), kmux_tree.HostEntry(alias='archbox')]
        with mock.patch.object(kmux, 'discover_ssh_hosts', return_value=hosts):
            ctrl = kmux._TuiController()
        st = ctrl.st
        w1_sess = _sample_session(host='devbox', ws_id='ws1', ws_name='main', os_wid=10, win_num=1, in_current_win=False, is_active=True)
        w2_sess = _sample_session(host='devbox', ws_id='ws2', ws_name='docs', os_wid=20, win_num=2, in_current_win=True, is_active=True)
        det_tab = {
            'kind': 'tab',
            'parent_key': 'avail:archbox:ws9',
            'attached_here': False,
            'is_shpool': True,
            'os_wid': None,
            'host': 'archbox',
            'ws_id': 'ws9',
            'ws_name': 'lab',
            'session_name': 'archbox-ws9',
            'tab_id': None,
            'tab_idx': 2,
            'title': 'editor',
            'raw_title': 'editor',
            'cwd': '~/lab',
            'panes_count': 1,
            'is_active': False,
        }
        det_sess = _sample_session(
            host='archbox', ws_id='ws9', ws_name='lab',
            attached_here=False, detached=True, os_wid=None, win_num=0,
            in_current_win=False, is_active=False, tabs=[det_tab],
        )
        det_sess['session_key'] = 'avail:archbox:ws9'
        st.host_groups = [
            {'host': 'devbox', 'os_icon': '', 'sessions': [w1_sess, w2_sess]},
            {'host': 'archbox', 'os_icon': '', 'sessions': [det_sess]},
        ]
        try:
            # 1. Detached session + Enter opens Attach picker with current window (W2, os_wid=20) pre-selected
            items = st.filtered_tree()
            det_idx = next(i for i, it in enumerate(items) if it.get('kind') == 'session' and it.get('ws_id') == 'ws9')
            st.tree_idx = det_idx
            with mock.patch.object(ctrl, '_read_current_os_wid', return_value=20):
                ctrl._handle_tree_event('ENTER')
            self.assertEqual(st.mode, 'move_win')
            self.assertEqual(st.move_win_action, 'attach')
            self.assertEqual(st.move_win_idx, 1)  # Window 2 (current)
            frame_pick = _strip_ansi(kmux_render.render_tui(st, 80, 24))
            self.assertIn('Attach lab to:', frame_pick)
            self.assertIn('[1]', frame_pick)
            self.assertIn('[2]', frame_pick)
            self.assertIn('[n] new', frame_pick)

            # Pressing Enter confirms highlighted current window (os_wid=20) with force_move=False
            open_calls: list[tuple[Any, ...]] = []
            done_ev = threading.Event()

            def _fake_open(*args: Any, **kwargs: Any) -> tuple[bool, str]:
                open_calls.append((args, kwargs))
                done_ev.set()
                return (True, '')

            with mock.patch.object(kmux, 'open_workspace_in_kitty', side_effect=_fake_open):
                ctrl._handle_modal_event('ENTER')
                self.assertTrue(done_ev.wait(timeout=2.0))
            self.assertEqual(open_calls[-1][0], ('archbox', 'ws9'))
            self.assertEqual(open_calls[-1][1]['target_os_wid'], '20')
            self.assertFalse(open_calls[-1][1]['force_move'])
            self.assertIsNone(open_calls[-1][1]['focus_tab_idx'])

            # 2. Arrow right from W2 (idx 1) moves to [n] new (idx 2); Enter attaches in new window
            st.busy_msg = ''
            st.should_exit = False
            done_ev.clear()
            with mock.patch.object(ctrl, '_read_current_os_wid', return_value=20):
                ctrl._handle_tree_event('ENTER')
            ctrl._handle_modal_event('RIGHT')
            self.assertEqual(st.move_win_idx, 2)  # [n] new
            with mock.patch.object(kmux, 'open_workspace_in_kitty', side_effect=_fake_open):
                ctrl._handle_modal_event('ENTER')
                self.assertTrue(done_ev.wait(timeout=2.0))
            self.assertEqual(open_calls[-1][1]['target_os_wid'], 'new')
            self.assertFalse(open_calls[-1][1]['force_move'])

            # 3. Detached tab + Enter opens Attach picker and passes focus_tab_idx=2 to chosen window (key '1')
            st.busy_msg = ''
            st.should_exit = False
            done_ev.clear()
            st.expanded_sessions.add('avail:archbox:ws9')
            items_exp = st.filtered_tree()
            st.tree_idx = next(i for i, it in enumerate(items_exp) if it.get('kind') == 'tab' and it.get('ws_id') == 'ws9')
            with mock.patch.object(ctrl, '_read_current_os_wid', return_value=20):
                ctrl._handle_tree_event('ENTER')
            self.assertEqual(st.mode, 'move_win')
            self.assertEqual(st.target_tab_idx, 2)
            with mock.patch.object(kmux, 'open_workspace_in_kitty', side_effect=_fake_open):
                ctrl._handle_modal_event('CHAR:1')
                self.assertTrue(done_ev.wait(timeout=2.0))
            self.assertEqual(open_calls[-1][1]['target_os_wid'], '10')
            self.assertEqual(open_calls[-1][1]['focus_tab_idx'], 2)
            self.assertFalse(open_calls[-1][1]['force_move'])

            # 4. Attached session + 'm' opens Move picker pre-selecting first OTHER window (W1 for W2 session)
            st.busy_msg = ''
            st.should_exit = False
            done_ev.clear()
            st.tree_idx = next(i for i, it in enumerate(items_exp) if it.get('kind') == 'session' and it.get('ws_id') == 'ws2')
            with mock.patch.object(ctrl, '_read_current_os_wid', return_value=20):
                ctrl._handle_tree_event('CHAR:m')
            self.assertEqual(st.mode, 'move_win')
            self.assertEqual(st.move_win_action, 'move')
            self.assertEqual(st.move_win_idx, 0)  # Window 1 (other than source Window 2)
            frame_mv = _strip_ansi(kmux_render.render_tui(st, 80, 24))
            self.assertIn('Move session to:', frame_mv)
            with mock.patch.object(kmux, 'open_workspace_in_kitty', side_effect=_fake_open):
                ctrl._handle_modal_event('ENTER')
                self.assertTrue(done_ev.wait(timeout=2.0))
            self.assertEqual(open_calls[-1][1]['target_os_wid'], '10')
            self.assertTrue(open_calls[-1][1]['force_move'])
            self.assertEqual(open_calls[-1][1]['src_os_wid'], 20)
        finally:
            ctrl.wake.close()


class TestTabBarLabelMatching(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self._cfg_path = os.path.join(self._td.name, 'kitty_mux.toml')
        with open(self._cfg_path, 'w', encoding='utf-8') as f:
            f.write(
                '[statusbar]\n'
                'use_osc_title = false\n'
                'home_dirs = ["/srv/home/alice"]\n'
                'path_workspace_patterns = [\n'
                '  "^/srv/workspaces/[^/]+/([^/]+)(?:/.*)?$",\n'
                ']\n'
                '[statusbar.host_aliases]\n'
                '"box-1.example.net" = "workbox"\n'
            )
        self._env_patch = mock.patch.dict(os.environ, {'KITTY_MUX_CONFIG': self._cfg_path})
        self._env_patch.start()
        mux_config.reload_config()

    def tearDown(self) -> None:
        self._env_patch.stop()
        mux_config.reload_config()
        self._td.cleanup()

    def test_workspace_or_dir_and_meaningful_title(self) -> None:
        self.assertEqual(
            kmux_tree.workspace_or_dir('/srv/workspaces/alice/feature_x/src/app'),
            'feature_x',
        )
        self.assertEqual(kmux_tree.workspace_or_dir('/srv/home/alice'), '~')
        self.assertEqual(kmux_tree.workspace_or_dir('/home/alice'), '~')
        self.assertEqual(kmux_tree.workspace_or_dir('/home/alice/repos/demo'), 'demo')
        self.assertEqual(kmux_tree.workspace_or_dir('/'), '/')

        self.assertFalse(kmux_tree.is_meaningful_app_title('zsh'))
        self.assertFalse(kmux_tree.is_meaningful_app_title('-bash /tmp'))
        self.assertFalse(kmux_tree.is_meaningful_app_title('alice@devbox: ~/src'))
        self.assertFalse(kmux_tree.is_meaningful_app_title('/home/alice/proj'))
        self.assertFalse(kmux_tree.is_meaningful_app_title('demo', '/home/alice/repos/demo'))
        self.assertTrue(kmux_tree.is_meaningful_app_title('nvim', '/home/alice/repos/demo'))

    def test_parity_with_tab_bar_helpers_under_kitty(self) -> None:
        try:
            from kitty_mux import tab_bar
        except ImportError:
            self.skipTest('requires Kitty runtime')
        paths = [
            '/srv/workspaces/alice/alpha/src',
            '/srv/home/alice',
            '/home/alice',
            '/home/alice/code/widget',
            '~',
            '/',
            '',
        ]
        for p in paths:
            self.assertEqual(kmux_tree.workspace_or_dir(p), tab_bar._workspace_or_dir(p), p)
        titles = [
            ('nvim', '/home/alice/code/widget'),
            ('zsh', '/home/alice/code/widget'),
            ('widget', '/home/alice/code/widget'),
            ('alice@devbox: ~', None),
            ('~/code', None),
            ('Agent: Refactor', '/srv/workspaces/alice/alpha/src'),
        ]
        for t, cwd in titles:
            self.assertEqual(
                kmux_tree.is_meaningful_app_title(t, cwd),
                tab_bar._is_meaningful_app_title(t, cwd),
                (t, cwd),
            )

    def test_resolve_ls_tab_summary_matches_tab_bar_priority(self) -> None:
        ssh_cmd = ['/usr/bin/python3', remote_context._SSH_SCRIPT_REALPATH, '--session=kmux_w1_p1', '--ws-id=w1', 'box-1.example.net']

        # 1. Explicit overridden tab title wins over everything
        t_explicit = {
            'id': 1,
            'title': 'my-custom-tab',
            'title_overridden': True,
            'windows': [{
                'id': 10,
                'is_active': True,
                'cmdline': ssh_cmd,
                'user_vars': {
                    'tab_name': 'script-name',
                    'remote_cwd': '/srv/workspaces/alice/feature_x/src',
                    'shpool_ws_id': 'w1',
                    'shpool_session': 'kmux_w1_p1',
                },
            }],
        }
        s1 = kmux_tree.resolve_ls_tab_summary(t_explicit, {})
        self.assertEqual(s1['label'], 'my-custom-tab')

        # 2. user_vars['tab_name'] wins when title is not overridden
        t_script = {
            'id': 2,
            'title': 'Agent: Long Task Title',
            'title_overridden': False,
            'windows': [{
                'id': 11,
                'is_active': True,
                'cmdline': ssh_cmd,
                'user_vars': {
                    'tab_name': 'build-watcher',
                    'remote_cwd': '/srv/workspaces/alice/feature_x/src',
                    'shpool_ws_id': 'w1',
                    'shpool_session': 'kmux_w1_p1',
                },
            }],
        }
        s2 = kmux_tree.resolve_ls_tab_summary(t_script, {})
        self.assertEqual(s2['label'], 'build-watcher')

        # 3. Managed workspace tab uses path_workspace_patterns (NOT noisy window title)
        #    AND skips auxiliary split pane with a different CWD!
        t_ws = {
            'id': 3,
            'title': 'Agent: Auto-Repair 9999',
            'title_overridden': False,
            'windows': [
                {
                    'id': 12,
                    'is_active': True,
                    'cmdline': ssh_cmd,
                    'user_vars': {
                        'kmux_aux_pane': '1',
                        'remote_cwd': '/srv/workspaces/alice/wrong_aux/src',
                        'shpool_ws_id': 'w1',
                        'shpool_session': 'kmux_w1_p2',
                        'tab_badge': '\uf0e52',
                    },
                },
                {
                    'id': 13,
                    'is_active': False,
                    'cmdline': ssh_cmd,
                    'program_status': [{'state': 'working', 'app': 'agent'}],
                    'user_vars': {
                        'remote_cwd': '/srv/workspaces/alice/real_ws/src',
                        'shpool_ws_id': 'w1',
                        'shpool_session': 'kmux_w1_p1',
                    },
                },
            ],
        }
        s3 = kmux_tree.resolve_ls_tab_summary(t_ws, {})
        self.assertEqual(s3['label'], 'real_ws')
        self.assertEqual(s3['tab_badge'], '\uf0e52')
        self.assertEqual(s3['agent_icons'], '\u2726')

        # 4. Pinned tab uses pin_icon + app title & extracts pin_badge from title fallback (including 0m/now)
        t_pin = {
            'id': 4,
            'title': 'cal-tui·0m',
            'title_overridden': False,
            'windows': [{
                'id': 14,
                'is_active': True,
                'cmdline': ssh_cmd,
                'user_vars': {
                    'pin_icon': '\U000f00ed',
                    'remote_cwd': '/srv/home/alice',
                    'shpool_ws_id': 'w1',
                    'shpool_session': 'kmux_w1_p3',
                },
            }],
        }
        s4 = kmux_tree.resolve_ls_tab_summary(t_pin, {})
        self.assertEqual(s4['label'], 'cal-tui·0m')
        self.assertEqual(s4['pin_icon'], '\U000f00ed')
        self.assertEqual(s4['pin_badge'], '0m')
        self.assertTrue(s4['has_alert'])

        # 5. Unpinned tab ending in (now) does NOT falsely extract pin_badge or trigger alert
        t_unpinned_now = {
            'id': 5,
            'title': 'docs (now)',
            'title_overridden': False,
            'windows': [{
                'id': 15,
                'is_active': True,
                'cmdline': ['/bin/zsh'],
                'cwd': '/home/alice/docs',
                'user_vars': {},
            }],
        }
        s5 = kmux_tree.resolve_ls_tab_summary(t_unpinned_now, {})
        self.assertEqual(s5['label'], 'docs (now)')
        self.assertEqual(s5['pin_badge'], '')
        self.assertFalse(s5['has_alert'])

        # 6. Local unmanaged tab with shell title resolves foreground child CWD
        t_local = {
            'id': 6,
            'title': 'zsh',
            'title_overridden': False,
            'windows': [{
                'id': 16,
                'is_active': True,
                'cmdline': ['/bin/zsh'],
                'cwd': '/home/alice',
                'foreground_processes': [{'cwd': '/home/alice/code/myproj', 'cmdline': ['zsh']}],
                'user_vars': {},
            }],
        }
        s6 = kmux_tree.resolve_ls_tab_summary(t_local, {})
        self.assertEqual(s6['label'], 'myproj')

        # 7. Workspace tab with no remote_cwd falls back to display_host alias
        t_no_cwd = {
            'id': 7,
            'title': 'ssh',
            'title_overridden': False,
            'windows': [{
                'id': 17,
                'is_active': True,
                'cmdline': ssh_cmd,
                'user_vars': {'shpool_ws_id': 'w1', 'shpool_session': 'kmux_w1_p4'},
            }],
        }
        s7 = kmux_tree.resolve_ls_tab_summary(t_no_cwd, {})
        self.assertEqual(s7['label'], 'workbox')

    def test_unattached_session_tab_resolves_workspace_dir(self) -> None:
        ws = {
            'id': 'w9',
            'name': 'saved',
            'tabs_count': 1,
            'panes_count': 1,
            'attached_panes': 0,
            'tabs': [{'idx': 0, 'title': '', 'cwd': '/srv/workspaces/alice/delta/src', 'panes_count': 1}],
        }
        sess = kmux_tree._build_unattached_session('devbox', ws)
        self.assertEqual(sess['tabs'][0]['title'], 'delta')

    def test_live_session_cwds_and_manifest_override_stale_remote_cwd(self) -> None:
        """Two tabs launched from dev1 where tab 0 cd'd to dev must render ['dev', 'dev1'], never two dev1 tabs."""
        ssh_p20 = ['/usr/bin/python3', remote_context._SSH_SCRIPT_REALPATH, '--session=kmux_w1_p20', '--ws-id=w1', 'box-1.example.net']
        ssh_p1 = ['/usr/bin/python3', remote_context._SSH_SCRIPT_REALPATH, '--session=kmux_w1_p1', '--ws-id=w1', 'box-1.example.net']
        ls_payload = [{
            'id': 1,
            'is_focused': True,
            'tabs': [
                {
                    'id': 24,
                    'is_active': False,
                    'title': 'Agent',
                    'title_overridden': False,
                    'windows': [{
                        'id': 34,
                        'is_active': True,
                        'cmdline': ssh_p20,
                        'user_vars': {
                            'shpool_ws_id': 'w1',
                            'shpool_ws_name': 'dev',
                            'shpool_session': 'kmux_w1_p20',
                            'remote_cwd': '/srv/workspaces/alice/dev1/src',  # stale launch-time CWD!
                        },
                    }],
                },
                {
                    'id': 12,
                    'is_active': True,
                    'title': 'Agent',
                    'title_overridden': False,
                    'windows': [{
                        'id': 12,
                        'is_active': True,
                        'cmdline': ssh_p1,
                        'user_vars': {
                            'shpool_ws_id': 'w1',
                            'shpool_ws_name': 'dev',
                            'shpool_session': 'kmux_w1_p1',
                            'remote_cwd': '/srv/workspaces/alice/dev1/src',
                        },
                    }],
                },
            ],
        }]
        fake_ls = mock.Mock(returncode=0, stdout=json.dumps(ls_payload), stderr='')

        # 1. Live session_cwds wins over both stale uv.remote_cwd and older manifest tab CWD
        stale_manifest = {
            'box-1.example.net': [{
                'id': 'w1',
                'name': 'dev',
                'tabs': [
                    {'idx': 0, 'title': '', 'cwd': '/srv/workspaces/alice/old_ws/src'},
                    {'idx': 1, 'title': '', 'cwd': '/srv/workspaces/alice/dev1/src'},
                ],
            }],
        }
        live_cwds = {
            'box-1.example.net': {
                'kmux_w1_p20': '/srv/workspaces/alice/dev/src',
                'kmux_w1_p1': '/srv/workspaces/alice/dev1/src',
            },
        }
        with mock.patch.object(kmux_tree.subprocess, 'run', return_value=fake_ls), \
             mock.patch.object(kmux_tree.shpool_mux, 'list_workspaces', return_value=([], None)):
            groups, err, _ = kmux_tree.query_host_tree(
                current_os_wid=1,
                remote_ws_by_host=stale_manifest,
                session_cwds_by_host=live_cwds,
            )
        self.assertIsNone(err)
        self.assertEqual([t['title'] for t in groups[0]['sessions'][0]['tabs']], ['dev', 'dev1'])

        # 2. Cold session_cwds falls back to manifest tab CWDs when tab count matches
        good_manifest = {
            'box-1.example.net': [{
                'id': 'w1',
                'name': 'dev',
                'tabs': [
                    {'idx': 0, 'title': '', 'cwd': '/srv/workspaces/alice/dev/src'},
                    {'idx': 1, 'title': '', 'cwd': '/srv/workspaces/alice/dev1/src'},
                ],
            }],
        }
        with mock.patch.object(kmux_tree.subprocess, 'run', return_value=fake_ls), \
             mock.patch.object(kmux_tree.shpool_mux, 'list_workspaces', return_value=([], None)):
            groups2, err2, _ = kmux_tree.query_host_tree(
                current_os_wid=1,
                remote_ws_by_host=good_manifest,
                session_cwds_by_host={},
            )
        self.assertIsNone(err2)
        self.assertEqual([t['title'] for t in groups2[0]['sessions'][0]['tabs']], ['dev', 'dev1'])

        # 3. Manifest fallback is skipped when tab counts diverge (prevents mis-indexed labels)
        mismatched_manifest = {
            'box-1.example.net': [{
                'id': 'w1',
                'name': 'dev',
                'tabs': [
                    {'idx': 0, 'title': '', 'cwd': '/srv/workspaces/alice/wrong_idx/src'},
                ],
            }],
        }
        with mock.patch.object(kmux_tree.subprocess, 'run', return_value=fake_ls), \
             mock.patch.object(kmux_tree.shpool_mux, 'list_workspaces', return_value=([], None)):
            groups3, err3, _ = kmux_tree.query_host_tree(
                current_os_wid=1,
                remote_ws_by_host=mismatched_manifest,
                session_cwds_by_host={},
            )
        self.assertIsNone(err3)
        self.assertEqual([t['title'] for t in groups3[0]['sessions'][0]['tabs']], ['dev1', 'dev1'])

    def test_parse_session_cwds_output_and_cache_roundtrip(self) -> None:
        raw = (
            'SESS_CWD 200 kmux_w1_p1 /srv/workspaces/alice/child/src\n'
            'SESS_CWD 100 kmux_w1_p1 /srv/workspaces/alice/dev/src\n'
            'SESS_CWD 150 kmux_w1_p2 file://devbox/srv/workspaces/alice/dev%20two/src\n'
            'SESS_CWD bad kmux_w1_p3 /tmp/ignored\n'
        )
        parsed = kmux_tree._parse_session_cwds_output(raw)
        # Lowest PID wins for kmux_w1_p1; file:// URI decoded for kmux_w1_p2
        self.assertEqual(parsed, {
            'kmux_w1_p1': '/srv/workspaces/alice/dev/src',
            'kmux_w1_p2': '/srv/workspaces/alice/dev two/src',
        })

        # Persist & reload session_cwds without polluting remote_ws_cache for local-only entries
        kmux_tree.save_remote_ws_cache(
            {'devbox': [{'id': 'w1', 'name': 'dev', 'tabs': [{'idx': 0, 'cwd': '/srv/workspaces/alice/dev/src'}]}]},
            {'devbox': 'linux'},
            fetched_at_by_host={'devbox': 1000.0},
            session_cwds_by_host={
                'devbox': {'kmux_w1_p1': '/srv/workspaces/alice/dev/src'},
                'local': {'kmux_l1_p1': '/home/alice/myproj'},
            },
            cwds_fetched_at_by_host={'devbox': 1000.0, 'local': 1000.0},
            now=1000.0,
        )
        ws_out, _os_out, _ts_out = kmux_tree.load_remote_ws_cache_detailed(now=1030.0)
        self.assertIn('devbox', ws_out)
        self.assertNotIn('local', ws_out)

        cwds_out, cwds_ts = kmux_tree.load_session_cwds_cache(now=1200.0)
        self.assertEqual(cwds_out.get('devbox'), {'kmux_w1_p1': '/srv/workspaces/alice/dev/src'})
        self.assertEqual(cwds_out.get('local'), {'kmux_l1_p1': '/home/alice/myproj'})
        self.assertEqual(cwds_ts.get('local'), 1000.0)

        # Cached manifest tabs remain readable as CWD fallback even past 60s REMOTE_WS_CACHE_TTL
        m_tabs = kmux_tree.load_cached_manifest_tabs()
        self.assertEqual(m_tabs[('devbox', 'w1')][0]['cwd'], '/srv/workspaces/alice/dev/src')

    def test_controller_remote_sync_probes_live_session_cwds_and_refreshes(self) -> None:
        with mock.patch.object(kmux, 'discover_ssh_hosts', return_value=[]):
            ctrl = kmux._TuiController()
        try:
            ctrl.st.host_groups = [{
                'host': 'devbox',
                'os_icon': '',
                'sessions': [_sample_session(host='devbox', ws_id='w1', ws_name='dev')],
            }]
            refreshed = threading.Event()
            with mock.patch.object(kmux_tree, 'probe_remote_hosts_passive', return_value={'devbox': ([], 'linux')}), \
                 mock.patch.object(
                     kmux_tree,
                     'probe_all_session_cwds_passive',
                     return_value={'devbox': {'kmux_w1_p20': '/srv/workspaces/alice/dev/src'}},
                 ), \
                 mock.patch.object(kmux_tree, 'save_remote_ws_cache') as m_save, \
                 mock.patch.object(ctrl, 'refresh_tree', side_effect=lambda **_kw: refreshed.set()):
                ctrl.start_remote_tree_sync()
                self.assertTrue(refreshed.wait(timeout=2.0))
            self.assertEqual(
                ctrl.st.session_cwds_cache.get('devbox'),
                {'kmux_w1_p20': '/srv/workspaces/alice/dev/src'},
            )
            m_save.assert_called_once()
        finally:
            ctrl.wake.close()


class TestP24SwitcherIndicators(unittest.TestCase):
    def test_query_host_tree_extracts_alerts_agents_mute_and_badges(self) -> None:
        ssh_cmd = ['/usr/bin/python3', remote_context._SSH_SCRIPT_REALPATH, '--session=kmux_w1_p1', '--ws-id=w1', 'devbox']
        ls_payload = [{
            'id': 1,
            'is_focused': True,
            'tabs': [
                {
                    'id': 10,
                    'is_active': False,
                    'layout': 'splits',
                    'title': 'Agent: Done Task',
                    'title_overridden': False,
                    'windows': [{
                        'id': 100,
                        'is_active': True,
                        'needs_attention': False,
                        'cmdline': ssh_cmd,
                        'program_status': [{'state': 'done', 'app': 'agent'}],
                        'user_vars': {
                            'shpool_ws_id': 'w1',
                            'shpool_ws_name': 'dev',
                            'shpool_session': 'kmux_w1_p1',
                            'remote_cwd': '/home/alice/repo-a',
                        },
                    }],
                },
                {
                    'id': 11,
                    'is_active': False,
                    'layout': 'stack',
                    'title': 'Agent: Blocked',
                    'title_overridden': False,
                    'windows': [
                        {
                            'id': 101,
                            'is_active': True,
                            'needs_attention': False,
                            'cmdline': ssh_cmd,
                            'program_status': [{'state': 'blocked', 'kind': 'question', 'app': 'agent'}],
                            'user_vars': {
                                'shpool_ws_id': 'w1',
                                'shpool_ws_name': 'dev',
                                'shpool_session': 'kmux_w1_p2',
                                'remote_cwd': '/home/alice/repo-b',
                            },
                        },
                        {
                            'id': 102,
                            'is_active': False,
                            'needs_attention': False,
                            'cmdline': ssh_cmd,
                            'user_vars': {
                                'kmux_aux_pane': '1',
                                'shpool_ws_id': 'w1',
                                'shpool_ws_name': 'dev',
                                'shpool_session': 'kmux_w1_p3',
                                'tab_badge': '\uf0e53',
                            },
                        },
                    ],
                },
                {
                    'id': 12,
                    'is_active': False,
                    'layout': 'splits',
                    'title': 'muted-tab',
                    'title_overridden': True,
                    'windows': [{
                        'id': 103,
                        'is_active': True,
                        'needs_attention': True,
                        'cmdline': ssh_cmd,
                        'program_status': [{'state': 'error', 'app': 'agent'}],
                        'user_vars': {
                            'shpool_ws_id': 'w1',
                            'shpool_ws_name': 'dev',
                            'shpool_session': 'kmux_w1_p4',
                            'notify_suppress': '1',
                        },
                    }],
                },
                {
                    'id': 13,
                    'is_active': False,
                    'layout': 'splits',
                    'title': 'quiet-dash',
                    'title_overridden': True,
                    'windows': [{
                        'id': 104,
                        'is_active': True,
                        'needs_attention': True,
                        'cmdline': ssh_cmd,
                        'user_vars': {
                            'shpool_ws_id': 'w1',
                            'shpool_ws_name': 'dev',
                            'shpool_session': 'kmux_w1_p5',
                            'notify_priority': 'none',
                        },
                    }],
                },
                {
                    'id': 14,
                    'is_active': True,
                    'layout': 'splits',
                    'title': 'high-prio',
                    'title_overridden': True,
                    'windows': [{
                        'id': 105,
                        'is_active': True,
                        'needs_attention': False,
                        'cmdline': ssh_cmd,
                        'user_vars': {
                            'shpool_ws_id': 'w1',
                            'shpool_ws_name': 'dev',
                            'shpool_session': 'kmux_w1_p6',
                            'notify_priority': 'high',
                        },
                    }],
                },
            ],
        }]
        fake_ls = mock.Mock(returncode=0, stdout=json.dumps(ls_payload), stderr='')
        try:
            with tempfile.TemporaryDirectory() as td:
                cfg_p = os.path.join(td, 'kitty_mux.toml')
                with open(cfg_p, 'w', encoding='utf-8') as f:
                    f.write('[statusbar]\nuse_osc_title = false\n')
                with mock.patch.dict(os.environ, {'KITTY_MUX_CONFIG': cfg_p}):
                    mux_config.reload_config()
                    with mock.patch.object(kmux_tree.subprocess, 'run', return_value=fake_ls), \
                         mock.patch.object(kmux_tree.shpool_mux, 'list_workspaces', return_value=([], None)):
                        groups, err, _warn = kmux_tree.query_host_tree(current_os_wid=1)
        finally:
            mux_config.reload_config()
        self.assertIsNone(err)
        self.assertEqual(len(groups), 1)
        sess = groups[0]['sessions'][0]
        tabs = sess['tabs']
        self.assertEqual([t['title'] for t in tabs], ['repo-a', 'repo-b', 'muted-tab', 'quiet-dash', 'high-prio'])

        # Tab 0: done alert
        self.assertTrue(tabs[0]['has_alert'])
        self.assertEqual(tabs[0]['agent_icons'], '\u2714')

        # Tab 1: needs_input + VCS badge + zoomed stack
        self.assertTrue(tabs[1]['has_alert'])
        self.assertEqual(tabs[1]['agent_icons'], '?')
        self.assertEqual(tabs[1]['tab_badge'], '\uf0e53')
        self.assertTrue(tabs[1]['is_zoomed'])

        # Tab 2: notify_suppress suppresses bell and error alert
        self.assertTrue(tabs[2]['notify_suppress'])
        self.assertFalse(tabs[2]['has_alert'])
        self.assertFalse(tabs[2]['has_bell'])

        # Tab 3: notify_priority='none' suppresses bell without muting
        self.assertEqual(tabs[3]['notify_priority'], 'none')
        self.assertFalse(tabs[3]['notify_suppress'])
        self.assertFalse(tabs[3]['has_alert'])
        self.assertFalse(tabs[3]['has_bell'])

        # Tab 4: notify_priority='high' triggers alert
        self.assertEqual(tabs[4]['notify_priority'], 'high')
        self.assertTrue(tabs[4]['has_alert'])

        # Session rollup counts only non-suppressed active statuses
        self.assertEqual(sess['agent_counts'], {'running': 0, 'done': 1, 'needs_input': 1, 'error': 0})
        self.assertTrue(sess['has_alert'])
        self.assertFalse(sess['all_muted'])

        # Render expanded tree and verify indicators & exact box widths
        st = kmux_tree.TuiState([], None, start_in_tree=True)
        st.host_groups = groups
        st.expanded_sessions.add(sess['session_key'])
        raw_frame = kmux_render.render_tui(st, 80, 24)
        plain = _strip_ansi(raw_frame)
        self.assertIn('\u2714', plain)           # ✔
        self.assertIn('?', plain)                # ?
        self.assertIn('\uf0e53', plain)          # VCS badge
        self.assertIn(kmux_tree.ICON_MUTED, plain)
        self.assertIn(kmux_tree.ICON_BELL, plain)
        self.assertIn(kmux_tree.ICON_ZOOM, plain)

        # Verify every rendered tree row stays within exact inner_w at narrow & wide widths
        for inner_w in (26, 40, 74):
            for it in st.filtered_tree():
                for sel in (False, True):
                    row = kmux_render._render_tree_row(it, sel, inner_w)
                    self.assertEqual(kmux_render.vis_len(row), inner_w, (inner_w, sel, it.get('kind'), _strip_ansi(row)))

    def test_all_muted_session_displays_muted_icon(self) -> None:
        tab = {
            'kind': 'tab', 'parent_key': 'open:1:devbox:w1', 'attached_here': True,
            'is_shpool': True, 'os_wid': 1, 'host': 'devbox', 'ws_id': 'w1',
            'ws_name': 'quiet', 'session_name': 'devbox:w1', 'tab_id': 1, 'tab_idx': 0,
            'title': 't1', 'panes_count': 1, 'is_active': False,
            'notify_suppress': True, 'has_alert': False, 'agent_statuses': [],
        }
        sess = _sample_session(ws_name='quiet', tabs=[tab])
        self.assertTrue(sess['all_muted'])
        row = kmux_render._render_tree_row(sess, False, 74)
        self.assertIn(kmux_tree.ICON_MUTED, _strip_ansi(row))
        self.assertEqual(kmux_render.vis_len(row), 74)

    def test_render_tabs_tui_surfaces_alert_agent_mute_and_vcs_badges(self) -> None:
        st = kmux_tree.TuiState([], None, start_in_tree=True)
        st.view = 'tabs'
        st.tabs_items = [
            {
                'seq': 1, 'os_wid': 1, 'win_num': 1, 'in_current_win': True,
                'tab_id': 10, 'session_name': 'devbox:w1', 'host': 'devbox',
                'host_disp': 'devbox', 'ws_name': 'dev', 'color': 'blue',
                'pin_icon': '', 'pin_badge': '', 'label': 'alpha', 'title': 'alpha',
                'is_active': False, 'agent_status': 'done', 'has_alert': True,
                'tab_badge': '\uf0e52',
            },
            {
                'seq': 2, 'os_wid': 1, 'win_num': 1, 'in_current_win': True,
                'tab_id': 11, 'session_name': 'devbox:w1', 'host': 'devbox',
                'host_disp': 'devbox', 'ws_name': 'dev', 'color': 'blue',
                'pin_icon': '\U000f00ed', 'pin_badge': 'now', 'label': 'cal-tui',
                'title': 'cal-tui', 'is_active': False, 'has_alert': True,
            },
            {
                'seq': 3, 'os_wid': 1, 'win_num': 1, 'in_current_win': True,
                'tab_id': 12, 'session_name': 'devbox:w1', 'host': 'devbox',
                'host_disp': 'devbox', 'ws_name': 'dev', 'color': 'blue',
                'pin_icon': '', 'pin_badge': '', 'label': 'muted-work', 'title': 'muted-work',
                'is_active': False, 'notify_suppress': True, 'has_alert': True,
            },
        ]
        for cols in (34, 78):
            frame = kmux_render.render_tabs_tui(st, cols, 16)
            plain = _strip_ansi(frame)
            self.assertIn('alpha', plain)
            self.assertIn('muted-work', plain)
            box_lines = [ln for ln in plain.split('\r\n') if '│' in ln]
            self.assertTrue(box_lines)
            widths = {kmux_render.vis_len(ln.strip()) for ln in box_lines}
            self.assertEqual(len(widths), 1, (cols, widths))
            if cols >= 70:
                self.assertIn('cal-tui', plain)
                self.assertIn('\u2714', plain)
                self.assertIn('\uf0e52', plain)
                self.assertIn('now', plain)
                self.assertIn(kmux_tree.ICON_BELL, plain)
                self.assertIn(kmux_tree.ICON_MUTED, plain)
                # Muted tab must be dimmed in FG_OVERLAY0 and NOT yellow
                muted_line = next(ln for ln in frame.split('\r\n') if 'muted-work' in ln)
                self.assertIn(kmux_render.FG_OVERLAY0, muted_line)
                self.assertNotIn(kmux_render.FG_YELLOW, muted_line)
                # Alerting tab must be highlighted in FG_YELLOW
                alert_line = next(ln for ln in frame.split('\r\n') if 'alpha' in ln)
                self.assertIn(kmux_render.FG_YELLOW, alert_line)
            else:
                self.assertIn('cal-tu', plain)

    def test_session_rollup_aggregates_vcs_custom_and_pinned_badges(self) -> None:
        base_tab = {
            'kind': 'tab', 'parent_key': 'open:1:devbox:w1', 'attached_here': True,
            'is_shpool': True, 'os_wid': 1, 'host': 'devbox', 'ws_id': 'w1',
            'ws_name': 'dev', 'session_name': 'devbox:w1', 'panes_count': 1,
            'is_active': False, 'notify_suppress': False, 'notify_priority': '',
            'has_alert': False, 'has_bell': False, 'agent_statuses': [],
            'pin_icon': '', 'pin_badge': '', 'tab_badge': '',
        }
        tabs = [
            dict(base_tab, tab_id=1, tab_idx=0, title='repo-a', agent_statuses=['running'], tab_badge='\uf0e52 \uf4271'),
            dict(base_tab, tab_id=2, tab_idx=1, title='repo-b', agent_statuses=['running', 'done'], tab_badge='\uf0e53 CI!'),
            dict(base_tab, tab_id=3, tab_idx=2, title='mail', pin_icon='\U000f01ee', pin_badge='3'),
            dict(base_tab, tab_id=4, tab_idx=3, title='mail-2', pin_icon='\U000f01ee', pin_badge='2'),
            dict(base_tab, tab_id=5, tab_idx=4, title='cal', pin_icon='\U000f00ed', pin_badge='now', has_alert=True),
            dict(base_tab, tab_id=6, tab_idx=5, title='bugs', pin_icon='\uf188', pin_badge='4'),
            # Muted and notify_priority='none' tabs must be excluded from aggregated counts.
            dict(
                base_tab, tab_id=7, tab_idx=6, title='muted',
                notify_suppress=True, agent_statuses=['error'],
                tab_badge='\uf0e59 \uf4278 SKIP', pin_icon='\uf0c3', pin_badge='7',
            ),
            dict(
                base_tab, tab_id=8, tab_idx=7, title='quiet',
                notify_priority='none', tab_badge='\uf0e54', pin_icon='\ue729', pin_badge='6',
            ),
        ]
        sess = _sample_session(ws_name='dev', tabs=tabs)
        self.assertEqual(sess['agent_counts'], {'running': 2, 'done': 1, 'needs_input': 0, 'error': 0})
        self.assertEqual(sess['vcs_counts'], {'unresolved': 5, 'submit': 1})
        self.assertEqual(sess['other_tab_badges'], ['CI!'])
        # Urgent pin ('now') comes first; duplicate mail icon numeric counts sum to 5.
        self.assertEqual(
            sess['pin_badges'],
            [('\U000f00ed', 'now'), ('\U000f01ee', '5'), ('\uf188', '4')],
        )

        wide_row = kmux_render._render_tree_row(sess, False, 74)
        wide_plain = _strip_ansi(wide_row)
        self.assertEqual(kmux_render.vis_len(wide_row), 74)
        for token in ('\u27262', '\u2714', '\uf0e55', '\uf4271', 'CI!', '\U000f00ednow', '\U000f01ee5', '\uf1884'):
            self.assertIn(token, wide_plain)
        # Excluded muted/none badges must not appear.
        self.assertNotIn('SKIP', wide_plain)
        self.assertNotIn('\uf0c3', wide_plain)
        self.assertNotIn('\ue729', wide_plain)
        # Urgent pin must appear before regular pins in priority order.
        self.assertLess(wide_plain.index('\U000f00ednow'), wide_plain.index('\U000f01ee5'))

        # Narrow rows progressively drop tail badges instead of dropping all indicators at once.
        narrow_row = kmux_render._render_tree_row(sess, False, 36)
        narrow_plain = _strip_ansi(narrow_row)
        self.assertEqual(kmux_render.vis_len(narrow_row), 36)
        self.assertIn('\u27262', narrow_plain)
        self.assertIn('\uf0e55', narrow_plain)
        self.assertNotIn('\uf1884', narrow_plain)

        for inner_w in (26, 36, 44, 74):
            for sel in (False, True):
                r = kmux_render._render_tree_row(sess, sel, inner_w)
                self.assertEqual(kmux_render.vis_len(r), inner_w, (inner_w, sel, _strip_ansi(r)))

    def test_tall_popup_displays_more_than_18_tree_and_10_finder_rows(self) -> None:
        tabs = [
            {
                'kind': 'tab', 'parent_key': 'open:1:devbox:w1', 'attached_here': True,
                'is_shpool': True, 'os_wid': 1, 'host': 'devbox', 'ws_id': 'w1',
                'ws_name': 'dev', 'session_name': 'devbox:w1', 'tab_id': i + 1, 'tab_idx': i,
                'title': f'tab-{i + 1:02d}', 'panes_count': 1, 'is_active': (i == 0),
                'notify_suppress': False, 'notify_priority': '', 'has_alert': False,
                'has_bell': False, 'agent_statuses': [], 'pin_icon': '', 'pin_badge': '', 'tab_badge': '',
            }
            for i in range(28)
        ]
        sess = _sample_session(ws_name='dev', tabs=tabs)
        st = kmux_tree.TuiState([], None, start_in_tree=True)
        st.host_groups = [{'host': 'devbox', 'os_id': 'linux', 'sessions': [sess]}]
        st.expanded_sessions.add(sess['session_key'])
        tree_plain = _strip_ansi(kmux_render.render_tui(st, 82, 40))
        self.assertIn('tab-01', tree_plain)
        self.assertIn('tab-28', tree_plain)

        st_tabs = kmux_tree.TuiState([], None, start_in_tree=True)
        st_tabs.view = 'tabs'
        st_tabs.tabs_items = [
            {
                'seq': i + 1, 'os_wid': 1, 'win_num': 1, 'in_current_win': True,
                'tab_id': i + 1, 'session_name': 'devbox:w1', 'host': 'devbox',
                'host_disp': 'devbox', 'ws_name': 'dev', 'color': 'blue',
                'pin_icon': '', 'pin_badge': '', 'label': f'find-{i + 1:02d}',
                'title': f'find-{i + 1:02d}', 'is_active': (i == 0),
            }
            for i in range(22)
        ]
        tabs_plain = _strip_ansi(kmux_render.render_tabs_tui(st_tabs, 76, 28))
        self.assertIn('find-01', tabs_plain)
        self.assertIn('find-22', tabs_plain)


class TestExpandAllButtonAndMouse(unittest.TestCase):
    def setUp(self) -> None:
        kmux_tree.clear_ui_state()

    def tearDown(self) -> None:
        kmux_tree.clear_ui_state()

    def _make_multi_session_groups(self) -> list[dict[str, Any]]:
        def _tabs(host: str, ws_id: str, ws_name: str, os_wid: int | None, titles: list[str], attached: bool = True) -> list[dict[str, Any]]:
            sname = f'{host}:{ws_id}'
            skey = f'open:{os_wid}:{sname}' if attached else f'avail:{host}:{ws_id}'
            return [
                {
                    'kind': 'tab', 'parent_key': skey, 'attached_here': attached,
                    'snapshot_verified': True, 'is_shpool': True, 'os_wid': os_wid,
                    'host': host, 'ws_id': ws_id, 'ws_name': ws_name, 'session_name': sname,
                    'tab_id': (os_wid or 0) * 100 + idx + 1, 'tab_idx': idx,
                    'title': t, 'raw_title': t, 'cwd': f'~/{t}', 'panes_count': 1,
                    'is_active': (idx == 0), 'pin_icon': '', 'pin_badge': '', 'tab_badge': '',
                    'agent_icons': '', 'agent_statuses': [], 'has_bell': False, 'has_alert': False,
                    'notify_suppress': False, 'notify_priority': '', 'is_zoomed': False,
                }
                for idx, t in enumerate(titles)
            ]

        s1 = _sample_session(
            host='devbox', ws_id='w1', ws_name='alpha', os_wid=1, win_num=1,
            tabs=_tabs('devbox', 'w1', 'alpha', 1, ['a-tab-1', 'a-tab-2']),
        )
        s2 = _sample_session(
            host='devbox', ws_id='w2', ws_name='beta', os_wid=1, win_num=1, is_active=False, is_focused=False,
            tabs=_tabs('devbox', 'w2', 'beta', 1, ['b-tab-1', 'b-tab-2', 'b-tab-3']),
        )
        s3 = _sample_session(
            host='devbox', ws_id='w3', ws_name='empty', os_wid=1, win_num=1, is_active=False, is_focused=False,
            tabs=[],
        )
        s4 = _sample_session(
            host='buildbox', ws_id='w4', ws_name='detached-ws', attached_here=False, os_wid=None, win_num=0,
            is_active=False, is_focused=False,
            tabs=_tabs('buildbox', 'w4', 'detached-ws', None, ['d-tab-1'], attached=False),
        )
        return [
            {'host': 'devbox', 'os_icon': '', 'sessions': [s1, s2, s3]},
            {'host': 'buildbox', 'os_icon': '', 'sessions': [s4]},
        ]

    def test_sgr_mouse_decoder(self) -> None:
        dec = tui_term.IncrementalKeyDecoder()
        # Left press, release (ignored), motion drag (ignored), vertical wheel, horizontal wheel (ignored)
        self.assertEqual(dec.feed(b'\x1b[<0;65;5M'), ['MOUSE_PRESS:0:65:5'])
        self.assertEqual(dec.feed(b'\x1b[<0;65;5m'), [])
        self.assertEqual(dec.feed(b'\x1b[<32;65;5M'), [])
        self.assertEqual(dec.feed(b'\x1b[<64;10;12M\x1b[<65;10;12M'), ['MOUSE_WHEEL_UP', 'MOUSE_WHEEL_DOWN'])
        self.assertEqual(dec.feed(b'\x1b[<66;10;12M\x1b[<67;10;12M'), [])
        # Split across two read() chunks
        self.assertEqual(dec.feed(b'\x1b[<0;7'), [])
        self.assertEqual(dec.feed(b'2;4M'), ['MOUSE_PRESS:0:72:4'])

    def test_toggle_expand_all_partial_and_selection_anchor(self) -> None:
        st = kmux_tree.TuiState([], None, start_in_tree=True)
        st.host_groups = self._make_multi_session_groups()

        # Select session 'beta' (after 'alpha') before expanding
        items0 = st.filtered_tree()
        beta_idx = next(i for i, it in enumerate(items0) if it.get('kind') == 'session' and it.get('ws_name') == 'beta')
        st.tree_idx = beta_idx

        # Partially expand only 'alpha': toggle_expand_all must expand ALL remaining sessions, not collapse alpha!
        alpha_key = 'open:1:devbox:w1'
        st.expanded_sessions.add(alpha_key)
        self.assertFalse(st.all_sessions_expanded())

        # Re-anchor on beta after manual alpha expansion
        items1 = st.filtered_tree()
        st.tree_idx = next(i for i, it in enumerate(items1) if it.get('kind') == 'session' and it.get('ws_name') == 'beta')
        self.assertTrue(st.toggle_expand_all())
        self.assertTrue(st.all_sessions_expanded())
        self.assertEqual(
            st.expanded_sessions,
            {'open:1:devbox:w1', 'open:1:devbox:w2', 'avail:buildbox:w4'},
        )
        # Selection stays anchored on 'beta'
        items2 = st.filtered_tree()
        self.assertEqual(items2[st.tree_idx].get('ws_name'), 'beta')

        # Select nested tab 'b-tab-2' then collapse all -> selection lands back on parent 'beta'
        st.tree_idx = next(i for i, it in enumerate(items2) if it.get('kind') == 'tab' and it.get('title') == 'b-tab-2')
        self.assertFalse(st.toggle_expand_all())
        self.assertFalse(st.all_sessions_expanded())
        self.assertEqual(st.expanded_sessions, set())
        items3 = st.filtered_tree()
        self.assertEqual(items3[st.tree_idx].get('kind'), 'session')
        self.assertEqual(items3[st.tree_idx].get('ws_name'), 'beta')

        # In 'by window' mode, only attached open sessions are considered expandable
        st.group_by = 'window'
        self.assertTrue(st.toggle_expand_all())
        self.assertEqual(st.expanded_sessions, {'open:1:devbox:w1', 'open:1:devbox:w2'})
        self.assertTrue(st.all_sessions_expanded())

    def test_header_button_rendering_and_exact_hitboxes(self) -> None:
        st = kmux_tree.TuiState([], None, start_in_tree=True)
        st.host_groups = self._make_multi_session_groups()

        for group_by in ('host', 'window'):
            st.group_by = group_by
            for syncing in (False, True):
                st.remote_syncing = syncing
                for show_flt in (False, True):
                    st.mode = 'filter' if show_flt else 'normal'
                    for expanded in (False, True):
                        st.expanded_sessions.clear()
                        if expanded:
                            st.toggle_expand_all()
                        for cols in (34, 50, 76, 82):
                            frame = kmux_render.render_tui(st, cols, 30)
                            plain = _strip_ansi(frame)
                            screen_lines = plain.split('\r\n')
                            self.assertIn('expand_all', st.ui_buttons)
                            btn_row, c_start, c_end = st.ui_buttons['expand_all']
                            # 1-based terminal row -> 0-based index into screen_lines
                            hdr_line = screen_lines[btn_row - 1]
                            self.assertLessEqual(kmux_render.vis_len(hdr_line), cols, (cols, group_by, syncing, hdr_line))
                            btn_slice = hdr_line[c_start - 1 : c_end]
                            if cols >= 76:
                                expected = ' Tab ▴ Collapse all ' if expanded else ' Tab ▾ Expand all '
                                self.assertEqual(btn_slice, expected, (cols, group_by, syncing, hdr_line))
                            else:
                                self.assertIn('▴' if expanded else '▾', btn_slice)
                                self.assertIn('all', btn_slice.lower())

        # No expandable sessions -> no dead expand_all button
        st_empty = kmux_tree.TuiState([], None, start_in_tree=True)
        st_empty.host_groups = [{'host': 'devbox', 'os_icon': '', 'sessions': [_sample_session(tabs=[])]}]
        kmux_render.render_tui(st_empty, 82, 24)
        self.assertNotIn('expand_all', st_empty.ui_buttons)

    def test_controller_mouse_click_button_chevron_wheel_and_tab_key(self) -> None:
        with mock.patch.object(kmux, 'discover_ssh_hosts', return_value=[]):
            ctrl = kmux._TuiController()
        st = ctrl.st
        st.host_groups = self._make_multi_session_groups()
        try:
            # Render to populate exact button and row hitboxes (select session row to also verify footer hint)
            st.tree_idx = 1
            frame0 = _strip_ansi(kmux_render.render_tui(st, 82, 32))
            self.assertIn('Tab ▾ Expand all', frame0)
            self.assertIn('Tab all', '\n'.join(frame0.split('\r\n')[-2:]))
            self.assertNotIn('a-tab-1', frame0)
            self.assertNotIn('b-tab-1', frame0)

            # Click outside buttons (gap between buttons & left of Search button) -> no expand, stays in tree
            btn_row, c_start, c_end = st.ui_buttons['expand_all']
            s_row, s_start, _s_end = st.ui_buttons['search_tabs']
            self.assertEqual(s_row, btn_row)
            ctrl.handle_event(f'MOUSE_PRESS:0:{c_start - 1}:{btn_row}')
            ctrl.handle_event(f'MOUSE_PRESS:0:{s_start - 2}:{btn_row}')
            self.assertEqual(st.view, 'tree')
            self.assertEqual(st.expanded_sessions, set())

            # Click directly on the Expand all button -> all sessions expand into tabs!
            ctrl.handle_event(f'MOUSE_PRESS:0:{(c_start + c_end) // 2}:{btn_row}')
            self.assertTrue(st.all_sessions_expanded())
            frame1 = _strip_ansi(kmux_render.render_tui(st, 82, 32))
            self.assertIn('Tab ▴ Collapse all', frame1)
            self.assertIn('a-tab-1', frame1)
            self.assertIn('b-tab-3', frame1)
            self.assertIn('d-tab-1', frame1)

            # Click Collapse all button -> collapses all sessions back
            btn_row2, c_start2, c_end2 = st.ui_buttons['expand_all']
            ctrl.handle_event(f'MOUSE_PRESS:0:{c_start2}:{btn_row2}')
            self.assertFalse(st.all_sessions_expanded())
            self.assertEqual(st.expanded_sessions, set())

            # Click session chevron -> toggles only that single session
            kmux_render.render_tui(st, 82, 32)
            items = st.filtered_tree()
            alpha_idx = next(i for i, it in enumerate(items) if it.get('kind') == 'session' and it.get('ws_name') == 'alpha')
            alpha_row = next(r for r, idx in st.ui_row_map.items() if idx == alpha_idx)
            chev_col = (st.ui_chevron_cols[0] + st.ui_chevron_cols[1]) // 2
            ctrl.handle_event(f'MOUSE_PRESS:0:{chev_col}:{alpha_row}')
            self.assertEqual(st.expanded_sessions, {'open:1:devbox:w1'})
            self.assertEqual(st.tree_idx, alpha_idx)

            # Pressing TAB while partially expanded expands ALL sessions; SHIFT_TAB collapses all
            ctrl.handle_event('TAB')
            self.assertTrue(st.all_sessions_expanded())
            ctrl.handle_event('SHIFT_TAB')
            self.assertEqual(st.expanded_sessions, set())

            # Mouse wheel moves selection down/up
            st.tree_idx = 0
            ctrl.handle_event('MOUSE_WHEEL_DOWN')
            self.assertEqual(st.tree_idx, 1)
            ctrl.handle_event('MOUSE_WHEEL_UP')
            self.assertEqual(st.tree_idx, 0)

            # Clicking Expand all button works even while in filter mode (without mutating filter text)
            st.mode = 'filter'
            st.tree_filter = 'devbox'
            kmux_render.render_tui(st, 82, 32)
            frow, fcs, fce = st.ui_buttons['expand_all']
            ctrl.handle_event(f'MOUSE_PRESS:0:{(fcs + fce) // 2}:{frow}')
            self.assertEqual(st.tree_filter, 'devbox')
            self.assertTrue(st.all_sessions_expanded())
        finally:
            ctrl.wake.close()

    def test_auto_focus_current_session_and_tab_on_expand(self) -> None:
        """Cmd+S lands on the focused session; Tab expands and lands on its active tab; Tab again snaps back."""
        def _make_tabs(host: str, ws_id: str, ws_name: str, os_wid: int, active_idx: int | None) -> list[dict[str, Any]]:
            sname = f'{host}:{ws_id}'
            skey = f'open:{os_wid}:{sname}'
            return [
                {
                    'kind': 'tab', 'parent_key': skey, 'attached_here': True,
                    'snapshot_verified': True, 'is_shpool': True, 'os_wid': os_wid,
                    'host': host, 'ws_id': ws_id, 'ws_name': ws_name, 'session_name': sname,
                    'tab_id': os_wid * 100 + i + 1, 'tab_idx': i,
                    'title': f'{ws_name}-t{i}', 'raw_title': f'{ws_name}-t{i}',
                    'cwd': f'~/{ws_name}', 'panes_count': 1,
                    'is_active': (active_idx == i), 'pin_icon': '', 'pin_badge': '',
                    'tab_badge': '', 'agent_icons': '', 'agent_statuses': [],
                    'has_bell': False, 'has_alert': False,
                    'notify_suppress': False, 'notify_priority': '', 'is_zoomed': False,
                }
                for i in range(3)
            ]

        s_first = _sample_session(
            host='alpha-host', ws_id='w1', ws_name='first', os_wid=1, win_num=1,
            is_active=False, is_focused=False,
            tabs=_make_tabs('alpha-host', 'w1', 'first', 1, active_idx=None),
        )
        s_curr = _sample_session(
            host='beta-host', ws_id='w2', ws_name='current-ws', os_wid=2, win_num=2,
            is_active=True, is_focused=True,
            tabs=_make_tabs('beta-host', 'w2', 'current-ws', 2, active_idx=2),
        )
        s_inactive = _sample_session(
            host='beta-host', ws_id='w3', ws_name='other-ws', os_wid=2, win_num=2,
            is_active=False, is_focused=False,
            tabs=_make_tabs('beta-host', 'w3', 'other-ws', 2, active_idx=None),
        )
        groups = [
            {'host': 'alpha-host', 'os_icon': '', 'sessions': [s_first]},
            {'host': 'beta-host', 'os_icon': '', 'sessions': [s_curr, s_inactive]},
        ]

        with mock.patch.object(kmux, 'discover_ssh_hosts', return_value=[]):
            ctrl = kmux._TuiController()
        try:
            with mock.patch.object(kmux, 'query_host_tree', return_value=(groups, None, '')):
                ctrl.refresh_tree(select_active=True)

            # 1. Popup open automatically focuses 'current-ws' (NOT 'first'!)
            flat0 = ctrl.st.filtered_tree()
            self.assertEqual(flat0[ctrl.st.tree_idx].get('kind'), 'session')
            self.assertEqual(flat0[ctrl.st.tree_idx].get('ws_name'), 'current-ws')

            # 2. Pressing Tab expands all sessions and lands directly on active tab 'current-ws-t2'
            ctrl.handle_event('TAB')
            flat1 = ctrl.st.filtered_tree()
            self.assertEqual(flat1[ctrl.st.tree_idx].get('kind'), 'tab')
            self.assertEqual(flat1[ctrl.st.tree_idx].get('title'), 'current-ws-t2')
            self.assertTrue(flat1[ctrl.st.tree_idx].get('is_active'))

            # 3. Pressing Tab again collapses and snaps cleanly back to parent 'current-ws'
            ctrl.handle_event('TAB')
            flat2 = ctrl.st.filtered_tree()
            self.assertEqual(flat2[ctrl.st.tree_idx].get('kind'), 'session')
            self.assertEqual(flat2[ctrl.st.tree_idx].get('ws_name'), 'current-ws')

            # 4. When cursor is on a host header, Tab expands and jumps to the globally focused active tab
            ctrl.st.tree_idx = 0
            self.assertEqual(flat2[0].get('kind'), 'host_header')
            ctrl.handle_event('TAB')
            flat3 = ctrl.st.filtered_tree()
            self.assertEqual(flat3[ctrl.st.tree_idx].get('kind'), 'tab')
            self.assertEqual(flat3[ctrl.st.tree_idx].get('title'), 'current-ws-t2')

            # Collapse, manually select inactive 'other-ws', press Tab -> stays anchored on 'other-ws'
            ctrl.handle_event('TAB')
            flat4 = ctrl.st.filtered_tree()
            other_idx = next(i for i, it in enumerate(flat4) if it.get('ws_name') == 'other-ws')
            ctrl.st.tree_idx = other_idx
            ctrl.handle_event('TAB')
            flat5 = ctrl.st.filtered_tree()
            self.assertEqual(flat5[ctrl.st.tree_idx].get('kind'), 'session')
            self.assertEqual(flat5[ctrl.st.tree_idx].get('ws_name'), 'other-ws')

            # 5. Pressing 'l' (or RIGHT) on focused session expands it & jumps straight to active tab 'current-ws-t2';
            #    pressing 'h' collapses it and returns to parent 'current-ws'
            ctrl.handle_event('TAB')  # collapse all
            flat6 = ctrl.st.filtered_tree()
            curr_idx = next(i for i, it in enumerate(flat6) if it.get('ws_name') == 'current-ws')
            ctrl.st.tree_idx = curr_idx
            ctrl.handle_event('CHAR:l')
            flat7 = ctrl.st.filtered_tree()
            self.assertEqual(flat7[ctrl.st.tree_idx].get('kind'), 'tab')
            self.assertEqual(flat7[ctrl.st.tree_idx].get('title'), 'current-ws-t2')
            ctrl.handle_event('CHAR:h')
            flat8 = ctrl.st.filtered_tree()
            self.assertEqual(flat8[ctrl.st.tree_idx].get('kind'), 'session')
            self.assertEqual(flat8[ctrl.st.tree_idx].get('ws_name'), 'current-ws')

            # 6. Pressing 'l' on an inactive session (no is_active tab) expands and steps onto its first tab
            other_idx2 = next(i for i, it in enumerate(flat8) if it.get('ws_name') == 'other-ws')
            ctrl.st.tree_idx = other_idx2
            ctrl.handle_event('RIGHT')
            flat9 = ctrl.st.filtered_tree()
            self.assertEqual(flat9[ctrl.st.tree_idx].get('kind'), 'tab')
            self.assertEqual(flat9[ctrl.st.tree_idx].get('title'), 'other-ws-t0')
        finally:
            ctrl.wake.close()

    def test_query_host_tree_falls_back_to_is_active_when_panel_steals_focus(self) -> None:
        """When floating panel steals macOS focus (all is_focused=False), active OS window is still focused."""
        ssh1 = ['/usr/bin/python3', remote_context._SSH_SCRIPT_REALPATH, '--session=kmux_w1_p1', '--ws-id=w1', 'devbox']
        ssh2 = ['/usr/bin/python3', remote_context._SSH_SCRIPT_REALPATH, '--session=kmux_w2_p1', '--ws-id=w2', 'devbox']
        ls_payload = [
            {
                'id': 1, 'is_focused': False, 'is_active': False,
                'tabs': [{
                    'id': 10, 'is_active': True, 'title': 't1',
                    'windows': [{'id': 100, 'is_active': True, 'cmdline': ssh1, 'user_vars': {'shpool_ws_id': 'w1', 'shpool_ws_name': 'one', 'shpool_session': 'kmux_w1_p1'}}],
                }],
            },
            {
                'id': 2, 'is_focused': False, 'is_active': True,
                'tabs': [{
                    'id': 20, 'is_active': True, 'title': 't2',
                    'windows': [{'id': 200, 'is_active': True, 'cmdline': ssh2, 'user_vars': {'shpool_ws_id': 'w2', 'shpool_ws_name': 'two', 'shpool_session': 'kmux_w2_p1'}}],
                }],
            },
        ]
        fake_ls = mock.Mock(returncode=0, stdout=json.dumps(ls_payload), stderr='')
        with mock.patch.object(kmux_tree.subprocess, 'run', return_value=fake_ls), \
             mock.patch.object(kmux_tree.shpool_mux, 'list_workspaces', return_value=([], None)):
            groups, err, _ = kmux_tree.query_host_tree(current_os_wid=None)
        self.assertIsNone(err)
        by_name = {s['ws_name']: s for s in groups[0]['sessions']}
        self.assertFalse(by_name['one']['is_focused'])
        self.assertTrue(by_name['two']['is_focused'])

    def test_panel_proto_writes_visible_flag_before_sigusr1(self) -> None:
        """Persistent panel show must write visible_flag BEFORE sending SIGUSR1 so kmux reads current os_wid."""
        with tempfile.TemporaryDirectory() as td:
            vis_flag = os.path.join(td, 'vis.flag')
            seen_on_kill: list[str] = []

            def _fake_kill(_pid: int, _sig: int) -> None:
                if os.path.exists(vis_flag):
                    with open(vis_flag, encoding='utf-8') as f:
                        seen_on_kill.append(f.read().strip())
                else:
                    seen_on_kill.append('<MISSING>')

            with mock.patch.object(panel_proto.os, 'kill', side_effect=_fake_kill), \
                 mock.patch.object(panel_proto, 'send_panel_rc', return_value={'ok': True}), \
                 mock.patch.object(panel_proto, 'start_focus_watcher'):
                ok = panel_proto._toggle_or_show_existing_panel(
                    mock.Mock(),
                    panel_pid=12345,
                    rc_sock=os.path.join(td, 'rc.sock'),
                    visible_flag=vis_flag,
                    vis_token='2',
                    placement={'edge': 'none', 'margin_left': 10, 'margin_top': 10},
                    panel_lines=30,
                    panel_cols=80,
                    os_wid=2,
                    watcher_attr='_sp_focus_timer_id',
                    handle_opened_token=True,
                )
            self.assertTrue(ok)
            self.assertEqual(seen_on_kill, ['2'])

    def test_sticky_panel_view_persists_across_reopen_and_restart(self) -> None:
        """Expanded sessions & group_by stay sticky across reload_for_wake and controller restarts."""
        def _tabs(host: str, ws_id: str, ws_name: str, active_idx: int | None) -> list[dict[str, Any]]:
            sname = f'{host}:{ws_id}'
            skey = f'open:1:{sname}'
            return [
                {
                    'kind': 'tab', 'parent_key': skey, 'attached_here': True,
                    'snapshot_verified': True, 'is_shpool': True, 'os_wid': 1,
                    'host': host, 'ws_id': ws_id, 'ws_name': ws_name, 'session_name': sname,
                    'tab_id': 100 + i, 'tab_idx': i,
                    'title': f'{ws_name}-t{i}', 'raw_title': f'{ws_name}-t{i}',
                    'cwd': f'~/{ws_name}', 'panes_count': 1,
                    'is_active': (active_idx == i), 'pin_icon': '', 'pin_badge': '',
                    'tab_badge': '', 'agent_icons': '', 'agent_statuses': [],
                    'has_bell': False, 'has_alert': False,
                    'notify_suppress': False, 'notify_priority': '', 'is_zoomed': False,
                }
                for i in range(3)
            ]

        s_curr = _sample_session(
            host='devbox', ws_id='w1', ws_name='dev', os_wid=1, win_num=1,
            is_active=True, is_focused=True,
            tabs=_tabs('devbox', 'w1', 'dev', active_idx=1),
        )
        groups = [{'host': 'devbox', 'os_icon': '', 'sessions': [s_curr]}]

        with mock.patch.object(kmux, 'discover_ssh_hosts', return_value=[]):
            ctrl1 = kmux._TuiController()
        try:
            with mock.patch.object(kmux, 'query_host_tree', return_value=(groups, None, '')):
                ctrl1.refresh_tree(select_active=True)
                # Expand 'dev' via 'l' and toggle group_by to 'window'
                ctrl1.handle_event('CHAR:l')
                ctrl1.handle_event('CHAR:v')
                self.assertIn('open:1:devbox:w1', ctrl1.st.expanded_sessions)
                self.assertEqual(ctrl1.st.group_by, 'window')

                # Simulate popup reopen (reload_for_wake): expanded state & group_by MUST persist,
                # and cursor must land directly on active tab 'dev-t1' inside the sticky-expanded session!
                with mock.patch.object(ctrl1, 'start_remote_tree_sync'):
                    ctrl1.reload_for_wake()
                self.assertIn('open:1:devbox:w1', ctrl1.st.expanded_sessions)
                self.assertEqual(ctrl1.st.group_by, 'window')
                flat1 = ctrl1.st.filtered_tree()
                self.assertEqual(flat1[ctrl1.st.tree_idx].get('kind'), 'tab')
                self.assertEqual(flat1[ctrl1.st.tree_idx].get('title'), 'dev-t1')
        finally:
            ctrl1.wake.close()

        # Brand-new controller (simulating panel recycle / Kitty restart) restores persisted UI state!
        with mock.patch.object(kmux, 'discover_ssh_hosts', return_value=[]):
            ctrl2 = kmux._TuiController()
        try:
            self.assertIn('open:1:devbox:w1', ctrl2.st.expanded_sessions)
            self.assertEqual(ctrl2.st.group_by, 'window')
            with mock.patch.object(kmux, 'query_host_tree', return_value=(groups, None, '')):
                ctrl2.refresh_tree(select_active=True)
            flat2 = ctrl2.st.filtered_tree()
            self.assertEqual(flat2[ctrl2.st.tree_idx].get('kind'), 'tab')
            self.assertEqual(flat2[ctrl2.st.tree_idx].get('title'), 'dev-t1')
        finally:
            ctrl2.wake.close()

    def test_search_mode_header_button_and_shortcuts(self) -> None:
        """Clicking header Search button or pressing f/Ctrl+F/Cmd+F enters tabs search mode cleanly."""
        dec = tui_term.IncrementalKeyDecoder()
        self.assertEqual(dec.feed(b'\x1e'), ['TOGGLE_FIND'])

        with mock.patch.object(kmux, 'discover_ssh_hosts', return_value=[]):
            ctrl = kmux._TuiController()
        st = ctrl.st
        st.host_groups = self._make_multi_session_groups()
        try:
            frame = _strip_ansi(kmux_render.render_tui(st, 82, 30))
            self.assertIn('search_tabs', st.ui_buttons)
            self.assertIn('expand_all', st.ui_buttons)
            s_row, s_start, s_end = st.ui_buttons['search_tabs']
            e_row, e_start, _e_end = st.ui_buttons['expand_all']
            self.assertEqual(s_row, e_row)
            self.assertLess(s_end, e_start)  # Search button sits cleanly left of Expand all
            hdr_line = frame.split('\r\n')[s_row - 1]
            self.assertIn('Search', hdr_line[s_start - 1 : s_end])

            # Click the Search button -> enters 'tabs' search view with all attached open tabs
            ctrl.handle_event(f'MOUSE_PRESS:0:{(s_start + s_end) // 2}:{s_row}')
            self.assertEqual(st.view, 'tabs')
            self.assertGreaterEqual(len(st.tabs_items), 5)  # alpha(2) + beta(3); detached excluded
            self.assertTrue(all(t['host'] == 'devbox' for t in st.tabs_items))
            tab_frame = _strip_ansi(kmux_render.render_tui(st, 82, 30))
            self.assertIn('goto tab:', tab_frame)
            self.assertIn('a-tab-1', tab_frame)

            # Pressing TOGGLE_FIND (Cmd+F) while already in tabs search mode dismisses popup
            with mock.patch.object(ctrl, 'dismiss_popup', return_value=True) as m_dis:
                cont = ctrl.handle_event('TOGGLE_FIND')
            self.assertFalse(cont)
            m_dis.assert_called_once_with(opened=False)

            # Keyboard shortcuts 'f', 'CTRL_F', and 'TOGGLE_FIND' from tree view all enter tabs view
            for ev in ('CHAR:f', 'CTRL_F', 'TOGGLE_FIND'):
                st.view = 'tree'
                st.mode = 'normal'
                ctrl.handle_event(ev)
                self.assertEqual(st.view, 'tabs', ev)

            # Clicking Search button while in filter mode also switches cleanly into tabs search mode
            st.view = 'tree'
            st.mode = 'filter'
            st.tree_filter = 'dev'
            kmux_render.render_tui(st, 82, 30)
            fr, fs, fe = st.ui_buttons['search_tabs']
            ctrl.handle_event(f'MOUSE_PRESS:0:{(fs + fe) // 2}:{fr}')
            self.assertEqual(st.view, 'tabs')
            self.assertEqual(st.mode, 'normal')
        finally:
            ctrl.wake.close()

    def test_host_header_attach_all_button_rendering_and_hitbox(self) -> None:
        """Host header shows clickable Attach all (N) button only when attachable sessions exist and host is reachable."""
        s_live = _sample_session(host='devbox', ws_id='w1', ws_name='live', attached_here=True, detached=False)
        s_unatt = _sample_session(
            host='devbox', ws_id='w2', ws_name='idle', attached_here=False, detached=True, os_wid=None, win_num=0,
        )
        s_det_ph = _sample_session(
            host='devbox', ws_id='w3', ws_name='rebooted', attached_here=True, detached=True, os_wid=1, win_num=1,
        )
        s_other_live = _sample_session(host='livebox', ws_id='l1', ws_name='work', attached_here=True, detached=False)
        s_disc_unatt = _sample_session(
            host='offlinebox', ws_id='o1', ws_name='stale', attached_here=False, detached=True, os_wid=None, win_num=0,
        )
        s_conn_unatt = _sample_session(
            host='busybox', ws_id='b1', ws_name='boot', attached_here=False, detached=True, os_wid=None, win_num=0,
        )
        groups = [
            {'host': 'devbox', 'os_icon': '', 'sessions': [s_live, s_unatt, s_det_ph]},
            {'host': 'livebox', 'os_icon': '', 'sessions': [s_other_live]},
            {'host': 'offlinebox', 'os_icon': '', 'disconnected': True, 'sessions': [s_disc_unatt]},
            {'host': 'busybox', 'os_icon': '', 'sessions': [s_conn_unatt]},
        ]
        st = kmux_tree.TuiState([], None, start_in_tree=True)
        st.host_groups = groups
        st.connecting_hosts.add('busybox')

        self.assertEqual(st.attachable_ws_ids_for_host('devbox'), ['w2', 'w3'])
        self.assertEqual(st.attachable_ws_ids_for_host('livebox'), [])

        for cols in (36, 52, 82):
            for warn in ('', 'remote cache stale'):
                st.snapshot_warning = warn
                frame = _strip_ansi(kmux_render.render_tui(st, cols, 30))
                lines = frame.split('\r\n')
                box_lines = [ln for ln in lines if '│' in ln]
                self.assertTrue(box_lines)
                widths = {kmux_render.vis_len(ln.strip()) for ln in box_lines}
                self.assertEqual(len(widths), 1, (cols, warn, widths))

                # Only devbox should have a row button (livebox has 0 attachable, offline/busy are unreachable)
                self.assertEqual(len(st.ui_row_buttons), 1, (cols, warn, st.ui_row_buttons))
                (t_row, btns), = st.ui_row_buttons.items()
                self.assertEqual(len(btns), 1)
                act, c0, c1, payload = btns[0]
                self.assertEqual(act, 'attach_all_host')
                self.assertEqual(payload['host'], 'devbox')
                self.assertEqual(payload['ws_ids'], ['w2', 'w3'])

                # Rendered terminal row at t_row must contain 'devbox' and exact pill text in [c0-1:c1]
                row_txt = lines[t_row - 1]
                self.assertIn('devbox', row_txt)
                btn_slice = row_txt[c0 - 1 : c1]
                self.assertTrue(btn_slice.startswith(' ') and btn_slice.endswith(' '), repr(btn_slice))
                if cols >= 52:
                    self.assertEqual(btn_slice, ' A \u2913 Attach all (2) ')
                else:
                    self.assertEqual(btn_slice, ' A \u2913 Attach all ')

        # Direct host_header row width & narrow degradation check (including ultra-narrow inner_w)
        dev_hdr = next(it for it in st.filtered_tree() if it.get('kind') == 'host_header' and it.get('host') == 'devbox')
        for inner_w in (20, 24, 28, 34, 50, 74):
            for sel in (False, True):
                row_s, rbtns = kmux_render._render_tree_row_with_buttons(dev_hdr, sel, inner_w)
                self.assertEqual(kmux_render.vis_len(row_s), inner_w, (inner_w, sel, _strip_ansi(row_s)))
                if rbtns:
                    _a, x0, x1, _p = rbtns[0]
                    plain_r = _strip_ansi(row_s)
                    self.assertIn('all', plain_r[x0 : x1 + 1].lower(), (inner_w, repr(plain_r[x0 : x1 + 1])))

        # Footer hints on devbox host_header include 'attach all'
        st.snapshot_warning = ''
        st.tree_idx = 0
        frame82 = _strip_ansi(kmux_render.render_tui(st, 82, 30))
        self.assertIn('attach all', frame82)

    def test_host_header_attach_all_mouse_click_and_shortcuts(self) -> None:
        """Clicking Attach all pill or pressing A (or a on host header) attaches all attachable sessions on that host."""
        s_live = _sample_session(host='devbox', ws_id='w1', ws_name='live', attached_here=True, detached=False)
        s_unatt_a = _sample_session(
            host='devbox', ws_id='w2', ws_name='idle-a', attached_here=False, detached=True, os_wid=None, win_num=0,
        )
        s_det_b = _sample_session(
            host='devbox', ws_id='w3', ws_name='idle-b', attached_here=True, detached=True, os_wid=1, win_num=1,
        )
        s_other_live = _sample_session(host='livebox', ws_id='l1', ws_name='work', attached_here=True, detached=False)
        groups = [
            {'host': 'devbox', 'os_icon': '', 'sessions': [s_live, s_unatt_a, s_det_b]},
            {'host': 'livebox', 'os_icon': '', 'sessions': [s_other_live]},
        ]
        with mock.patch.object(kmux, 'discover_ssh_hosts', return_value=[]):
            ctrl = kmux._TuiController()
        st = ctrl.st
        st.host_groups = groups
        try:
            with mock.patch.object(ctrl, '_read_current_os_wid', return_value=7):
                kmux_render.render_tui(st, 82, 30)
                (t_row, btns), = st.ui_row_buttons.items()
                _act, c0, c1, _payload = btns[0]

                # 1. Clicking host name OUTSIDE button only selects host row without launching attach_all
                st.tree_idx = 2
                with mock.patch.object(ctrl, 'start_action') as m_act:
                    ctrl.handle_event(f'MOUSE_PRESS:0:{st.ui_row_cols[0] + 2}:{t_row}')
                self.assertEqual(st.tree_idx, 0)
                m_act.assert_not_called()

                # 2. Clicking INSIDE Attach all button dispatches attach_all_workspaces_in_kitty for ['w2', 'w3']
                called: list[tuple[str, list[str], str]] = []

                def _run_sync(_busy: str, fn: Any, **_kw: Any) -> None:
                    fn()

                def _fake_attach_all(host: str, ws_ids: list[str], target_os_wid: str = 'current') -> tuple[bool, str]:
                    called.append((host, list(ws_ids), target_os_wid))
                    return (True, 'Attached 2 sessions')

                with mock.patch.object(ctrl, 'start_action', side_effect=_run_sync), \
                     mock.patch.object(kmux, 'attach_all_workspaces_in_kitty', side_effect=_fake_attach_all):
                    ctrl.handle_event(f'MOUSE_PRESS:0:{(c0 + c1) // 2}:{t_row}')
                self.assertEqual(called, [('devbox', ['w2', 'w3'], '7')])

                # 3. Clicking Attach all button while in filter mode exits filter mode and attaches all
                called.clear()
                st.mode = 'filter'
                st.tree_filter = 'dev'
                kmux_render.render_tui(st, 82, 30)
                (f_row, f_btns), = st.ui_row_buttons.items()
                _, fc0, fc1, _ = f_btns[0]
                with mock.patch.object(ctrl, 'start_action', side_effect=_run_sync), \
                     mock.patch.object(kmux, 'attach_all_workspaces_in_kitty', side_effect=_fake_attach_all):
                    ctrl.handle_event(f'MOUSE_PRESS:0:{(fc0 + fc1) // 2}:{f_row}')
                self.assertEqual(st.mode, 'normal')
                self.assertEqual(called, [('devbox', ['w2', 'w3'], '7')])

                # 4. Keyboard 'A' works on host_header and child session rows; 'A' on fully-attached host shows info toast
                st.tree_filter = ''
                t_items = st.filtered_tree()
                dev_hdr_idx = next(i for i, it in enumerate(t_items) if it.get('kind') == 'host_header' and it.get('host') == 'devbox')
                dev_sess_idx = next(i for i, it in enumerate(t_items) if it.get('kind') == 'session' and it.get('host') == 'devbox')
                live_hdr_idx = next(i for i, it in enumerate(t_items) if it.get('kind') == 'host_header' and it.get('host') == 'livebox')

                for idx in (dev_hdr_idx, dev_sess_idx):
                    called.clear()
                    st.tree_idx = idx
                    with mock.patch.object(ctrl, 'start_action', side_effect=_run_sync), \
                         mock.patch.object(kmux, 'attach_all_workspaces_in_kitty', side_effect=_fake_attach_all):
                        ctrl.handle_event('CHAR:A')
                    self.assertEqual(called, [('devbox', ['w2', 'w3'], '7')])

                called.clear()
                st.tree_idx = live_hdr_idx
                with mock.patch.object(ctrl, 'start_action', side_effect=_run_sync), \
                     mock.patch.object(kmux, 'attach_all_workspaces_in_kitty', side_effect=_fake_attach_all):
                    ctrl.handle_event('CHAR:A')
                self.assertEqual(called, [])
                self.assertIn('already attached', st.toast)

                # 5. Keyboard 'a' attaches all when on a host_header with attachable sessions, but opens prompt_host elsewhere
                called.clear()
                st.tree_idx = dev_hdr_idx
                with mock.patch.object(ctrl, 'start_action', side_effect=_run_sync), \
                     mock.patch.object(kmux, 'attach_all_workspaces_in_kitty', side_effect=_fake_attach_all):
                    ctrl.handle_event('CHAR:a')
                self.assertEqual(called, [('devbox', ['w2', 'w3'], '7')])
                self.assertEqual(st.mode, 'normal')

                st.tree_idx = live_hdr_idx
                ctrl.handle_event('CHAR:a')
                self.assertEqual(st.mode, 'prompt_host')

                st.mode = 'normal'
                st.tree_idx = dev_sess_idx
                ctrl.handle_event('CHAR:a')
                self.assertEqual(st.mode, 'prompt_host')
        finally:
            ctrl.wake.close()

    def test_attach_all_workspaces_in_kitty_dispatches_each_deduped_id(self) -> None:
        sent: list[list[str]] = []

        def _fake_action(args: list[str]) -> tuple[bool, str]:
            sent.append(list(args))
            return (True, '')

        with mock.patch.object(kmux, '_check_kitty_rc', return_value=(True, '')), \
             mock.patch.object(kmux, '_kitty_action', side_effect=_fake_action):
            ok, msg = kmux.attach_all_workspaces_in_kitty('devbox', ['w2', '', 'w3', 'w2'], target_os_wid='9')
        self.assertTrue(ok)
        self.assertEqual(msg, 'Attached 2 sessions')
        self.assertEqual(sent, [
            ['attach_workspace', 'devbox', 'w2', '9'],
            ['attach_workspace', 'devbox', 'w3', '9'],
        ])

        # Empty input returns clean error without invoking Kitty RC
        with mock.patch.object(kmux, '_check_kitty_rc') as m_rc:
            ok_empty, _ = kmux.attach_all_workspaces_in_kitty('devbox', ['', '  '])
        self.assertFalse(ok_empty)
        m_rc.assert_not_called()

        # Partial failure reports how many succeeded
        outcomes = iter([(True, ''), (False, 'boom')])
        with mock.patch.object(kmux, '_check_kitty_rc', return_value=(True, '')), \
             mock.patch.object(kmux, '_kitty_action', side_effect=lambda _a: next(outcomes)):
            ok_part, msg_part = kmux.attach_all_workspaces_in_kitty('devbox', ['w1', 'w2'])
        self.assertTrue(ok_part)
        self.assertIn('1/2', msg_part)
        self.assertIn('boom', msg_part)

    def test_disconnected_wol_host_enter_and_w_key_wake_with_live_progress_and_expand(self) -> None:
        hosts = [
            kmux_tree.HostEntry(alias='devbox', hostname='devbox.example.com', user='alice', can_wake=False),
            kmux_tree.HostEntry(alias='sleepbox', hostname='sleepbox.local', user='alice', can_wake=True),
        ]
        with mock.patch.object(kmux, 'discover_ssh_hosts', return_value=hosts):
            ctrl = kmux._TuiController()
        st = ctrl.st
        st.remote_ws_cache = {}
        st.remote_fetched_at = {}
        st.host_groups = [{'host': 'devbox', 'os_icon': '', 'sessions': [_sample_session(host='devbox')]}]
        try:
            flat = st.filtered_tree()
            dev_idx = next(i for i, it in enumerate(flat) if it.get('kind') == 'host_header' and it.get('host') == 'devbox')
            sleep_idx = next(i for i, it in enumerate(flat) if it.get('kind') == 'host_header' and it.get('host') == 'sleepbox')

            # Footer shows 'w wake' only for WoL-capable disconnected hosts
            st.tree_idx = dev_idx
            frame_dev = _strip_ansi(kmux_render.render_tui(st, 82, 24))
            self.assertNotIn('w wake', frame_dev)
            ctrl._handle_tree_event('CHAR:w')
            self.assertIn('no Wake-on-LAN', st.toast)

            st.tree_idx = sleep_idx
            frame_sleep = _strip_ansi(kmux_render.render_tui(st, 82, 24))
            self.assertIn('w wake', frame_sleep)

            # 1. Enter on disconnected WoL host calls wake_host_interactive(force=False),
            #    streams live waking progress, and then expands workspaces inline.
            wake_calls: list[tuple[str, bool]] = []
            waking_seen = threading.Event()
            release_wake = threading.Event()
            done_conn = threading.Event()
            remote_rows = [{'id': 'ws1', 'name': 'work', 'tabs_count': 1, 'panes_count': 1, 'attached_panes': 0}]

            def _fake_wake(host: str, *, force: bool = False, on_status: Any = None) -> tuple[bool, bool, str]:
                wake_calls.append((host, force))
                if on_status is not None:
                    on_status('waking', f'Waking {host} via Wake-on-LAN (3s)…')
                waking_seen.set()
                release_wake.wait(timeout=2.0)
                if on_status is not None:
                    on_status('ok', f'{host} is awake (4.2s)')
                return (True, True, f'{host} is awake (4.2s)')

            def _fake_query_tree(**kwargs: Any) -> tuple[list[dict[str, Any]], None, None]:
                r_cache = kwargs.get('remote_ws_by_host') or {}
                groups = [{'host': 'devbox', 'os_icon': '', 'sessions': [_sample_session(host='devbox')]}]
                if r_cache.get('sleepbox'):
                    groups.append({
                        'host': 'sleepbox',
                        'os_icon': '',
                        'sessions': [
                            _sample_session(
                                host='sleepbox',
                                ws_id=r['id'],
                                ws_name=r['name'],
                                attached_here=False,
                                detached=True,
                                os_wid=None,
                                win_num=0,
                                in_current_win=False,
                                is_active=False,
                            )
                            for r in r_cache['sleepbox']
                        ],
                    })
                return (groups, None, None)

            orig_notify = ctrl.notify

            def _notify_enter() -> None:
                orig_notify()
                if 'sleepbox' not in st.connecting_hosts and 'sleepbox' not in st.waking_hosts:
                    done_conn.set()

            ctrl.notify = _notify_enter
            with mock.patch.object(kmux.shpool_mux, 'wake_host_interactive', side_effect=_fake_wake), \
                 mock.patch.object(kmux.shpool_mux, 'list_workspaces', return_value=(remote_rows, None)), \
                 mock.patch.object(kmux, 'query_host_tree', side_effect=_fake_query_tree), \
                 mock.patch.object(kmux_tree, 'save_remote_ws_cache'):
                ctrl._handle_tree_event('ENTER')
                self.assertTrue(waking_seen.wait(timeout=2.0))
                frame_waking = _strip_ansi(kmux_render.render_tui(st, 82, 24))
                self.assertIn('waking (3s)…', frame_waking)
                self.assertIn('⚡', frame_waking)
                # Duplicate Enter/w while waking shows info toast instead of spawning duplicate
                ctrl._handle_tree_event('CHAR:w')
                self.assertIn('Already waking', st.toast)
                release_wake.set()
                self.assertTrue(done_conn.wait(timeout=2.0))

            self.assertEqual(wake_calls, [('sleepbox', False)])
            self.assertEqual(st.remote_ws_cache.get('sleepbox'), remote_rows)
            after_flat = st.filtered_tree()
            self.assertEqual(after_flat[st.tree_idx]['kind'], 'session')
            self.assertEqual(after_flat[st.tree_idx]['host'], 'sleepbox')

            # 2. Explicit 'w' key sends force=True and fails fast without calling list_workspaces on WoL timeout
            st.remote_ws_cache.pop('sleepbox', None)
            st.remote_fetched_at.pop('sleepbox', None)
            st.host_groups = [{'host': 'devbox', 'os_icon': '', 'sessions': [_sample_session(host='devbox')]}]
            flat2 = st.filtered_tree()
            st.tree_idx = next(i for i, it in enumerate(flat2) if it.get('kind') == 'host_header' and it.get('host') == 'sleepbox')
            done_timeout = threading.Event()
            wake_calls.clear()

            def _notify_timeout() -> None:
                orig_notify()
                if 'sleepbox' not in st.connecting_hosts and 'sleepbox' not in st.waking_hosts:
                    done_timeout.set()

            ctrl.notify = _notify_timeout
            with mock.patch.object(
                kmux.shpool_mux,
                'wake_host_interactive',
                side_effect=lambda h, *, force=False, on_status=None: (
                    wake_calls.append((h, force)),
                    (True, False, f'{h} did not respond within 25s'),
                )[1],
            ), mock.patch.object(kmux.shpool_mux, 'list_workspaces') as m_list:
                ctrl._handle_tree_event('CHAR:w')
                self.assertTrue(done_timeout.wait(timeout=2.0))
                m_list.assert_not_called()

            self.assertEqual(wake_calls, [('sleepbox', True)])
            self.assertIn('did not respond within 25s', st.toast)
            self.assertEqual(st.toast_kind, 'err')
            ctrl.notify = orig_notify
        finally:
            ctrl.wake.close()

    def test_wake_host_interactive_helper_reports_awake_timeout_and_non_wol(self) -> None:
        from kitty_mux import mux as shpool_mux
        from kitty_mux import ssh as shpool_ssh

        with mock.patch.object(shpool_ssh, '_load_wol_config', return_value=None):
            self.assertEqual(shpool_mux.wake_host_interactive('devbox'), (False, True, ''))

        wol_cfg = {
            'mac': '11:22:33:44:55:66',
            'broadcast': '192.168.1.255',
            'ip': '192.168.1.50',
            'mdns': 'sleepbox.local',
            'port': 22,
            'wait_secs': 10.0,
            'auto_wake': False,
        }
        statuses: list[tuple[str, str]] = []

        def _fake_ok(host: str, _ssh: str, *, wol_cfg: Any = None, force: bool = False, quiet: bool = False, on_status: Any = None) -> bool:
            if on_status:
                on_status('waking', f'Waking {host} via Wake-on-LAN (1s)…')
                on_status('ok', f'{host} is awake (1.2s)')
            return True

        with mock.patch.object(shpool_ssh, '_load_wol_config', return_value=wol_cfg), \
             mock.patch.object(shpool_ssh, '_maybe_wake_host', side_effect=_fake_ok):
            res_ok = shpool_mux.wake_host_interactive('sleepbox', force=False, on_status=lambda s, m: statuses.append((s, m)))
        self.assertEqual(res_ok, (True, True, 'sleepbox is awake (1.2s)'))
        self.assertEqual(statuses[0][0], 'waking')
        self.assertEqual(statuses[1][0], 'ok')

        def _fake_timeout(host: str, _ssh: str, *, wol_cfg: Any = None, force: bool = False, quiet: bool = False, on_status: Any = None) -> bool:
            if on_status:
                on_status('waking', f'Waking {host} via Wake-on-LAN (0s)…')
                on_status('disconnected', f'{host} did not respond within 10s')
            return True

        with mock.patch.object(shpool_ssh, '_load_wol_config', return_value=wol_cfg), \
             mock.patch.object(shpool_ssh, '_maybe_wake_host', side_effect=_fake_timeout):
            res_to = shpool_mux.wake_host_interactive('sleepbox', force=True)
        self.assertEqual(res_to, (True, False, 'sleepbox did not respond within 10s'))

        with mock.patch.object(shpool_ssh, '_load_wol_config', return_value=wol_cfg), \
             mock.patch.object(shpool_ssh, '_maybe_wake_host', return_value=False):
            self.assertEqual(shpool_mux.wake_host_interactive('sleepbox', force=False), (False, True, ''))
            attempted, ok, detail = shpool_mux.wake_host_interactive('sleepbox', force=True)
            self.assertTrue(attempted)
            self.assertFalse(ok)
            self.assertIn('Failed to send', detail)


if __name__ == '__main__':
    unittest.main()
