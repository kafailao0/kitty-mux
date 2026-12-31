"""Unit tests for `kmux-ctl attach` interactive workspace/tab/pane picker."""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import sys
import tempfile
import threading
import unittest
from typing import Any
from unittest import mock

_TESTS_DIR = os.path.dirname(os.path.realpath(__file__))
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)
import _bootstrap  # noqa: E402,F401

from kitty_mux import kmux_ctl

_ANSI_RE = re.compile(r'\x1b\[[0-9;?]*[A-Za-z]')


def _strip_ansi(s: str) -> str:
    return _ANSI_RE.sub('', s)


class TestKmuxCtlAttach(unittest.TestCase):
    def _seed_workspace_and_vars(self, td: str) -> tuple[str, str]:
        ws_dir = os.path.join(td, 'workspaces')
        pv_dir = os.path.join(td, 'pane-vars')
        os.makedirs(ws_dir, exist_ok=True)
        os.makedirs(pv_dir, exist_ok=True)

        ws_dev = {
            'id': 'w1',
            'name': 'dev',
            'active_tab_idx': 0,
            'tabs': [
                {
                    'title': '',
                    'active_pane_id': 1,
                    'panes': [
                        {'id': 1, 'shpool_session': 'kmux_w1_p1', 'cwd': '/work/api'},
                        {'id': 2, 'shpool_session': 'kmux_w1_p2', 'cwd': '/work/api', 'aux': True, 'aux_role': 'vcs'},
                    ],
                },
                {
                    'title': 'mail-dash',
                    'active_pane_id': 1,
                    'panes': [
                        {'id': 1, 'shpool_session': 'kmux_w1_p3', 'cwd': '/home/u', 'pin_icon': '󰇮'},
                    ],
                },
                {
                    'title': 'old-stopped',
                    'active_pane_id': 1,
                    'panes': [
                        {'id': 1, 'shpool_session': 'kmux_w1_p4', 'cwd': '/tmp'},
                    ],
                },
            ],
        }
        with open(os.path.join(ws_dir, 'w1.json'), 'w', encoding='utf-8') as f:
            json.dump(ws_dev, f)
        with open(os.path.join(pv_dir, 'kmux_w1_p1.json'), 'w', encoding='utf-8') as f:
            json.dump({'tab_name': 'backend-api'}, f)
        return ws_dir, pv_dir

    def test_collect_entries_filters_aux_and_stopped_and_includes_unmanaged(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws_dir, pv_dir = self._seed_workspace_and_vars(td)
            live_map = {
                'kmux_w1_p1': {'clients': 1, 'attached': True, 'pid': '101', 'cmd': '', 'cwd': '/work/api'},
                'kmux_w1_p2': {'clients': 1, 'attached': True, 'pid': '102', 'cmd': '', 'cwd': '/work/api'},
                'kmux_w1_p3': {'clients': 0, 'attached': False, 'pid': '103', 'cmd': '', 'cwd': '/home/u'},
                'scratch_shell': {'clients': 0, 'attached': False, 'pid': '109', 'cmd': '', 'cwd': '/var/log'},
            }
            proc_map = {
                'kmux_w1_p1': {'pid': 201, 'cwd': '/work/api', 'cmd': 'nvim'},
                'kmux_w1_p2': {'pid': 202, 'cwd': '/work/api', 'cmd': 'vcs_dash'},
                'kmux_w1_p3': {'pid': 203, 'cwd': '/home/u', 'cmd': 'mail-dash'},
                'scratch_shell': {'pid': 209, 'cwd': '/var/log', 'cmd': 'zsh'},
            }
            with mock.patch.dict(os.environ, {'KITTY_MUX_WORKSPACES_DIR': ws_dir, 'KITTY_MUX_PANE_VARS_DIR': pv_dir}), \
                 mock.patch.object(kmux_ctl, '_zmx_list_map', return_value=live_map), \
                 mock.patch.object(kmux_ctl, '_proc_session_info', return_value=proc_map):
                default_entries = kmux_ctl._collect_attach_entries(include_all=False)
                self.assertEqual([e['session'] for e in default_entries], ['kmux_w1_p1', 'kmux_w1_p3', 'scratch_shell'])
                self.assertEqual(default_entries[0]['tab_title'], 'backend-api')
                self.assertEqual(default_entries[0]['fg_cmd'], 'nvim')
                self.assertTrue(default_entries[0]['attached'])
                self.assertEqual(default_entries[1]['pin_icon'], '󰇮')
                self.assertFalse(default_entries[2]['managed'])
                self.assertEqual(default_entries[2]['ws_name'], 'unmanaged')

                all_entries = kmux_ctl._collect_attach_entries(include_all=True)
                self.assertEqual(
                    [e['session'] for e in all_entries],
                    ['kmux_w1_p1', 'kmux_w1_p2', 'kmux_w1_p3', 'kmux_w1_p4', 'scratch_shell'],
                )
                self.assertTrue(all_entries[1]['aux'])
                self.assertFalse(all_entries[3]['live'])

    def test_monorepo_duplicate_leaf_disambiguation_and_pinned_cmd_label(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws_dir = os.path.join(td, 'workspaces')
            pv_dir = os.path.join(td, 'pane-vars')
            os.makedirs(ws_dir, exist_ok=True)
            os.makedirs(pv_dir, exist_ok=True)
            ws_data = {
                'id': 'w9',
                'name': 'work',
                'tabs': [
                    {'title': '', 'panes': [{'id': 1, 'shpool_session': 'kmux_w9_p1', 'cwd': os.path.expanduser('~'), 'pin_icon': '󰇮', 'cmd': 'mail-dash'}]},
                    {'title': '', 'panes': [{'id': 1, 'shpool_session': 'kmux_w9_p2', 'cwd': '/repos/alpha/src'}]},
                    {'title': '', 'panes': [{'id': 1, 'shpool_session': 'kmux_w9_p3', 'cwd': '/repos/beta/src'}]},
                ],
            }
            with open(os.path.join(ws_dir, 'w9.json'), 'w', encoding='utf-8') as f:
                json.dump(ws_data, f)
            live_map = {
                'kmux_w9_p1': {'clients': 1, 'attached': True, 'pid': '1', 'cmd': '', 'cwd': os.path.expanduser('~')},
                'kmux_w9_p2': {'clients': 1, 'attached': True, 'pid': '2', 'cmd': '', 'cwd': '/repos/alpha/src'},
                'kmux_w9_p3': {'clients': 1, 'attached': True, 'pid': '3', 'cmd': '', 'cwd': '/repos/beta/src'},
            }
            proc_map = {
                'kmux_w9_p1': {'pid': 11, 'cwd': os.path.expanduser('~'), 'cmd': 'bash'},
                'kmux_w9_p2': {'pid': 12, 'cwd': '/repos/alpha/src', 'cmd': 'nvim'},
                'kmux_w9_p3': {'pid': 13, 'cwd': '/repos/beta/src', 'cmd': 'nvim'},
            }
            with mock.patch.dict(os.environ, {'KITTY_MUX_WORKSPACES_DIR': ws_dir, 'KITTY_MUX_PANE_VARS_DIR': pv_dir}), \
                 mock.patch.object(kmux_ctl, '_zmx_list_map', return_value=live_map), \
                 mock.patch.object(kmux_ctl, '_proc_session_info', return_value=proc_map):
                ents = kmux_ctl._collect_attach_entries()
                self.assertEqual([e['tab_title'] for e in ents], ['mail-dash', 'alpha', 'beta'])
                self.assertEqual(ents[0]['fg_cmd'], 'mail-dash')

    def test_fuzzy_filter_multi_token_and_ranking(self) -> None:
        entries = [
            {'ws_name': 'dev', 'tab_num': 1, 'tab_title': 'backend-api', 'fg_cmd': 'nvim', 'cwd': '/work/api', 'session': 'kmux_w1_p1', 'pin_icon': '', 'live': True},
            {'ws_name': 'dev', 'tab_num': 2, 'tab_title': 'mail-dash', 'fg_cmd': 'mail', 'cwd': '/home/u', 'session': 'kmux_w1_p3', 'pin_icon': '󰇮', 'live': True},
            {'ws_name': 'ops', 'tab_num': 1, 'tab_title': 'deploy', 'fg_cmd': 'bash', 'cwd': '/srv/deploy', 'session': 'kmux_w2_p1', 'pin_icon': '', 'live': True},
        ]
        # Empty query preserves original order
        self.assertEqual([e['session'] for e in kmux_ctl._filter_attach_entries(entries, '')], ['kmux_w1_p1', 'kmux_w1_p3', 'kmux_w2_p1'])
        # Multi-token AND
        m1 = kmux_ctl._filter_attach_entries(entries, 'dev nvim')
        self.assertEqual([e['session'] for e in m1], ['kmux_w1_p1'])
        # Fuzzy subsequence
        m2 = kmux_ctl._filter_attach_entries(entries, 'mldsh')
        self.assertEqual([e['session'] for e in m2], ['kmux_w1_p3'])
        # Exact session ID ranks #1
        m3 = kmux_ctl._filter_attach_entries(entries, 'kmux_w2_p1')
        self.assertEqual([e['session'] for e in m3], ['kmux_w2_p1'])
        # Non-matching query
        self.assertEqual(kmux_ctl._filter_attach_entries(entries, 'zzzzzz'), [])

    def test_exec_zmx_attach_strips_no_detach_key_and_sets_cwd_for_stopped(self) -> None:
        captured: list[tuple[Any, ...]] = []

        def _fake_run(cmd: list[str], **kw: Any) -> Any:
            captured.append((cmd, kw))
            return mock.Mock(returncode=0)

        with mock.patch.dict(os.environ, {'ZMX_NO_DETACH_KEY': '1'}), \
             mock.patch.object(kmux_ctl, '_find_zmx', return_value='/usr/bin/zmx'), \
             mock.patch.object(kmux_ctl.subprocess, 'run', side_effect=_fake_run), \
             mock.patch('sys.stderr', new_callable=io.StringIO):
            # Live pane: ZMX_NO_DETACH_KEY removed, cwd not forced
            rc1 = kmux_ctl._exec_zmx_attach({'ws_name': 'dev', 'tab_title': 'api', 'session': 'kmux_w1_p1', 'live': True, 'cwd': '/tmp'})
            self.assertEqual(rc1, 0)
            self.assertEqual(captured[0][0], ['/usr/bin/zmx', 'attach', 'kmux_w1_p1'])
            self.assertNotIn('ZMX_NO_DETACH_KEY', captured[0][1]['env'])
            self.assertIsNone(captured[0][1]['cwd'])

            # Stopped pane with existing dir: passes cwd so new shell starts in saved dir
            rc2 = kmux_ctl._exec_zmx_attach({'ws_name': 'dev', 'tab_title': 'old', 'session': 'kmux_w1_p4', 'live': False, 'cwd': '/tmp'})
            self.assertEqual(rc2, 0)
            self.assertEqual(captured[1][1]['cwd'], '/tmp')

    def test_cmd_attach_direct_query_once_loop_and_non_tty_errors(self) -> None:
        entries = [
            {'ws_name': 'dev', 'tab_num': 1, 'tab_title': 'backend-api', 'fg_cmd': 'nvim', 'cwd': '/work/api', 'session': 'kmux_w1_p1', 'pin_icon': '', 'live': True},
            {'ws_name': 'dev', 'tab_num': 2, 'tab_title': 'mail-dash', 'fg_cmd': 'mail', 'cwd': '/home/u', 'session': 'kmux_w1_p3', 'pin_icon': '󰇮', 'live': True},
        ]
        # 1. Direct unique query with --once attaches and exits without opening picker (also via 'a' alias)
        with mock.patch.object(kmux_ctl, '_collect_attach_entries', return_value=entries), \
             mock.patch.object(kmux_ctl, '_exec_zmx_attach', return_value=0) as m_att, \
             mock.patch.object(kmux_ctl, '_run_attach_picker') as m_pick:
            rc = kmux_ctl.main(['a', '--once', 'mail'])
            self.assertEqual(rc, 0)
            m_att.assert_called_once_with(entries[1])
            m_pick.assert_not_called()

        # 2. Loop mode: after detaching from direct match, opens picker selecting that session, attaches 2nd pick, then quits
        picker_calls: list[dict[str, Any]] = []
        picker_results = [(entries[0], False), (None, False)]

        def _fake_picker(_ents: Any, **kw: Any) -> tuple[Any, bool]:
            picker_calls.append(kw)
            return picker_results.pop(0)

        with mock.patch.object(kmux_ctl, '_collect_attach_entries', return_value=entries), \
             mock.patch.object(kmux_ctl, '_exec_zmx_attach', return_value=0) as m_att, \
             mock.patch.object(kmux_ctl, '_run_attach_picker', side_effect=_fake_picker), \
             mock.patch.object(sys.stdin, 'isatty', return_value=True), \
             mock.patch.object(sys.stdout, 'isatty', return_value=True):
            rc = kmux_ctl.cmd_attach(argparse.Namespace(query=['mail'], all=False, once=False, no_preview=False))
            self.assertEqual(rc, 0)
            self.assertEqual([c.args[0]['session'] for c in m_att.call_args_list], ['kmux_w1_p3', 'kmux_w1_p1'])
            self.assertEqual(picker_calls[0]['select_session'], 'kmux_w1_p3')
            self.assertEqual(picker_calls[1]['select_session'], 'kmux_w1_p1')

        # 3. Ambiguous query on non-TTY prints matches and returns 1
        err_buf = io.StringIO()
        with mock.patch.object(kmux_ctl, '_collect_attach_entries', return_value=entries), \
             mock.patch.object(sys.stdin, 'isatty', return_value=False), \
             mock.patch.object(sys.stdout, 'isatty', return_value=False), \
             mock.patch('sys.stderr', err_buf):
            rc = kmux_ctl.cmd_attach(argparse.Namespace(query=['dev'], all=False, once=False, no_preview=False))
            self.assertEqual(rc, 1)
            self.assertIn('ambiguous query', err_buf.getvalue())

    def test_decode_bytes_and_render_responsive_layouts(self) -> None:
        evs, rem = kmux_ctl._decode_attach_bytes(b'\x1b[A\x1b[B\x1b[<0;12;5M\x1b[<64;1;1M\t\r\x01\x12ab')
        self.assertEqual(rem, b'')
        self.assertEqual(evs, ['UP', 'DOWN', 'MOUSE_CLICK:12:5', 'WHEEL_UP', 'TAB', 'ENTER', 'CTRL_A', 'CTRL_R', 'CHAR:a', 'CHAR:b'])

        entries = [
            {
                'ws_id': 'w1', 'ws_name': 'dev', 'managed': True, 'tab_idx': 0, 'tab_num': 1,
                'pane_idx': 0, 'pane_count': 1, 'tab_title': 'backend-api', 'session': 'kmux_w1_p1',
                'cwd': '/work/api', 'short_cwd': '/work/api', 'fg_cmd': 'nvim', 'pin_icon': '󰇮',
                'aux': False, 'aux_role': '', 'live': True, 'attached': True, 'clients': 1, 'is_current': False,
            },
            {
                'ws_id': '', 'ws_name': 'unmanaged', 'managed': False, 'tab_idx': 0, 'tab_num': 0,
                'pane_idx': 0, 'pane_count': 1, 'tab_title': 'scratch', 'session': 'scratch',
                'cwd': '/tmp', 'short_cwd': '/tmp', 'fg_cmd': 'zsh', 'pin_icon': '',
                'aux': False, 'aux_role': '', 'live': True, 'attached': False, 'clients': 0, 'is_current': False,
            },
        ]

        # Wide side-by-side layout (120x30)
        frame_w, _sc, rmap_w, fbox_w = kmux_ctl._render_attach_tui(
            entries, total_count=2, query='', sel_idx=0, scroll=0, cols=120, lines=30,
            preview_on=True, include_all=False, preview_status='ready', preview_lines=['$ pytest', '286 passed'],
        )
        plain_w = _strip_ansi(frame_w)
        self.assertIn('kmux attach', plain_w)
        self.assertIn('backend-api', plain_w)
        self.assertIn('286 passed', plain_w)
        self.assertEqual(set(rmap_w.values()), {0, 1})
        self.assertIn('preview', fbox_w)
        self.assertIn('quit', fbox_w)
        for line in plain_w.split('\r\n'):
            self.assertLessEqual(kmux_ctl._disp_width(line), 120)

        # Portrait phone stacked layout (52x26)
        frame_p, _sc, rmap_p, _fbox_p = kmux_ctl._render_attach_tui(
            entries, total_count=2, query='dev', sel_idx=0, scroll=0, cols=52, lines=26,
            preview_on=True, include_all=True, preview_status='ready', preview_lines=['hello phone'],
        )
        plain_p = _strip_ansi(frame_p)
        self.assertIn('hello phone', plain_p)
        self.assertIn('ALL', plain_p)
        self.assertIn(0, rmap_p.values())
        for line in plain_p.split('\r\n'):
            self.assertLessEqual(kmux_ctl._disp_width(line), 52)

        # Ultra-narrow list-only layout (38x14)
        frame_n, _sc, _rmap_n, _fbox_n = kmux_ctl._render_attach_tui(
            entries, total_count=2, query='', sel_idx=0, scroll=0, cols=38, lines=14,
            preview_on=False, include_all=False, preview_status='empty', preview_lines=[],
        )
        for line in _strip_ansi(frame_n).split('\r\n'):
            self.assertLessEqual(kmux_ctl._disp_width(line), 38)

    def test_preview_cache_async_fetch_and_fallback(self) -> None:
        ready = threading.Event()
        cache = kmux_ctl._AttachPreviewCache(ready.set)
        calls: list[list[str]] = []

        def _fake_run(cmd: list[str], **_kw: Any) -> Any:
            calls.append(cmd)
            if '--screen' in cmd:
                return mock.Mock(returncode=1, stdout='', stderr='unknown flag')
            return mock.Mock(returncode=0, stdout='\x1b[32mline1\x1b[0m\nline2\n\n', stderr='')

        with mock.patch.object(kmux_ctl, '_find_zmx', return_value='/usr/bin/zmx'), \
             mock.patch.object(kmux_ctl.subprocess, 'run', side_effect=_fake_run):
            cache.request('kmux_w1_p1')
            self.assertTrue(ready.wait(timeout=2.0))
            st, lines = cache.get('kmux_w1_p1')
            self.assertEqual(st, 'ready')
            self.assertEqual(lines, ['line1', 'line2'])
            self.assertEqual(len(calls), 2)
            cache.clear('kmux_w1_p1')
            st2, _ = cache.get('kmux_w1_p1')
            self.assertEqual(st2, 'miss')

    def test_bare_kmux_defaults_to_attach_on_tty_and_help_on_non_tty(self) -> None:
        with mock.patch.object(sys.stdin, 'isatty', return_value=True), \
             mock.patch.object(sys.stdout, 'isatty', return_value=True), \
             mock.patch.object(kmux_ctl, 'cmd_attach', return_value=0) as m_att:
            self.assertEqual(kmux_ctl.main([]), 0)
            m_att.assert_called_once()

        out_buf = io.StringIO()
        with mock.patch.object(sys.stdin, 'isatty', return_value=False), \
             mock.patch.object(sys.stdout, 'isatty', return_value=False), \
             mock.patch('sys.stdout', out_buf):
            self.assertEqual(kmux_ctl.main([]), 2)
            self.assertIn('usage: kmux', out_buf.getvalue())

    def test_install_cli_local_replaces_legacy_symlink_without_clobbering_kmux_py(self) -> None:
        from kitty_mux import kmux

        with tempfile.TemporaryDirectory() as td:
            fake_home = td
            bin_dir = os.path.join(fake_home, '.local', 'bin')
            os.makedirs(bin_dir, exist_ok=True)
            # Simulate pre-existing legacy `~/.local/bin/kmux -> <dummy_kmux_py>` and stale `kmux-ctl` symlink
            dummy_kmux_py = os.path.join(fake_home, 'dummy_kmux.py')
            with open(dummy_kmux_py, 'w', encoding='utf-8') as f:
                f.write('# ORIGINAL KMUX PY\n')
            os.symlink(dummy_kmux_py, os.path.join(bin_dir, 'kmux'))
            os.symlink('kmux', os.path.join(bin_dir, 'kmux-ctl'))
            # Simulate stale ~/.agents/skills/kmux-ctl/
            stale_skill = os.path.join(fake_home, '.agents', 'skills', 'kmux-ctl')
            os.makedirs(stale_skill, exist_ok=True)
            with open(os.path.join(stale_skill, 'SKILL.md'), 'w', encoding='utf-8') as f:
                f.write('old')

            with mock.patch.dict(os.environ, {'HOME': fake_home}), \
                 mock.patch('sys.stdout', new_callable=io.StringIO):
                kmux.cmd_install_ctl('local')

            # Legacy target file MUST NOT have been clobbered!
            with open(dummy_kmux_py, encoding='utf-8') as f:
                self.assertEqual(f.read(), '# ORIGINAL KMUX PY\n')
            kmux_bin = os.path.join(bin_dir, 'kmux')
            self.assertTrue(os.path.isfile(kmux_bin))
            self.assertFalse(os.path.islink(kmux_bin))
            # Stale `kmux-ctl` symlink must be removed cleanly
            self.assertFalse(os.path.lexists(os.path.join(bin_dir, 'kmux-ctl')))
            ui_link = os.path.join(bin_dir, 'kmux-ui')
            self.assertTrue(os.path.islink(ui_link))
            self.assertEqual(os.path.basename(os.path.realpath(ui_link)), 'kmux.py')
            self.assertTrue(os.path.isfile(os.path.join(fake_home, '.agents', 'skills', 'kmux', 'SKILL.md')))
            self.assertFalse(os.path.exists(stale_skill))

    def test_proc_session_info_linux_uses_tpgid_and_ignores_detached_daemon_children(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            proc_root = os.path.join(td, 'proc')
            cwd_app = os.path.join(td, 'work_app')
            cwd_other = os.path.join(td, 'work_other')
            cwd_idle = os.path.join(td, 'work_idle')
            cwd_legacy = os.path.join(td, 'work_legacy')
            for d in (proc_root, cwd_app, cwd_other, cwd_idle, cwd_legacy):
                os.makedirs(d, exist_ok=True)

            def _add_proc(
                pid: int,
                comm: str,
                ppid: int,
                pgrp: int,
                tty_nr: int,
                tpgid: int,
                cwd: str,
                env_sess: str = '',
            ) -> None:
                pdir = os.path.join(proc_root, str(pid))
                os.makedirs(pdir, exist_ok=True)
                with open(os.path.join(pdir, 'stat'), 'w', encoding='utf-8') as f:
                    f.write(f'{pid} ({comm}) S {ppid} {pgrp} {pgrp} {tty_nr} {tpgid} 0\n')
                with open(os.path.join(pdir, 'comm'), 'w', encoding='utf-8') as f:
                    f.write(f'{comm}\n')
                os.symlink(cwd, os.path.join(pdir, 'cwd'))
                raw_env = f'ZMX_SESSION={env_sess}\x00'.encode('utf-8') if env_sess else b'PATH=/usr/bin\x00'
                with open(os.path.join(pdir, 'environ'), 'wb') as f:
                    f.write(raw_env)

            # Session p1: shell(100) -> subshell(110) -> agent(120, fg leader) -> helper(125, same pgrp)
            _add_proc(100, 'fish', 1, 100, 34817, 120, cwd_idle, 'kmux_w1_p1')
            _add_proc(110, 'fish', 100, 110, 34817, 120, cwd_app, 'kmux_w1_p1')
            _add_proc(120, 'agent', 110, 120, 34817, 120, cwd_app, 'kmux_w1_p1')
            _add_proc(125, 'helper', 120, 120, 34817, 120, cwd_app, 'kmux_w1_p1')

            # Detached daemon(200) that inherited ZMX_SESSION=kmux_w1_p1 and spawned worker(900) on another PTY
            _add_proc(200, 'daemon', 1, 200, 0, -1, cwd_idle, 'kmux_w1_p1')
            _add_proc(900, 'python', 200, 900, 34820, 900, cwd_other, 'kmux_w1_p1')

            # Session p2: idle shell at prompt (tpgid == spgrp)
            _add_proc(300, 'zsh', 1, 300, 34818, 300, cwd_idle, 'kmux_w1_p2')

            # Session p3: legacy zmx row with no pid -> uses environ fallback, skipping detached tty_nr == 0
            _add_proc(400, 'nvim', 399, 400, 34819, 400, cwd_legacy, 'kmux_w1_p3')
            _add_proc(950, 'bg-daemon', 1, 950, 0, -1, cwd_other, 'kmux_w1_p3')

            live = {
                'kmux_w1_p1': {'clients': 1, 'attached': True, 'pid': '100', 'cmd': '', 'cwd': cwd_idle},
                'kmux_w1_p2': {'clients': 1, 'attached': True, 'pid': '300', 'cmd': '', 'cwd': cwd_idle},
                'kmux_w1_p3': {'clients': 1, 'attached': True, 'pid': '', 'cmd': '', 'cwd': cwd_idle},
            }
            info = kmux_ctl._proc_session_info_linux(live, proc_root=proc_root)

            # p1 resolves to foreground group leader `agent` (120), NOT helper (125) or daemon child (900)
            self.assertEqual(info['kmux_w1_p1'], {'pid': 120, 'cwd': cwd_app, 'cmd': 'agent'})
            # p2 resolves to idle shell
            self.assertEqual(info['kmux_w1_p2'], {'pid': 300, 'cwd': cwd_idle, 'cmd': 'zsh'})
            # p3 falls back to environ scan for TTY process (400), ignoring detached daemon (950)
            self.assertEqual(info['kmux_w1_p3'], {'pid': 400, 'cwd': cwd_legacy, 'cmd': 'nvim'})


if __name__ == '__main__':
    unittest.main()
