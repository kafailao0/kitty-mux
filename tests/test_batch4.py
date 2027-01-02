"""Unit tests for Batch 3b (F-1..F-6) and Batch 4 (P1-6 + S-1/S-2/S-3/S-4)."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import types
from typing import Any
import unittest
from unittest import mock

_PKG_DIR = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
_PKG_PARENT = os.path.dirname(_PKG_DIR)
if _PKG_PARENT not in sys.path:
    sys.path.insert(0, _PKG_PARENT)

from kitty_mux import actions_transfer
from kitty_mux import config as mux_config
from kitty_mux import kmux
from kitty_mux import kmux_tree
from kitty_mux import mainthread
from kitty_mux import mux as shpool_mux
from kitty_mux import open_url
from kitty_mux import panel_proto
from kitty_mux import paths as mux_paths
from kitty_mux import registry
from kitty_mux import remote_helper
from kitty_mux import ssh as mux_ssh
from kitty_mux import state as shpool_state
from kitty_mux import telemetry
from kitty_mux import tui_term
from kitty_mux import ws_sync


class _FakeWindow:
    def __init__(
        self,
        wid: int,
        *,
        user_vars: dict | None = None,
        program_status: list[dict] | None = None,
        cmdline: list[str] | None = None,
        cwd: str = '/tmp',
    ) -> None:
        self.id = wid
        self.destroyed = False
        self.user_vars = dict(user_vars or {})
        self.program_status = list(program_status or [])
        self.child = types.SimpleNamespace(
            argv=list(cmdline or ['/bin/zsh']),
            foreground_processes=[],
            foreground_cwd=cwd,
            cwd=cwd,
        )
        self.title = f'win-{wid}'
        self.screen = types.SimpleNamespace(columns=80, lines=24)

    def set_user_var(self, k: str, v: str) -> None:
        self.user_vars[k] = v


class _FakeTab:
    def __init__(self, tid: int, windows: list[_FakeWindow], session_name: str = '') -> None:
        self.id = tid
        self.windows = list(windows)
        self.active_window = windows[0] if windows else None
        self.session_name = session_name
        self.active_session_name = session_name
        for w in self.windows:
            w.created_in_session_name = session_name
        self.title = f'tab-{tid}'
        self.current_layout = types.SimpleNamespace(name='splits')
        self.groups = []


class _FakeTabManager:
    def __init__(self, os_wid: int, tabs: list[_FakeTab]) -> None:
        self.os_window_id = os_wid
        self.tabs = list(tabs)
        self.active_tab = tabs[0] if tabs else None
        self.tab_bar = types.SimpleNamespace(dirty=False)

    def set_active_tab(self, tab: _FakeTab) -> None:
        if tab in self.tabs:
            self.active_tab = tab

    def set_active_tab_idx(self, idx: int) -> None:
        if 0 <= idx < len(self.tabs):
            self.active_tab = self.tabs[idx]

    def mark_tab_bar_dirty(self) -> None:
        self.tab_bar.dirty = True


class _FakeBoss:
    def __init__(self, tms: list[_FakeTabManager]) -> None:
        self.os_window_map = {tm.os_window_id: tm for tm in tms}
        self.all_tab_managers = list(tms)
        self.active_tab_manager = tms[0] if tms else None
        self.active_window = None
        self.notifications: list[tuple[str, str]] = []
        self.move_calls: list[tuple[int, int]] = []

    def _move_tab_to(self, tab: _FakeTab, dst_os_wid: int) -> _FakeTab | None:
        self.move_calls.append((tab.id, dst_os_wid))
        for tm in self.all_tab_managers:
            if tab in tm.tabs:
                tm.tabs.remove(tab)
                tm.active_tab = tm.tabs[0] if tm.tabs else None
        dst = self.os_window_map.get(dst_os_wid)
        if dst is None:
            return None
        dst.tabs.append(tab)
        dst.active_tab = tab
        return tab

    def set_active_window(self, w: Any) -> None:
        self.active_window = w

    def show_notification(self, title: str, body: str) -> None:
        self.notifications.append((title, body))

    def confirm(self, msg: str, cb: Any, *args: Any, **kwargs: Any) -> None:
        cb(True)


class TestF1WsSync(unittest.TestCase):
    def setUp(self) -> None:
        ws_sync.reset_for_tests()

    def tearDown(self) -> None:
        ws_sync.reset_for_tests()

    def test_single_flight_latest_wins_preserves_dirty_on_concurrent_edit(self) -> None:
        ws_sync.schedule_save(None, None, host='devbox', ws_id='ws1')
        slot = ws_sync._STORE.slots[('devbox', 'ws1')]
        t_dispatch = slot.last_dirty_at
        slot.inflight = True

        # Edit B arrives while save(A) is in flight
        slot.last_dirty_at = t_dispatch + 0.5
        slot.dirty = True

        ws_sync._apply_save_result_on_main(
            None, 'devbox', 'ws1', 'sig-A', True, {'rev': 2}, '',
            clear_inflight=True,
            dispatch_dirty_at=t_dispatch,
        )
        self.assertFalse(slot.inflight)
        self.assertTrue(slot.dirty, 'Edit B arriving during in-flight save(A) must keep slot.dirty=True')

        # Now save(B) completes with dispatch_dirty_at == slot.last_dirty_at
        ws_sync._apply_save_result_on_main(
            None, 'devbox', 'ws1', 'sig-B', True, {'rev': 3}, '',
            clear_inflight=True,
            dispatch_dirty_at=slot.last_dirty_at,
        )
        self.assertFalse(slot.dirty)

    def test_clear_workspace_drops_pending_reattach(self) -> None:
        key = ('devbox', 'ws2')
        slot = ws_sync._SaveSlot()
        slot.dirty = True
        ws_sync._STORE.slots[key] = slot
        ws_sync._STORE.pending_reattach[key] = ws_sync._ReattachEntry(
            host='devbox', ws_id='ws2', ws_name='two', os_window_group=1
        )
        ws_sync.clear_workspace('devbox', 'ws2')
        self.assertNotIn(key, ws_sync._STORE.slots)
        self.assertNotIn(key, ws_sync._STORE.pending_reattach)


class TestF2RemoteHelperKillPanes(unittest.TestCase):
    def test_kill_panes_rejects_empty_and_missing_ws_id(self) -> None:
        import json
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.dict(os.environ, {'KITTY_MUX_WORKSPACES_DIR': td}):
                res_empty = remote_helper.dispatch(
                    ['remote_helper.py', 'kill_panes'],
                    json.dumps({'ws_id': '', 'sessions': ['kmux_abc_p1']}),
                )
                self.assertFalse(res_empty['ok'])
                self.assertIn('ws_id', res_empty['error'])

                res_missing = remote_helper.dispatch(
                    ['remote_helper.py', 'kill_panes'],
                    json.dumps({'ws_id': 'ws_nope1', 'sessions': ['kmux_ws_nope1_p1']}),
                )
                self.assertFalse(res_missing['ok'])
                self.assertEqual(res_missing['error'], 'not_found')


class TestF3MoveTabOrdering(unittest.TestCase):
    def setUp(self) -> None:
        registry.reset_for_tests()
        ws_sync.reset_for_tests()

    def tearDown(self) -> None:
        registry.reset_for_tests()
        ws_sync.reset_for_tests()

    def test_move_tab_aborts_before_mutation_on_transfer_taken_over(self) -> None:
        w1 = _FakeWindow(101)
        w2 = _FakeWindow(102)
        src_sn = shpool_state.make_kitty_session_name('devbox', 'wsA')
        dst_sn = shpool_state.make_kitty_session_name('devbox', 'wsB')
        t_src = _FakeTab(1, [w1], session_name=src_sn)
        t_dst = _FakeTab(2, [w2], session_name=dst_sn)
        tm = _FakeTabManager(10, [t_src, t_dst])
        boss = _FakeBoss([tm])

        registry.register_os_window_workspace(
            10, host='devbox', ws_id='wsA', ws_name='alpha',
            client_id='cid-1', owner_host='mac', session_name=src_sn, rev=1,
        )
        registry.register_os_window_workspace(
            10, host='devbox', ws_id='wsB', ws_name='beta',
            client_id='cid-1', owner_host='mac', session_name=dst_sn, rev=1,
        )
        registry.register_pane(101, host='devbox', ws_id='wsA', ws_name='alpha', session='kmux_wsA_p1')
        registry.register_pane(102, host='devbox', ws_id='wsB', ws_name='beta', session='kmux_wsB_p1')

        def _sync_run_async(worker, on_done, **_kw):
            try:
                res = worker()
                on_done(res, None)
            except BaseException as exc:
                on_done(None, exc)

        fake_dst_payload = {'id': 'wsB', 'name': 'beta', 'tabs': [{'panes': [{'id': 1, 'session': 'kmux_wsB_p1'}]}]}
        with mock.patch.object(mainthread, 'run_async', side_effect=_sync_run_async), \
             mock.patch.object(actions_transfer, '_project_dst_payload', return_value=fake_dst_payload), \
             mock.patch.object(shpool_mux, 'transfer_panes', return_value=(False, {'owner_host': 'other-mac'}, 'taken_over')) as m_tr, \
             mock.patch.object(actions_transfer.common, 'notify') as m_notify:
            actions_transfer.handle_move_tab_to_session(
                ['kitten.py', 'move_tab_to_session', '10', dst_sn, '1'], 101, boss, w1, t_src
            )

        # Remote transfer_panes ran FIRST with projected dst_payload, and on failure nothing in Kitty/registry mutated!
        m_tr.assert_called_once()
        self.assertEqual(m_tr.call_args[1].get('dst_payload'), fake_dst_payload)
        self.assertEqual(t_src.session_name, src_sn)
        p101 = registry.get_pane_identity(101)
        self.assertIsNotNone(p101)
        self.assertEqual(p101['ws_id'], 'wsA')
        src_meta = registry.get_os_window_workspace(10, session_name=src_sn)
        dst_meta = registry.get_os_window_workspace(10, session_name=dst_sn)
        self.assertIsNotNone(src_meta)
        self.assertFalse(src_meta.get('detaching'))
        self.assertFalse(dst_meta.get('detaching'))
        m_notify.assert_called_once()
        self.assertIn('taken_over', m_notify.call_args[0][3])

    def test_move_standalone_remote_tab_between_local_sessions_succeeds(self) -> None:
        w1 = _FakeWindow(201)
        w2 = _FakeWindow(202)
        t1 = _FakeTab(11, [w1], session_name='')
        t2 = _FakeTab(12, [w2], session_name='')
        tm1 = _FakeTabManager(20, [t1])
        tm2 = _FakeTabManager(21, [t2])
        boss = _FakeBoss([tm1, tm2])

        # Standalone remote pane (has host='devbox', NO ws_id)
        registry.register_pane(201, host='devbox', ws_id='', session='standalone')
        actions_transfer.handle_move_tab_to_session(
            ['kitten.py', 'move_tab_to_session', '21', registry.LOCAL_SESSION_KEY, '11'], 201, boss, w1, t1
        )
        self.assertEqual(boss.move_calls, [(11, 21)])
        self.assertIn(t1, tm2.tabs)


class TestF4SshHardening(unittest.TestCase):
    def test_no_resolve_auto_session_and_build_cmd_hardened(self) -> None:
        self.assertFalse(hasattr(mux_ssh, '_resolve_auto_session'))
        with mock.patch.object(mux_ssh, '_resolve_local_ctl_sock', return_value=('/tmp/fake-ctl.sock', '1234')):
            cmd = mux_ssh._build_ssh_cmd(
                '/usr/bin/ssh', 'devbox', 'kmux_w1_p1', False, None, 5,
                remote_ctl_dir='/home/alice/.local/state/kitty-mux/ctl',
            )
        joined = ' '.join(cmd)
        self.assertIn('_kmux_sock_live', joined)
        self.assertIn('rm -f "$AUTO_MAP"', joined)
        r_idx = cmd.index('-R')
        self.assertTrue(cmd[r_idx + 1].startswith('/home/alice/.local/state/kitty-mux/ctl/kmux-ctl-'))
        # Relative remote_ctl_dir is never forwarded to sshd -R
        with mock.patch.object(mux_ssh, '_resolve_local_ctl_sock', return_value=('/tmp/fake-ctl.sock', '1234')), \
             mock.patch.object(mux_ssh, '_cached_remote_ctl_dir', return_value=''):
            cmd_no_abs = mux_ssh._build_ssh_cmd(
                '/usr/bin/ssh', 'devbox', 'kmux_w1_p1', False, None, 5,
                remote_ctl_dir='.local/state/kitty-mux/ctl',
            )
        self.assertNotIn('-R', cmd_no_abs)

    def test_ensure_remote_ctl_dir_caches_stamp(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            # Legacy '1\n' stamp forces re-probe and upgrades to absolute path
            legacy_stamp = os.path.join(td, 'ctl-dir-devbox.ok')
            with open(legacy_stamp, 'w', encoding='utf-8') as f:
                f.write('1\n')
            fake_res = types.SimpleNamespace(returncode=0, stdout='/home/alice/.local/state/kitty-mux/ctl\n')
            with mock.patch.object(mux_paths, 'state_dir', return_value=td), \
                 mock.patch.object(mux_ssh.subprocess, 'run', return_value=fake_res) as m_run:
                dir1 = mux_ssh._ensure_remote_ctl_dir('/usr/bin/ssh', 'devbox')
                dir2 = mux_ssh._ensure_remote_ctl_dir('/usr/bin/ssh', 'devbox')
        self.assertEqual(dir1, '/home/alice/.local/state/kitty-mux/ctl')
        self.assertEqual(dir2, '/home/alice/.local/state/kitty-mux/ctl')
        self.assertEqual(m_run.call_count, 1)


class TestF5TelemetryAndTabBar(unittest.TestCase):
    def test_effective_agent_status_clears_idle_remote_session(self) -> None:
        w = _FakeWindow(301, program_status=[{'state': 'working', 'app': 'claude'}])
        fake_ctx = {'host': 'devbox', 'session': 'kmux_w1_p1', 'cwd': None}
        cfg = {'statusbar': {'agent_commands': ['claude', 'codex']}}
        with mock.patch.object(telemetry, 'detect_remote_context', return_value=fake_ctx), \
             mock.patch.object(telemetry.mux_config, 'load_config', return_value=cfg), \
             mock.patch.object(telemetry, 'get_host_telemetry', return_value={'session_cmds': {'kmux_w1_p1': ('', '')}}):
            self.assertEqual(telemetry.effective_agent_status(w), '')

        with mock.patch.object(telemetry, 'detect_remote_context', return_value=fake_ctx), \
             mock.patch.object(telemetry.mux_config, 'load_config', return_value=cfg), \
             mock.patch.object(telemetry, 'get_host_telemetry', return_value={'session_cmds': {'kmux_w1_p1': ('claude', 'claude')}}):
            self.assertEqual(telemetry.effective_agent_status(w), 'running')

    def test_effective_agent_status_checks_local_workspace_pane(self) -> None:
        w = _FakeWindow(302, program_status=[{'state': 'working', 'app': 'claude'}])
        local_ws_ctx = {'host': 'local', 'session': 'kmux_lw1_p1', 'cwd': '/tmp'}
        cfg = {'statusbar': {'agent_commands': ['claude']}}
        with mock.patch.object(telemetry, 'detect_remote_context', return_value=local_ws_ctx), \
             mock.patch.object(telemetry.mux_config, 'load_config', return_value=cfg), \
             mock.patch.object(telemetry, 'get_host_telemetry', return_value=None), \
             mock.patch.object(telemetry, '_is_local_agent_running', return_value=False):
            self.assertEqual(telemetry.effective_agent_status(w), '')
        with mock.patch.object(telemetry, 'detect_remote_context', return_value=local_ws_ctx), \
             mock.patch.object(telemetry.mux_config, 'load_config', return_value=cfg), \
             mock.patch.object(telemetry, 'get_host_telemetry', return_value=None), \
             mock.patch.object(telemetry, '_is_local_agent_running', return_value=True):
            self.assertEqual(telemetry.effective_agent_status(w), 'running')
        # With local zmx telemetry session_cmds populated, detect agent inside detached zmx PTY
        with mock.patch.object(telemetry, 'detect_remote_context', return_value=local_ws_ctx), \
             mock.patch.object(telemetry.mux_config, 'load_config', return_value=cfg), \
             mock.patch.object(telemetry, 'get_host_telemetry', return_value={'session_cmds': {'kmux_lw1_p1': ('claude', 'claude -c')}}), \
             mock.patch.object(telemetry, '_is_local_agent_running', return_value=False):
            self.assertEqual(telemetry.effective_agent_status(w), 'running')
        with mock.patch.object(telemetry, 'detect_remote_context', return_value=local_ws_ctx), \
             mock.patch.object(telemetry.mux_config, 'load_config', return_value=cfg), \
             mock.patch.object(telemetry, 'get_host_telemetry', return_value={'session_cmds': {'kmux_lw1_p1': ('', '')}}), \
             mock.patch.object(telemetry, '_is_local_agent_running', return_value=True):
            self.assertEqual(telemetry.effective_agent_status(w), '')

    def test_local_zmx_session_telemetry_parsing_and_collection(self) -> None:
        self.assertEqual(
            telemetry._parse_zmx_cwd_value('file://macbook.local/Users/alice/my%20proj'),
            '/Users/alice/my proj',
        )
        self.assertEqual(telemetry._parse_zmx_cwd_value('/tmp/work'), '/tmp/work')
        self.assertEqual(telemetry._parse_zmx_cwd_value('relative/path'), '')

        lsof_out = 'p101\nfcwd\nn/Users/alice/kitty_mux\np202\nftxt\nn/bin/zsh\nfcwd\nn/Users/alice/my dir\n'
        self.assertEqual(
            telemetry._parse_lsof_cwd_output(lsof_out),
            {101: '/Users/alice/kitty_mux', 202: '/Users/alice/my dir'},
        )

        ps_out = (
            '  101   100   101   150 -zsh\n'
            '  150   101   150   150 claude --resume\n'
            '  202   200   202   202 -bash\n'
        )
        procs = telemetry._parse_ps_procs_output(ps_out)
        cmds, argvs = telemetry._resolve_fg_cmds_from_procs(
            [(101, 'kmux_w1_p1'), (202, 'kmux_w1_p2')],
            procs,
        )
        self.assertEqual(cmds['kmux_w1_p1'], ('claude', 'claude --resume'))
        self.assertEqual(argvs['kmux_w1_p1'], ('claude', ['claude', '--resume']))
        self.assertEqual(cmds['kmux_w1_p2'], ('', ''))
        self.assertNotIn('kmux_w1_p2', argvs)

        zmx_out = (
            '→ name=kmux_w1_p1\tpid=101\tclients=1\tcwd=file://host/Users/alice\tmanaged_by=kmux\n'
            'name=kmux_w1_p2\tpid=202\tclients=1\tcwd=file://host/Users/alice/fallback\tmanaged_by=kmux\n'
        )
        fake_lsof = 'p101\nfcwd\nn/Users/alice/kitty_mux\n'

        def _fake_run(argv: list[str], **_kw: Any) -> Any:
            if argv[0] == '/opt/homebrew/bin/zmx':
                return mock.Mock(returncode=0, stdout=zmx_out)
            if 'lsof' in argv[0]:
                return mock.Mock(returncode=1, stdout=fake_lsof)
            if 'ps' in argv[0]:
                return mock.Mock(returncode=0, stdout=ps_out)
            return mock.Mock(returncode=1, stdout='')

        with mock.patch.object(telemetry.zmx, 'find_local_zmx', return_value='/opt/homebrew/bin/zmx'), \
             mock.patch.object(telemetry.sys, 'platform', 'darwin'), \
             mock.patch.object(telemetry.os.path, 'exists', return_value=True), \
             mock.patch.object(telemetry.subprocess, 'run', side_effect=_fake_run):
            cwds, scmds, sargvs = telemetry._collect_local_zmx_sessions()
        self.assertEqual(cwds['kmux_w1_p1'], '/Users/alice/kitty_mux')
        self.assertEqual(cwds['kmux_w1_p2'], '/Users/alice/fallback')
        self.assertEqual(scmds['kmux_w1_p1'], ('claude', 'claude --resume'))
        self.assertEqual(scmds['kmux_w1_p2'], ('', ''))
        self.assertEqual(sargvs['kmux_w1_p1'], ('claude', ['claude', '--resume']))

    def test_tab_bar_local_managed_tab_uses_session_cwd_not_local(self) -> None:
        try:
            from kitty_mux import tab_bar
        except ImportError:
            self.skipTest('requires Kitty runtime')
        w = _FakeWindow(
            303,
            user_vars={'shpool_host': 'local', 'shpool_session': 'kmux_lw1_p1', 'shpool_ws_id': 'lw1'},
        )
        w.cwd_of_child = '/Users/alice/fallback_dir'
        fake_tab_obj = types.SimpleNamespace(windows=[w], active_window=w, name='')
        fake_tbd = types.SimpleNamespace(
            tab_id=303,
            title='claude',
            layout_name='splits',
            num_windows=1,
            needs_attention=False,
        )
        fake_ctx = {'host': 'local', 'session': 'kmux_lw1_p1', 'cwd': None}
        with mock.patch.object(tab_bar, '_get_tab_obj', return_value=fake_tab_obj), \
             mock.patch.object(telemetry, 'detect_remote_context', return_value=fake_ctx), \
             mock.patch.object(telemetry, 'get_host_telemetry', return_value={'session_cwds': {'kmux_lw1_p1': '/Users/alice/kitty_mux'}}), \
             mock.patch.object(telemetry, 'effective_agent_status', return_value=''):
            info = tab_bar._tab_summary(fake_tbd)
        self.assertEqual(info['label'], 'kitty_mux')

        # Before first telemetry poll, falls back to active_win.cwd_of_child instead of 'local'
        with mock.patch.object(tab_bar, '_get_tab_obj', return_value=fake_tab_obj), \
             mock.patch.object(telemetry, 'detect_remote_context', return_value=fake_ctx), \
             mock.patch.object(telemetry, 'get_host_telemetry', return_value={'session_cwds': {}}), \
             mock.patch.object(telemetry, 'effective_agent_status', return_value=''):
            info2 = tab_bar._tab_summary(fake_tbd)
        self.assertEqual(info2['label'], 'fallback_dir')

    def test_tab_bar_dims_retained_stale_sysstat_metrics(self) -> None:
        try:
            from kitty_mux import tab_bar
        except ImportError:
            self.skipTest('requires Kitty runtime')
        stale_metrics = {'ok': False, 'cpu_pct': 92, 'ram_pct': 85, 'disk_pct': 70}
        segs, _bg = tab_bar._build_sysstat_pill(stale_metrics)
        self.assertTrue(segs)
        # Every segment in stale/retained pill uses dimmed C_SUBTEXT0 and bold=False
        for _txt, color, bold in segs:
            self.assertEqual(color, tab_bar.C_SUBTEXT0)
            self.assertFalse(bold)
        fresh_segs, _bg2 = tab_bar._build_sysstat_pill({'ok': True, 'cpu_pct': 92, 'ram_pct': 85, 'disk_pct': 70})
        self.assertTrue(any(color != tab_bar.C_SUBTEXT0 for _t, color, _b in fresh_segs))

    def test_effective_agent_status_survives_child_tool_pgrp_and_direct_exec_root(self) -> None:
        # 1. Local ps resolution: zsh -> claude -> sh -> git (child owns tpgid)
        ps_out = (
            '  101   100   101   300 -zsh\n'
            '  200   101   200   300 claude --resume\n'
            '  300   200   300   300 sh -c git status\n'
            '  301   300   300   300 git status\n'
            '  400     1   400   400 claude --direct\n'
            '  500   499   500   500 -zsh\n'
        )
        procs = telemetry._parse_ps_procs_output(ps_out)
        chains: dict[str, list[tuple[str, str]]] = {}
        cmds, _argvs = telemetry._resolve_fg_cmds_from_procs(
            [(101, 'kmux_w1_p1'), (400, 'kmux_w1_p2'), (500, 'kmux_w1_p3')],
            procs,
            out_chains=chains,
        )
        # Child tool pgrp records ancestor chain containing claude
        self.assertEqual(cmds['kmux_w1_p1'][0], 'sh')
        self.assertTrue(any(c == 'claude' for c, _ in chains.get('kmux_w1_p1', ())))
        # Direct non-shell zmx root (tpgid == spgrp == spid) is NOT reported as SESS_IDLE
        self.assertEqual(cmds['kmux_w1_p2'][0], 'claude')
        # Idle interactive shell IS reported as SESS_IDLE
        self.assertEqual(cmds['kmux_w1_p3'], ('', ''))

        # 2. Remote SESS_CMD_JSON with ancestor chain preserves effective_agent_status='running'
        remote_stdout = (
            'MEM 42\nDISK 55\nLOAD 0.5\nNCPU 4\n'
            'SESS_CMD_JSON kmux_w1_p1 {"comm":"python3","argv":["python3","test.py"],"chain":[["claude",["/opt/claude/cli"]]]}\n'
            'SESS_CMD_JSON kmux_w1_p4 {"comm":"vim","argv":["vim","a.txt"],"chain":[["bash",["bash"]]]}\n'
        )
        parsed = telemetry._parse_host_metrics_output('devbox', remote_stdout)
        self.assertIsNotNone(parsed)
        cfg = {'statusbar': {'agent_commands': ['claude', 'codex']}}
        w_agent = _FakeWindow(310, program_status=[{'state': 'working', 'app': 'claude'}])
        with mock.patch.object(telemetry, 'detect_remote_context', return_value={'host': 'devbox', 'session': 'kmux_w1_p1', 'cwd': None}), \
             mock.patch.object(telemetry.mux_config, 'load_config', return_value=cfg), \
             mock.patch.object(telemetry, 'get_host_telemetry', return_value=parsed):
            self.assertEqual(telemetry.effective_agent_status(w_agent), 'running')

        # Non-agent chain still clears stale program_status
        w_vim = _FakeWindow(311, program_status=[{'state': 'working', 'app': 'claude'}])
        with mock.patch.object(telemetry, 'detect_remote_context', return_value={'host': 'devbox', 'session': 'kmux_w1_p4', 'cwd': None}), \
             mock.patch.object(telemetry.mux_config, 'load_config', return_value=cfg), \
             mock.patch.object(telemetry, 'get_host_telemetry', return_value=parsed):
            self.assertEqual(telemetry.effective_agent_status(w_vim), '')

        # Brand-new local zmx session not yet in populated session_cmds keeps its status
        w_new_local = _FakeWindow(312, program_status=[{'state': 'working', 'app': 'claude'}])
        with mock.patch.object(telemetry, 'detect_remote_context', return_value={'host': 'local', 'session': 'kmux_lw1_p9', 'cwd': '/tmp'}), \
             mock.patch.object(telemetry.mux_config, 'load_config', return_value=cfg), \
             mock.patch.object(telemetry, 'get_host_telemetry', return_value={'session_cmds': {'kmux_lw1_p1': ('', '')}}), \
             mock.patch.object(telemetry, '_is_local_agent_running', return_value=False):
            self.assertEqual(telemetry.effective_agent_status(w_new_local), 'running')

        # Non-agent live OSC 7501 emitter (e.g. build tool) keeps working, and unseen done survives SESS_IDLE
        w_build = _FakeWindow(313, program_status=[{'state': 'working', 'app': 'pytest'}])
        with mock.patch.object(telemetry, 'detect_remote_context', return_value={'host': 'devbox', 'session': 'kmux_w1_p4', 'cwd': None}), \
             mock.patch.object(telemetry.mux_config, 'load_config', return_value=cfg), \
             mock.patch.object(telemetry, 'get_host_telemetry', return_value=parsed):
            self.assertEqual(telemetry.effective_agent_status(w_build), 'running')
        w_done = _FakeWindow(314, program_status=[{'state': 'done', 'app': 'pytest'}])
        with mock.patch.object(telemetry, 'detect_remote_context', return_value={'host': 'devbox', 'session': 'kmux_w1_p1', 'cwd': None}), \
             mock.patch.object(telemetry.mux_config, 'load_config', return_value=cfg), \
             mock.patch.object(telemetry, 'get_host_telemetry', return_value={'session_cmds': {'kmux_w1_p1': ('', '')}}):
            self.assertEqual(telemetry.effective_agent_status(w_done), 'done')

    def test_notification_pill_ignores_muted_tabs_and_windows(self) -> None:
        try:
            from kitty_mux import tab_bar
        except ImportError:
            self.skipTest('requires Kitty runtime')
        from kitty_mux import actions_nav

        w_active = _FakeWindow(320, user_vars={'agent_status': 'running'})
        w_active.is_focused = True
        w_muted_main = _FakeWindow(321, user_vars={'notify_suppress': '1', 'agent_status': 'done'})
        w_muted_sib = _FakeWindow(322, user_vars={})
        w_muted_sib.needs_attention = True  # Bell on a sibling pane in a muted tab

        tab_active = types.SimpleNamespace(id=1, windows=[w_active], active_window=w_active, name='work')
        tab_muted = types.SimpleNamespace(id=2, windows=[w_muted_main, w_muted_sib], active_window=w_muted_main, name='bg')
        tm = types.SimpleNamespace(os_window_id=1, tabs=[tab_active, tab_muted], active_tab=tab_active, active_window=w_active)

        # actions_nav._classify_alert_tab skips entire tab if any pane sets notify_suppress=1
        self.assertEqual(actions_nav._classify_alert_tab(tab_muted), (None, None))

        snap = {
            'tm': tm,
            'active_tab': tab_active,
            'active_win': w_active,
            'primary_win': w_active,
            'active_ctx': {'host': 'local', 'session': 'kmux_w1_p1', 'cwd': '/tmp'},
            'ws_meta': None,
            'kb_mode': '',
            'chip_accent': tab_bar.C_TEAL,
            'os_windows': [w_active, w_muted_main, w_muted_sib],
            'agent_status_by_wid': {320: 'running', 321: 'done', 322: ''},
        }
        with mock.patch.object(telemetry, 'get_all_notifications', return_value={321: {'title': 'Done'}, 322: {'title': 'Bell'}}), \
             mock.patch.object(tab_bar.mux_config, 'feature_enabled', return_value=False), \
             mock.patch.object(tab_bar.mux_plugins, 'collect_pills', return_value=[]):
            pills = tab_bar._build_right_pills(1, snapshot=snap)
        self.assertEqual(len(pills), 1)
        segs, bg = pills[0]
        # Only active running agent appears, NOT yellow alert from muted tab's bell/done/notification
        self.assertEqual(bg, tab_bar.C_SURFACE1)
        self.assertIn('\u27261', segs[0][0])
        self.assertNotIn('\u2714', segs[0][0])


class TestF6MiscFixes(unittest.TestCase):
    def test_open_url_prunes_rate_limit_and_clears_user_var(self) -> None:
        open_url.reset_for_tests()
        open_url._LAST_OPEN_BY_WIN[999] = 1.0  # stale entry
        self.assertTrue(open_url._consume_rate_limit(1, now=100.0))
        self.assertNotIn(999, open_url._LAST_OPEN_BY_WIN)
        self.assertIn(1, open_url._LAST_OPEN_BY_WIN)

        w = _FakeWindow(401, user_vars={'open_url': 'https://example.com'})
        w.is_focused = True
        boss = _FakeBoss([])
        with mock.patch.object(open_url, 'open_url_for_window', return_value=True) as m_open:
            opened = open_url.on_set_user_var(boss, w, {'key': 'open_url', 'value': 'https://example.com'}, now=200.0)
        self.assertTrue(opened)
        m_open.assert_called_once()
        self.assertNotIn('open_url', w.user_vars)

    def test_config_toml_fallback_dotted_inline_and_triple_quotes(self) -> None:
        sample = (
            '[section]\n'
            'inline = { a.b = 1, c.d.e = "ok" }\n'
            'single_triple = """hello "world" """\n'
            "single_lit = '''raw \\n text'''\n"
            'multi_basic = """\n'
            'line1\n'
            'line2\n'
            '"""\n'
            'esc_bs_nl = """foo\\\\\n'
            'bar"""\n'
            "multi_lit = '''\n"
            'raw1\n'
            'raw2\n'
            "'''\n"
        )
        parsed = mux_config._parse_toml_fallback(sample)
        sec = parsed['section']
        self.assertEqual(sec['inline'], {'a': {'b': 1}, 'c': {'d': {'e': 'ok'}}})
        self.assertEqual(sec['single_triple'], 'hello "world" ')
        self.assertEqual(sec['single_lit'], 'raw \\n text')
        self.assertEqual(sec['multi_basic'], 'line1\nline2\n')
        self.assertEqual(sec['multi_lit'], 'raw1\nraw2\n')
        try:
            import tomllib
        except ImportError:
            return
        self.assertEqual(parsed, tomllib.loads(sample))

    def test_move_workspace_same_os_window_focuses_tab_idx(self) -> None:
        w1 = _FakeWindow(501)
        w2 = _FakeWindow(502)
        sn = shpool_state.make_kitty_session_name('devbox', 'wsF')
        t1 = _FakeTab(51, [w1], session_name=sn)
        t2 = _FakeTab(52, [w2], session_name=sn)
        tm = _FakeTabManager(50, [t1, t2])
        boss = _FakeBoss([tm])
        registry.reset_for_tests()
        registry.register_os_window_workspace(
            50, host='devbox', ws_id='wsF', ws_name='focus-test',
            client_id='cid-1', owner_host='mac', session_name=sn,
        )
        try:
            extra_mods = {}
            if 'kitty' not in sys.modules:
                fake_kitty = types.ModuleType('kitty')
                fake_kitty.__path__ = []
                fake_fdt = types.ModuleType('kitty.fast_data_types')
                fake_fdt.focus_os_window = lambda _ow: None
                fake_sess = types.ModuleType('kitty.session')
                fake_sess.switch_to_session = lambda _boss, _sn: True
                fake_kitty.fast_data_types = fake_fdt
                fake_kitty.session = fake_sess
                extra_mods['kitty'] = fake_kitty
                extra_mods['kitty.fast_data_types'] = fake_fdt
                extra_mods['kitty.session'] = fake_sess
            with mock.patch.dict(sys.modules, extra_mods):
                res_ow = shpool_mux.move_workspace_to_os_window(
                    boss, 50, 50, sn, shpool_state, focus_tab_idx=1
                )
            self.assertEqual(res_ow, 50)
            self.assertIs(tm.active_tab, t2)
        finally:
            registry.reset_for_tests()

    def test_popup_conf_linux_clipboard_and_docs(self) -> None:
        with open(os.path.join(_PKG_DIR, 'popup.conf'), encoding='utf-8') as f:
            conf = f.read()
        self.assertIn('ctrl+shift+c', conf)
        self.assertIn('ctrl+shift+v', conf)
        with open(os.path.join(_PKG_DIR, 'README.md'), encoding='utf-8') as f:
            readme = f.read()
        self.assertIn('--os-window', readme)


class TestP16TuiTermAndPanelProto(unittest.TestCase):
    def test_incremental_key_decoder_split_csi_and_utf8(self) -> None:
        dec = tui_term.IncrementalKeyDecoder()
        # Split ESC + [A across two reads
        self.assertEqual(dec.feed(b'\x1b'), [])
        self.assertTrue(dec.has_pending_esc)
        self.assertEqual(dec.feed(b'[A'), ['UP'])
        self.assertFalse(dec.has_pending_esc)

        # Lone ESC flushed on timeout
        self.assertEqual(dec.feed(b'\x1b'), [])
        self.assertEqual(dec.flush_pending_esc(), ['ESC'])
        self.assertFalse(dec.has_pending_esc)

        # Truncated ESC/CSI sequence flushed cleanly on timeout (no 25ms busy-poll)
        self.assertEqual(dec.feed(b'\x1b['), [])
        self.assertTrue(dec.has_pending_esc)
        self.assertEqual(dec.flush_pending_esc(), [])
        self.assertFalse(dec.has_pending_esc)
        self.assertEqual(dec.feed(b'\x1bO'), [])
        self.assertEqual(dec.flush_pending_esc(), [])
        self.assertFalse(dec.has_pending_esc)

        # Split 3-byte UTF-8 ellipsis
        ell = '…'.encode('utf-8')
        self.assertEqual(dec.feed(ell[:2]), [])
        self.assertEqual(dec.feed(ell[2:]), ['CHAR:…'])

        # Kitty CSI u + copy_mode scroll chords
        self.assertEqual(
            dec.feed(b'\x1b[27u\x1b[29u\x1b[107;7u\x1b[106;7u\x1b\x0b\x1b\x0a'),
            ['ESC', 'TOGGLE_HIDE', 'SCROLL_UP_5', 'SCROLL_DN_5', 'SCROLL_UP_5', 'SCROLL_DN_5'],
        )

    def test_copy_mode_prepare_run_text_and_prefill_payload(self) -> None:
        from kitty_mux import actions_workspace, copy_mode

        self.assertEqual(copy_mode.prepare_run_text(''), '')
        self.assertEqual(copy_mode.prepare_run_text('   \n\t \n'), '')
        self.assertEqual(copy_mode.prepare_run_text('    git status   \n'), 'git status')
        # Content characters like `$ ` and `# ` are preserved verbatim
        self.assertEqual(copy_mode.prepare_run_text('  $ echo hi  '), '$ echo hi')
        self.assertEqual(copy_mode.prepare_run_text('  # note\n  echo hi'), '# note\necho hi')
        # Common indentation is dedented while relative indentation is kept
        self.assertEqual(
            copy_mode.prepare_run_text('\n\n    for x in a b; do\n      echo "$x"  \n    done\n\n'),
            'for x in a b; do\n  echo "$x"\ndone',
        )
        # Unsafe control chars (ESC, NUL, CR) are stripped/normalized
        self.assertEqual(
            copy_mode.prepare_run_text('foo\x1b[201~bar\x00baz\r\nqux'),
            'foo[201~barbaz\nqux',
        )
        # Single-line vs multi-line bracketed-paste & fallback formatting
        self.assertEqual(actions_workspace.format_prefill_payload('echo hi', bracketed_paste=True), 'echo hi')
        self.assertEqual(actions_workspace.format_prefill_payload('echo hi', bracketed_paste=False), 'echo hi')
        self.assertEqual(
            actions_workspace.format_prefill_payload('echo 1\necho 2', bracketed_paste=True),
            '\x1b[200~echo 1\necho 2\x1b[201~',
        )
        self.assertEqual(
            actions_workspace.format_prefill_payload('echo 1\necho 2', bracketed_paste=False),
            'echo 1 echo 2',
        )
        self.assertEqual(
            actions_workspace.format_prefill_payload('echo foo \\\n  bar \\\n  baz', bracketed_paste=False),
            'echo foo bar baz',
        )

    def test_copy_mode_r_and_R_run_selection_action_file(self) -> None:
        import json
        from kitty_mux import copy_mode

        lines = copy_mode._parse_ansi_lines('$ git status\n  echo hello\n   \nend')
        st = copy_mode._CopyModeState(lines, visible_rows=10)
        st.row, st.col = 0, 2

        with tempfile.TemporaryDirectory() as td:
            act_path = os.path.join(td, 'action.json')

            # Both r and R require an active visual selection
            self.assertFalse(copy_mode._handle_run_key(st, act_path, in_tab=False))
            self.assertEqual(st.status_msg, 'Select text first (v/V/^V)')
            self.assertFalse(os.path.exists(act_path))

            self.assertFalse(copy_mode._handle_run_key(st, act_path, in_tab=True))
            self.assertEqual(st.status_msg, 'Select text first (v/V/^V)')
            self.assertFalse(os.path.exists(act_path))

            # Character-wise visual selection with r writes run_in_split
            st.visual = 'char'
            st.anchor_row, st.anchor_col = 0, 2
            st.row, st.col = 0, len(lines[0].plain) - 1
            self.assertTrue(copy_mode._handle_run_key(st, act_path, in_tab=False))
            with open(act_path, encoding='utf-8') as f:
                self.assertEqual(json.load(f), {'action': 'run_in_split', 'text': 'git status'})

            # Character-wise visual selection with R writes run_in_tab for the selected text (not whole line)
            self.assertTrue(copy_mode._handle_run_key(st, act_path, in_tab=True))
            with open(act_path, encoding='utf-8') as f:
                self.assertEqual(json.load(f), {'action': 'run_in_tab', 'text': 'git status'})

            # Multi-line visual line selection with R writes cleaned dedented selection to run_in_tab
            st.visual = 'line'
            st.anchor_row, st.anchor_col = 0, 0
            st.row, st.col = 1, 0
            self.assertTrue(copy_mode._handle_run_key(st, act_path, in_tab=True))
            with open(act_path, encoding='utf-8') as f:
                self.assertEqual(json.load(f), {'action': 'run_in_tab', 'text': '$ git status\n  echo hello'})

            # Whitespace-only selection refuses to run
            st.visual = 'line'
            st.anchor_row, st.row = 2, 2
            self.assertFalse(copy_mode._handle_run_key(st, act_path, in_tab=True))
            self.assertEqual(st.status_msg, 'Nothing to run')

            # Missing action_file reports mode-specific unavailable message
            st.anchor_row, st.row = 1, 1
            self.assertFalse(copy_mode._handle_run_key(st, '', in_tab=False))
            self.assertEqual(st.status_msg, 'Run in split unavailable')
            self.assertFalse(copy_mode._handle_run_key(st, '', in_tab=True))
            self.assertEqual(st.status_msg, 'Run in tab unavailable')

            # Reject unknown actions in _write_action_file
            self.assertFalse(copy_mode._write_action_file(act_path, 'echo hi', action='invalid'))

        # Status bar hint documents split/tab run keys
        frame = copy_mode._render_copy_mode(st, cols=120, rows=10)
        self.assertIn('r/R run split/tab', frame)

    def test_watcher_consume_copy_mode_action_dispatches_split_and_tab(self) -> None:
        import json

        fake_kitty = types.ModuleType('kitty')
        fake_kitty.__path__ = []  # type: ignore[attr-defined]
        fake_boss = types.ModuleType('kitty.boss')
        fake_boss.Boss = object  # type: ignore[attr-defined]
        fake_constants = types.ModuleType('kitty.constants')
        fake_constants.config_dir = '/tmp'  # type: ignore[attr-defined]
        fake_fdt = types.ModuleType('kitty.fast_data_types')
        fake_fdt.add_timer = lambda _cb, _intv, _rep: 1  # type: ignore[attr-defined]
        fake_fdt.remove_timer = lambda _tid: None  # type: ignore[attr-defined]
        fake_fdt.get_options = lambda: types.SimpleNamespace()  # type: ignore[attr-defined]
        fake_fdt.focus_os_window = lambda _ow: None  # type: ignore[attr-defined]
        fake_notif = types.ModuleType('kitty.notifications')
        fake_notif.OnlyWhen = types.SimpleNamespace(always='always')  # type: ignore[attr-defined]
        fake_utils = types.ModuleType('kitty.utils')
        fake_utils.log_error = lambda _m: None  # type: ignore[attr-defined]
        fake_utils.resolved_shell = lambda _o: ['/bin/sh']  # type: ignore[attr-defined]
        fake_win = types.ModuleType('kitty.window')
        fake_win.Window = object  # type: ignore[attr-defined]
        stubs = {
            'kitty': fake_kitty,
            'kitty.boss': fake_boss,
            'kitty.constants': fake_constants,
            'kitty.fast_data_types': fake_fdt,
            'kitty.notifications': fake_notif,
            'kitty.utils': fake_utils,
            'kitty.window': fake_win,
        }
        extra = {k: v for k, v in stubs.items() if k not in sys.modules}
        had_watcher = 'kitty_mux.watcher' in sys.modules
        with mock.patch.dict(sys.modules, extra):
            from kitty_mux import watcher
        if not had_watcher:
            self.addCleanup(lambda: sys.modules.pop('kitty_mux.watcher', None))

        boss = _FakeBoss([])

        with tempfile.TemporaryDirectory() as td:
            # run_in_tab -> run_text_in_new_tab
            p_tab = os.path.join(td, 'tab.json')
            with open(p_tab, 'w', encoding='utf-8') as f:
                json.dump({'action': 'run_in_tab', 'text': 'git status'}, f)
            ov_tab = _FakeWindow(99, user_vars={'kmux_copy_action': p_tab, 'kmux_copy_source': '42'})
            with mock.patch.object(watcher, 'add_timer', side_effect=lambda cb, _d, _r: cb(None)), \
                 mock.patch.object(watcher.actions_workspace, 'run_text_in_new_tab') as m_tab, \
                 mock.patch.object(watcher.actions_workspace, 'run_text_in_bottom_split') as m_split:
                watcher._consume_copy_mode_action(boss, ov_tab, quitting=False)
            self.assertFalse(os.path.exists(p_tab))
            m_tab.assert_called_once_with(boss, 42, 'git status')
            m_split.assert_not_called()

            # run_in_split -> run_text_in_bottom_split
            p_split = os.path.join(td, 'split.json')
            with open(p_split, 'w', encoding='utf-8') as f:
                json.dump({'action': 'run_in_split', 'text': 'echo hi'}, f)
            ov_split = _FakeWindow(98, user_vars={'kmux_copy_action': p_split, 'kmux_copy_source': '43'})
            with mock.patch.object(watcher, 'add_timer', side_effect=lambda cb, _d, _r: cb(None)), \
                 mock.patch.object(watcher.actions_workspace, 'run_text_in_new_tab') as m_tab, \
                 mock.patch.object(watcher.actions_workspace, 'run_text_in_bottom_split') as m_split:
                watcher._consume_copy_mode_action(boss, ov_split, quitting=False)
            self.assertFalse(os.path.exists(p_split))
            m_split.assert_called_once_with(boss, 43, 'echo hi')
            m_tab.assert_not_called()

            # Unknown action and quitting=True both clean up without dispatching
            p_bad = os.path.join(td, 'bad.json')
            with open(p_bad, 'w', encoding='utf-8') as f:
                json.dump({'action': 'unknown', 'text': 'echo hi'}, f)
            ov_bad = _FakeWindow(97, user_vars={'kmux_copy_action': p_bad, 'kmux_copy_source': '44'})
            with mock.patch.object(watcher.actions_workspace, 'run_text_in_new_tab') as m_tab, \
                 mock.patch.object(watcher.actions_workspace, 'run_text_in_bottom_split') as m_split:
                watcher._consume_copy_mode_action(boss, ov_bad, quitting=False)
            self.assertFalse(os.path.exists(p_bad))
            m_tab.assert_not_called()
            m_split.assert_not_called()

            p_quit = os.path.join(td, 'quit.json')
            with open(p_quit, 'w', encoding='utf-8') as f:
                json.dump({'action': 'run_in_tab', 'text': 'echo hi'}, f)
            ov_quit = _FakeWindow(96, user_vars={'kmux_copy_action': p_quit, 'kmux_copy_source': '45'})
            with mock.patch.object(watcher.actions_workspace, 'run_text_in_new_tab') as m_tab:
                watcher._consume_copy_mode_action(boss, ov_quit, quitting=True)
            self.assertFalse(os.path.exists(p_quit))
            m_tab.assert_not_called()

    def test_run_text_in_new_tab_local_workspace_remote_and_detached(self) -> None:
        from kitty_mux import actions_workspace

        # 1. Plain local pane -> local new tab + prompt prefill
        src_local = _FakeWindow(10, cwd='/tmp/proj')
        new_local = _FakeWindow(11, cwd='/tmp/proj')
        tab_local = _FakeTab(1, [src_local])
        src_local.tabref = lambda: tab_local
        tm_local = _FakeTabManager(1, [tab_local])
        boss_local = _FakeBoss([tm_local])
        boss_local.window_id_map = {10: src_local}  # type: ignore[attr-defined]
        launched_local: list[tuple[str, ...]] = []

        def _fake_boss_launch(*args: str) -> Any:
            launched_local.append(args)
            return new_local

        boss_local.launch = _fake_boss_launch  # type: ignore[attr-defined]
        with mock.patch.object(actions_workspace.shpool_state, 'get_workspace_for_window', return_value=None), \
             mock.patch.object(actions_workspace.shpool_state, 'detect_remote_context', return_value={'host': '', 'session': '', 'cwd': '/tmp/proj'}), \
             mock.patch.object(actions_workspace.telemetry, 'resolve_window_cwd', return_value='/tmp/proj'), \
             mock.patch.object(actions_workspace, 'schedule_prompt_prefill') as m_prefill:
            res = actions_workspace.run_text_in_new_tab(boss_local, 10, 'git status')
        self.assertIs(res, new_local)
        self.assertEqual(launched_local, [('--type=tab', '--cwd=current', '--add-to-session=.')])
        m_prefill.assert_called_once_with(boss_local, 11, 'git status')

        # 2. Managed workspace pane -> launch_remote_shpool(..., 'tab', ...) + prompt prefill
        src_ws = _FakeWindow(20, cwd='/home/dev/repo')
        new_ws = _FakeWindow(21, cwd='/home/dev/repo')
        tab_ws = _FakeTab(2, [src_ws], session_name='kmux_devbox_ws1')
        src_ws.tabref = lambda: tab_ws
        tm_ws = _FakeTabManager(2, [tab_ws])
        boss_ws = _FakeBoss([tm_ws])
        boss_ws.window_id_map = {20: src_ws}  # type: ignore[attr-defined]
        ws_meta = {
            'host': 'devbox',
            'ws_id': 'ws1',
            'ws_name': 'main',
            'client_id': 'cid1',
            'session_name': 'kmux_devbox_ws1',
            'detached': False,
        }
        with mock.patch.object(actions_workspace.shpool_state, 'os_window_id_for_window', return_value=2), \
             mock.patch.object(actions_workspace.shpool_state, 'get_workspace_for_window', return_value=ws_meta), \
             mock.patch.object(actions_workspace.shpool_state, 'detect_remote_context', return_value={'host': 'devbox', 'session': 'kmux_ws1_p1', 'cwd': '/home/dev/repo'}), \
             mock.patch.object(actions_workspace.shpool_state, 'allocate_next_pane_seq', return_value=2), \
             mock.patch.object(actions_workspace.telemetry, 'resolve_window_cwd', return_value='/home/dev/repo'), \
             mock.patch.object(actions_workspace.common, 'launch_remote_shpool', return_value=new_ws) as m_shpool, \
             mock.patch.object(actions_workspace, 'schedule_prompt_prefill') as m_prefill:
            res = actions_workspace.run_text_in_new_tab(boss_ws, 20, 'cargo test')
        self.assertIs(res, new_ws)
        m_shpool.assert_called_once_with(
            boss_ws, 'devbox', 'kmux_ws1_p2', '/home/dev/repo', 'tab',
            ws_id='ws1', ws_name='main', client_id='cid1',
        )
        m_prefill.assert_called_once_with(boss_ws, 21, 'cargo test')

        # 3. Unmanaged remote host pane -> launch_remote_shpool(boss, host, sess, cwd, 'tab') + prompt prefill
        new_rem = _FakeWindow(22, cwd='/srv/app')
        with mock.patch.object(actions_workspace.shpool_state, 'get_workspace_for_window', return_value=None), \
             mock.patch.object(actions_workspace.shpool_state, 'detect_remote_context', return_value={'host': 'devbox', 'session': 'main', 'cwd': '/srv/app'}), \
             mock.patch.object(actions_workspace.shpool_state, 'next_unique_session_name', return_value='devbox_2'), \
             mock.patch.object(actions_workspace.common, 'collect_open_sessions_for_host', return_value={'main'}), \
             mock.patch.object(actions_workspace.telemetry, 'resolve_window_cwd', return_value='/srv/app'), \
             mock.patch.object(actions_workspace.common, 'launch_remote_shpool', return_value=new_rem) as m_shpool, \
             mock.patch.object(actions_workspace, 'schedule_prompt_prefill') as m_prefill:
            res = actions_workspace.run_text_in_new_tab(boss_ws, 20, 'ls -la')
        self.assertIs(res, new_rem)
        m_shpool.assert_called_once_with(boss_ws, 'devbox', 'devbox_2', '/srv/app', 'tab')
        m_prefill.assert_called_once_with(boss_ws, 22, 'ls -la')

        # 4. Detached workspace -> no-op
        with mock.patch.object(actions_workspace.shpool_state, 'get_workspace_for_window', return_value={**ws_meta, 'detached': True}), \
             mock.patch.object(actions_workspace.common, 'launch_remote_shpool') as m_shpool, \
             mock.patch.object(actions_workspace, 'schedule_prompt_prefill') as m_prefill:
            self.assertIsNone(actions_workspace.run_text_in_new_tab(boss_ws, 20, 'echo hi'))
        m_shpool.assert_not_called()
        m_prefill.assert_not_called()

    def test_panel_proto_package_mtime_and_probe_rc_sock(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            f1 = os.path.join(td, 'a.py')
            f2 = os.path.join(td, 'b.py')
            pid_f = os.path.join(td, 'panel.pid')
            with open(f1, 'w', encoding='utf-8') as f:
                f.write('# a\n')
            with open(f2, 'w', encoding='utf-8') as f:
                f.write('# b\n')
            os.utime(f1, (1000.0, 1000.0))
            os.utime(f2, (2000.0, 2000.0))
            with open(pid_f, 'w', encoding='utf-8') as f:
                f.write('12345')
            os.utime(pid_f, (1500.0, 1500.0))
            self.assertEqual(panel_proto.package_mtime_token(td), 2000.0)
            self.assertTrue(panel_proto.is_panel_stale(pid_f, td))
            os.utime(pid_f, (2500.0, 2500.0))
            self.assertFalse(panel_proto.is_panel_stale(pid_f, td))

            # Scoped staleness check ignores unrelated modules
            f_kmux = os.path.join(td, 'kmux.py')
            f_other = os.path.join(td, 'ssh.py')
            with open(f_kmux, 'w', encoding='utf-8') as f:
                f.write('# kmux\n')
            with open(f_other, 'w', encoding='utf-8') as f:
                f.write('# ssh\n')
            os.utime(f_kmux, (1000.0, 1000.0))
            os.utime(pid_f, (1500.0, 1500.0))
            os.utime(f_other, (3000.0, 3000.0))
            self.assertFalse(panel_proto.is_panel_stale(pid_f, td, files=('kmux.py',)))
            os.utime(f_kmux, (3500.0, 3500.0))
            self.assertTrue(panel_proto.is_panel_stale(pid_f, td, files=('kmux.py',)))

        # Socket probe in short /tmp path (macOS AF_UNIX 104-byte limit)
        with tempfile.TemporaryDirectory(dir='/tmp', prefix='kmuxs_') as sock_td:
            sock_p = os.path.join(sock_td, 'rc.sock')
            self.assertFalse(panel_proto.probe_rc_sock(sock_p))
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                srv.bind(sock_p)
                srv.listen(2)
                self.assertTrue(panel_proto.probe_rc_sock(sock_p))
            finally:
                srv.close()
            # Closed socket path still exists -> stale socket must return False
            self.assertFalse(panel_proto.probe_rc_sock(sock_p))

            # close_panel_if_live must NEVER signal an unverified PID when rc_sock is dead on persistent panel
            pid_f = os.path.join(sock_td, 'panel.pid')
            with open(pid_f, 'w', encoding='utf-8') as f:
                f.write('999999')
            fake_paths = {'pid': pid_f, 'rc_sock': sock_p, 'visible': os.path.join(sock_td, 'vis')}
            with mock.patch.object(panel_proto.paths, 'panel_paths', return_value=fake_paths), \
                 mock.patch.object(panel_proto.sys, 'platform', 'darwin'), \
                 mock.patch.object(panel_proto.os, 'kill') as m_kill:
                panel_proto.close_panel_if_live('sp', 1234)
            m_kill.assert_not_called()
            self.assertFalse(os.path.exists(pid_f))

    def test_toggle_existing_panel_signals_before_show_and_caches_geometry(self) -> None:
        panel_proto._LAST_PANEL_GEOMETRY.clear()
        events: list[str] = []
        with tempfile.TemporaryDirectory() as td:
            vis = os.path.join(td, 'vis')
            rc_sock = os.path.join(td, 'rc.sock')
            placement = {'edge': 'none', 'margin_left': 100, 'margin_top': 200, 'output_name': ''}

            def _fake_rc(_sock: str, cmd: str, payload: dict[str, Any] | None = None, **_kw: Any) -> dict[str, Any]:
                events.append(f'rc:{cmd}:{(payload or {}).get("action")}')
                return {'ok': True}

            def _fake_kill(pid: int, sig: int) -> None:
                events.append(f'kill:{pid}:{sig}')

            boss = _FakeBoss([])
            with mock.patch.object(panel_proto, 'send_panel_rc', side_effect=_fake_rc), \
                 mock.patch.object(panel_proto.os, 'kill', side_effect=_fake_kill), \
                 mock.patch.object(panel_proto, 'start_focus_watcher'):
                ok1 = panel_proto._toggle_or_show_existing_panel(
                    boss, panel_pid=4242, rc_sock=rc_sock, visible_flag=vis, vis_token='1:tabs',
                    placement=placement, panel_lines=16, panel_cols=76, os_wid=1,
                    watcher_attr='_sp_focus_timer_id', handle_opened_token=True,
                    on_before_show=lambda: events.append('payload'),
                )
                self.assertTrue(ok1)
                self.assertEqual(
                    events,
                    ['payload', f'kill:4242:{int(panel_proto.signal.SIGUSR1)}', 'rc:resize-os-window:os-panel', 'rc:resize-os-window:show'],
                )
                # Second open with identical geometry skips redundant os-panel resize RPC
                events.clear()
                os.unlink(vis)
                ok2 = panel_proto._toggle_or_show_existing_panel(
                    boss, panel_pid=4242, rc_sock=rc_sock, visible_flag=vis, vis_token='1:tabs',
                    placement=placement, panel_lines=16, panel_cols=76, os_wid=1,
                    watcher_attr='_sp_focus_timer_id', handle_opened_token=True,
                    on_before_show=lambda: events.append('payload'),
                )
                self.assertTrue(ok2)
                self.assertEqual(
                    events,
                    ['payload', f'kill:4242:{int(panel_proto.signal.SIGUSR1)}', 'rc:resize-os-window:show'],
                )

    def test_kitty_action_uses_direct_unix_socket_fast_path(self) -> None:
        with tempfile.TemporaryDirectory(dir='/tmp', prefix='kmuxa_') as td:
            sock_p = os.path.join(td, 'kitty.sock')
            with open(sock_p, 'w', encoding='utf-8') as f:
                f.write('')
            seen: list[tuple[str, str, dict[str, Any]]] = []

            def _fake_rc(sp: str, cmd: str, payload: dict[str, Any] | None = None, **_kw: Any) -> dict[str, Any]:
                seen.append((sp, cmd, dict(payload or {})))
                return {'ok': True}

            with mock.patch.dict(os.environ, {'KMUX_KITTY_TO': f'unix:{sock_p}'}), \
                 mock.patch.object(kmux.panel_proto, 'send_panel_rc', side_effect=_fake_rc), \
                 mock.patch.object(kmux.subprocess, 'run', side_effect=AssertionError('subprocess should not run')):
                ok, err = kmux._kitty_action(['switch_session', '1', '__local__', '31'])
            self.assertTrue(ok, err)
            self.assertEqual(len(seen), 1)
            self.assertEqual(seen[0][0], sock_p)
            self.assertEqual(seen[0][1], 'action')
            self.assertEqual(seen[0][2]['action'], 'kitten kitty_mux/kitten.py switch_session 1 __local__ 31')


class TestP16KmuxTreeAndController(unittest.TestCase):
    def test_restore_selection_idx_preserves_session_and_falls_back_from_tab(self) -> None:
        flat1 = [
            {'kind': 'host_header', 'host': 'devbox'},
            {'kind': 'session', 'session_key': 'open:1:sA'},
            {'kind': 'session', 'session_key': 'open:1:sB'},
            {'kind': 'tab', 'parent_key': 'open:1:sB', 'tab_id': 99, 'tab_idx': 0},
        ]
        prev_sess = kmux_tree.selection_key_for_item(flat1[2])
        # New session inserted above sB
        flat2 = [
            {'kind': 'host_header', 'host': 'devbox'},
            {'kind': 'session', 'session_key': 'open:1:s0'},
            {'kind': 'session', 'session_key': 'open:1:sA'},
            {'kind': 'session', 'session_key': 'open:1:sB'},
        ]
        self.assertEqual(kmux_tree.restore_selection_idx(flat2, prev_sess, 2), 3)

        # Selected tab disappears -> falls back to parent session sB
        prev_tab = kmux_tree.selection_key_for_item(flat1[3])
        self.assertEqual(kmux_tree.restore_selection_idx(flat2, prev_tab, 0), 3)

    def test_per_host_remote_ws_cache_independent_ttl(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cache_p = os.path.join(td, 'remote_ws_cache.json')
            with mock.patch.object(mux_paths, 'remote_ws_cache_path', return_value=cache_p):
                kmux_tree.save_remote_ws_cache(
                    {'fresh': [{'id': 'w1'}], 'stale': [{'id': 'w2'}]},
                    {'fresh': 'ubuntu', 'stale': 'debian'},
                    fetched_at_by_host={'fresh': 1000.0, 'stale': 900.0},
                    now=1000.0,
                )
                ws_out, os_out, ts_out = kmux_tree.load_remote_ws_cache_detailed(now=1030.0)
        self.assertIn('fresh', ws_out)
        self.assertNotIn('stale', ws_out)
        self.assertEqual(ts_out.get('fresh'), 1000.0)
        self.assertEqual(os_out.get('fresh'), 'ubuntu')

    def test_in_memory_remote_cache_expires_on_refresh_tree(self) -> None:
        with mock.patch.object(kmux, 'discover_ssh_hosts', return_value=[]):
            ctrl = kmux._TuiController()
        try:
            now = time.time()
            ctrl.st.remote_ws_cache = {
                'fresh': [{'id': 'w1'}],
                'expired': [{'id': 'w2'}],
            }
            ctrl.st.remote_fetched_at = {
                'fresh': now,
                'expired': now - (kmux_tree.REMOTE_WS_CACHE_TTL + 10.0),
            }
            captured: dict[str, Any] = {}

            def _fake_query(**kw):
                captured['remote_ws_by_host'] = dict(kw.get('remote_ws_by_host') or {})
                return ([], None, None)

            with mock.patch.object(kmux, 'query_host_tree', side_effect=_fake_query):
                ctrl.refresh_tree(select_active=False)

            self.assertIn('fresh', captured['remote_ws_by_host'])
            self.assertNotIn('expired', captured['remote_ws_by_host'])
            self.assertNotIn('expired', ctrl.st.remote_ws_cache)
            self.assertNotIn('expired', ctrl.st.remote_fetched_at)
        finally:
            ctrl.wake.close()

    def test_probe_remote_hosts_passive_bounds_concurrency(self) -> None:
        active = 0
        peak = 0
        lock = threading.Lock()

        def _fake_probe(host: str):
            nonlocal active, peak
            with lock:
                active += 1
                if active > peak:
                    peak = active
            time.sleep(0.02)
            with lock:
                active -= 1
            return ([{'id': f'w_{host}'}], 'linux')

        hosts = [f'h{i}' for i in range(12)]
        with mock.patch.object(kmux_tree, 'list_remote_workspaces_passive', side_effect=_fake_probe):
            res = kmux_tree.probe_remote_hosts_passive(hosts, max_workers=3, timeout=5.0)
        self.assertEqual(len(res), 12)
        self.assertLessEqual(peak, 3)

    def test_controller_start_action_exception_and_gen_guard(self) -> None:
        with mock.patch.object(kmux, 'discover_ssh_hosts', return_value=[]):
            ctrl = kmux._TuiController()
        try:
            # 1. Exception in action clears busy_msg and sets error toast
            done = threading.Event()
            orig_notify = ctrl.notify

            def _notify_and_signal():
                orig_notify()
                if not ctrl.st.busy_msg:
                    done.set()

            ctrl.notify = _notify_and_signal
            ctrl.start_action('Exploding…', lambda: (_ for _ in ()).throw(RuntimeError('boom')), exit_on_ok=True)
            self.assertTrue(done.wait(timeout=2.0))
            self.assertEqual(ctrl.st.busy_msg, '')
            self.assertFalse(ctrl.st.should_exit)
            self.assertIn('boom', ctrl.st.toast)
            self.assertEqual(ctrl.st.toast_kind, 'err')

            # 2. Busy guard ignores navigation keys; ESC bumps action_gen and cancels stale worker
            gate = threading.Event()
            worker_done = threading.Event()

            def _slow():
                gate.wait(timeout=2.0)
                return (True, 'ok')

            ctrl.notify = orig_notify
            ctrl.st.tree_idx = 0
            ctrl.start_action('Working…', _slow, exit_on_ok=True)
            self.assertEqual(ctrl.st.busy_msg, 'Working…')
            gen_before = ctrl.st.action_gen

            # While busy, 'j' is ignored
            ctrl.handle_event('CHAR:j')
            self.assertEqual(ctrl.st.tree_idx, 0)

            # ESC cancels busy state & bumps action_gen
            ctrl.handle_event('ESC')
            self.assertEqual(ctrl.st.busy_msg, '')
            self.assertGreater(ctrl.st.action_gen, gen_before)

            # Release slow worker -> stale completion must NOT set should_exit=True
            gate.set()
            time.sleep(0.08)
            self.assertFalse(ctrl.st.should_exit)
        finally:
            ctrl.wake.close()

    def test_kitty_action_handles_timeout_cleanly(self) -> None:
        with mock.patch.dict(os.environ, {'KMUX_KITTY_TO': 'unix:/tmp/fake.sock'}), \
             mock.patch.object(kmux.subprocess, 'run', side_effect=subprocess.TimeoutExpired(['kitten'], 8.0)):
            ok, err = kmux._kitty_action(['reload_config'])
        self.assertFalse(ok)
        self.assertIn('timed out', err.lower())

    def test_context_sensitive_m_move_key_replaces_w(self) -> None:
        with mock.patch.object(kmux, 'discover_ssh_hosts', return_value=[]):
            ctrl = kmux._TuiController()
        st = ctrl.st
        st.view = 'tree'
        st.host = 'devbox'
        st.host_groups = [{
            'host': 'devbox',
            'sessions': [
                {
                    'kind': 'session', 'host': 'devbox', 'ws_id': 'w1', 'ws_name': 'dev', 'is_shpool': True,
                    'attached_here': True, 'snapshot_verified': True, 'os_wid': 1, 'win_num': 1,
                    'session_name': 'devbox:w1', 'session_key': 'devbox:w1',
                    'tabs': [{
                        'kind': 'tab', 'host': 'devbox', 'attached_here': True, 'snapshot_verified': True,
                        'os_wid': 1, 'session_name': 'devbox:w1', 'tab_id': 101, 'tab_idx': 0,
                        'title': 't1', 'panes_count': 1,
                    }],
                },
                {
                    'kind': 'session', 'host': 'devbox', 'ws_id': 'w2', 'ws_name': 'urs', 'is_shpool': True,
                    'attached_here': True, 'snapshot_verified': True, 'os_wid': 1, 'win_num': 1,
                    'session_name': 'devbox:w2', 'session_key': 'devbox:w2',
                    'tabs': [{
                        'kind': 'tab', 'host': 'devbox', 'attached_here': True, 'snapshot_verified': True,
                        'os_wid': 1, 'session_name': 'devbox:w2', 'tab_id': 102, 'tab_idx': 0,
                        'title': 't2', 'panes_count': 1,
                    }],
                },
            ],
        }]
        st.expanded_sessions.add('devbox:w1')
        try:
            items = st.filtered_tree()
            sess_idx = next(i for i, it in enumerate(items) if it.get('kind') == 'session' and it.get('ws_id') == 'w1')
            tab_idx = next(i for i, it in enumerate(items) if it.get('kind') == 'tab' and it.get('tab_id') == 101)

            # Pressing 'w' is unbound (stays in normal mode)
            st.tree_idx = sess_idx
            ctrl._handle_tree_event('CHAR:w')
            self.assertEqual(st.mode, 'normal')

            # Pressing 'm' on a session row enters move_win
            ctrl._handle_tree_event('CHAR:m')
            self.assertEqual(st.mode, 'move_win')
            self.assertEqual(st.target_ws_id, 'w1')

            # Pressing 'm' on a tab row enters move_tab
            st.mode = 'normal'
            st.tree_idx = tab_idx
            ctrl._handle_tree_event('CHAR:m')
            self.assertEqual(st.mode, 'move_tab')
            self.assertEqual(st.move_tab_id, 101)
            self.assertEqual([t['session_name'] for t in st.move_tab_targets], ['devbox:w2'])
        finally:
            ctrl.wake.close()


class TestS1AndS4Decomposition(unittest.TestCase):
    def test_kitten_is_thin_shim_with_all_handlers(self) -> None:
        with open(os.path.join(_PKG_DIR, 'kitten.py'), encoding='utf-8') as f:
            lines = f.readlines()
        self.assertLess(len(lines), 100)
        try:
            from kitty_mux import kitten as mux_kitten
        except ImportError:
            self.skipTest('requires Kitty runtime')
        required = {
            'vsplit', 'hsplit', 'split', 'split_full', 'nav', 'swap_pane',
            'close_pane', 'close_tab', 'new_tab', 'new_local_tab', 'goto_last_tab',
            'join_pane', 'break_pane', 'move_tab_to_session',
            'detach_workspace', 'cycle_workspace', 'prev_workspace',
            'attach_workspace', 'new_workspace', 'switch_session', 'detach_session',
            'reorder_session', 'set_session_color', 'move_workspace_os_window',
            'pick', 'find_tab', 'hotkeys', 'popup_shell', 'next_alert',
            'toggle_notify_mode', 'agent_slash', 'agent_prefix',
            'reset_ssh', 'save_session', 'link_picker',
            'toggle_bar', 'reload_config', 'copy_mode', 'copy_mode_search',
        }
        self.assertTrue(required.issubset(set(mux_kitten.ACTION_HANDLERS.keys())))

    def test_watcher_tick_step_isolates_and_logs_errors(self) -> None:
        try:
            from kitty_mux import watcher
        except ImportError:
            self.skipTest('requires Kitty runtime')
        ran: list[str] = []
        with mock.patch.object(watcher, 'log_error') as m_log:
            watcher._tick_step('bad', lambda: (_ for _ in ()).throw(RuntimeError('tick-boom')))
            watcher._tick_step('good', lambda: ran.append('ok'))
        self.assertEqual(ran, ['ok'])
        m_log.assert_called_once()
        self.assertIn('tick-boom', m_log.call_args[0][0])


if __name__ == '__main__':
    unittest.main()
