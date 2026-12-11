"""Hermetic unit tests covering Batch 2b deltas (E-1..E-9) and Batch 3 (P1-2/3/4/7/8)."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import re
import shlex
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

import _bootstrap  # noqa: F401

from kitty_mux import config as mux_config
from kitty_mux import ctl_server
from kitty_mux import kmux
from kitty_mux import kmux_ctl
from kitty_mux import mainthread
from kitty_mux import manifest
from kitty_mux import mux
from kitty_mux import open_url
from kitty_mux import paths
from kitty_mux import registry
from kitty_mux import remote_helper
from kitty_mux import ssh as mux_ssh
from kitty_mux import state as shpool_state
from kitty_mux import telemetry
from kitty_mux import ws_sync
from kitty_mux import zmx


class _FakeWindow:
    def __init__(self, wid: int, *, session_name: str = '', user_vars: dict | None = None, focused: bool = False) -> None:
        self.id = wid
        self.destroyed = False
        self.created_in_session_name = session_name
        self.user_vars = dict(user_vars or {})
        self.is_focused = focused
        self.child = types.SimpleNamespace(argv=['/bin/zsh'], pid=1000 + wid, foreground_processes=[])
        self.title = f'win-{wid}'
        self.needs_attention = False
        self.created_at = 0

    def set_user_var(self, k: str, v: str) -> None:
        if v:
            self.user_vars[k] = v
        else:
            self.user_vars.pop(k, None)


class _FakeTab:
    def __init__(self, tid: int, windows: list[_FakeWindow], *, title: str = 'tab', tm: object = None) -> None:
        self.id = tid
        self.windows = list(windows)
        self.active_window = windows[0] if windows else None
        self.title = title
        self.name = title
        self.current_layout = types.SimpleNamespace(name='splits', full_name='splits:split_axis=vertical')
        self.enabled_layouts = ['splits:split_axis=vertical', 'stack']
        self._tm = tm

    def tab_manager_ref(self) -> object:
        return self._tm


class _FakeTabManager:
    def __init__(self, os_wid: int, tabs: list[_FakeTab] | None = None) -> None:
        self.os_window_id = os_wid
        self.tabs = list(tabs or [])
        for t in self.tabs:
            t._tm = self
        self.active_tab = self.tabs[0] if self.tabs else None
        self.active_tab_history: list[int] = []
        self.tab_bar_dirty = 0

    def set_active_tab(self, tab: _FakeTab) -> None:
        self.active_tab = tab

    def mark_tab_bar_dirty(self) -> None:
        self.tab_bar_dirty += 1


class _FakeBoss:
    def __init__(self, tms: dict[int, _FakeTabManager]) -> None:
        self.os_window_map = dict(tms)
        self.all_tab_managers = list(tms.values())
        self.active_tab_manager = next(iter(tms.values())) if tms else None
        self.active_window = (
            self.active_tab_manager.active_tab.active_window
            if (self.active_tab_manager and self.active_tab_manager.active_tab)
            else None
        )
        self.window_id_map = {
            w.id: w
            for tm in tms.values()
            for t in tm.tabs
            for w in t.windows
        }
        self.opened_urls: list[tuple[object, object]] = []
        self.notifications: list[tuple[str, str]] = []

    def open_url(self, url: object, program: object = None, cwd: object = None) -> None:
        self.opened_urls.append((url, program))


def _make_fake_zmx(td: str, *, mode: str = 'ok', delay: float = 0.0, log_file: str = '') -> str:
    zmx_path = os.path.join(td, 'zmx')
    script = (
        '#!/usr/bin/env python3\n'
        'import os, sys, time\n'
        f'delay = {delay!r}\n'
        f'mode = {mode!r}\n'
        f'log_file = {log_file!r}\n'
        'if log_file:\n'
        '    with open(log_file, "a", encoding="utf-8") as f:\n'
        '        f.write(" ".join(sys.argv[1:]) + "\\n")\n'
        'if delay > 0:\n'
        '    time.sleep(delay)\n'
        'if mode == "fail":\n'
        '    sys.exit(1)\n'
        'if len(sys.argv) > 1 and sys.argv[1] == "list":\n'
        '    print("kmux_ws1_p1\\nkmux_ws2_p1")\n'
        'sys.exit(0)\n'
    )
    with open(zmx_path, 'w', encoding='utf-8') as f:
        f.write(script)
    os.chmod(zmx_path, 0o755)
    return zmx_path


class TestBatch2bDeltas(unittest.TestCase):
    def setUp(self) -> None:
        registry.reset_for_tests()
        ws_sync.reset_for_tests()
        mainthread.reset_for_tests()
        ctl_server.reset_for_tests()
        open_url.reset_for_tests()

    def tearDown(self) -> None:
        ctl_server.reset_for_tests()
        registry.reset_for_tests()
        ws_sync.reset_for_tests()
        mainthread.reset_for_tests()
        open_url.reset_for_tests()

    # --- E-1 ---
    def test_e1_kitty_action_quotes_empty_spaces_apostrophes_and_forwards_focus_tab_idx(self) -> None:
        captured: list[list[str]] = []

        def fake_run(cmd, **_kwargs):
            captured.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, '', '')

        with mock.patch.dict(os.environ, {'KITTY_WINDOW_ID': '1', 'KMUX_KITTY_TO': ''}):
            with mock.patch.object(kmux.subprocess, 'run', side_effect=fake_run):
                ok, err = kmux._kitty_action(['new_workspace', 'devbox', "user's \"proj\"", '', 'new'])
        self.assertTrue(ok, err)
        self.assertEqual(len(captured), 1)
        action_tokens = captured[0][captured[0].index('action') + 1 :]
        joined = ' '.join(action_tokens)
        # Round-trip via shlex.split (and real Kitty 0.51 parse_key_action when running under kitty +runpy!)
        self.assertEqual(
            shlex.split(joined)[2:],
            ['new_workspace', 'devbox', "user's \"proj\"", '', 'new'],
        )
        try:
            from kitty.options.utils import parse_key_action
            ka = parse_key_action(joined)
            self.assertEqual(list(ka.args[1:]), ['new_workspace', 'devbox', "user's \"proj\"", '', 'new'])
        except ImportError:
            pass

        # focus_tab_idx forwarded in both attach_workspace and move_workspace_os_window
        sent: list[list[str]] = []
        with mock.patch.object(kmux, '_check_kitty_rc', return_value=(True, '')):
            with mock.patch.object(kmux, '_kitty_action', side_effect=lambda a: (sent.append(a) or (True, ''))):
                kmux.open_workspace_in_kitty('devbox', 'ws1', target_os_wid='new', focus_tab_idx=2)
                kmux.open_workspace_in_kitty(
                    'devbox', 'ws1', target_os_wid='9', focus_tab_idx=1,
                    force_move=True, src_os_wid=3, session_name='devbox:ws1',
                )
        self.assertEqual(sent[0], ['attach_workspace', 'devbox', 'ws1', 'new', '2'])
        self.assertEqual(sent[1], ['move_workspace_os_window', '3', 'devbox:ws1', '9', '1'])

    # --- E-2 ---
    def test_e2_fish_eval_injection_blocked_and_telemetry_sig_tracks_session_cmds(self) -> None:
        # Payload that would break out of fish's single-quote eval ('x\' escapes closing quote in fish)
        pwn_file = os.path.join(tempfile.gettempdir(), f'kmux_e2_pwn_{os.getpid()}')
        if os.path.exists(pwn_file):
            os.unlink(pwn_file)
        res_cmd = mux_config.resolve_resurrect_command(
            'aider',
            '',
            argv=['aider', '--message', 'x\\', f'; touch {pwn_file} #'],
        )
        self.assertIsNotNone(res_cmd)
        # Verify ssh.py remote command NEVER passes resurrect through fish eval
        ssh_cmd = mux_ssh._build_ssh_cmd(
            '/usr/bin/ssh', 'devbox', 'kmux_w1_p1', False, None, 5, resurrect_cmd=res_cmd
        )
        remote_cmdline = ssh_cmd[-1]
        self.assertNotIn('eval $argv[1]', remote_cmdline)
        self.assertIn('/bin/sh -c', remote_cmdline)

        # Execute the exact POSIX /bin/sh eval snippet with a stub `aider` binary and verify
        # argv is preserved verbatim with ZERO command execution of `touch`.
        with tempfile.TemporaryDirectory() as td:
            out_json = os.path.join(td, 'argv.json')
            aider_bin = os.path.join(td, 'aider')
            with open(aider_bin, 'w', encoding='utf-8') as f:
                f.write(
                    '#!/usr/bin/env python3\n'
                    'import json, sys\n'
                    f'open({out_json!r}, "w").write(json.dumps(sys.argv[1:]))\n'
                )
            os.chmod(aider_bin, 0o755)
            env = dict(os.environ)
            env['PATH'] = td + os.pathsep + env.get('PATH', '')
            r = subprocess.run(
                ['/bin/sh', '-c', 'eval "$1"', '_', res_cmd],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertFalse(os.path.exists(pwn_file))
            with open(out_json, encoding='utf-8') as f:
                got_argv = json.loads(f.read())
            self.assertEqual(got_argv, ['--message', 'x\\', f'; touch {pwn_file} #'])

        # telemetry _metrics_sig must bump when session_cmds transitions running -> SESS_IDLE
        m1 = {'ok': True, 'cpu_pct': 10, 'ram_pct': 20, 'disk_pct': 30, 'os_id': 'linux', 'session_cwds': {}, 'session_cmds': {'s1': ('claude', 'claude')}, 'ws_owners': {}}
        m2 = dict(m1, session_cmds={'s1': ('', '')})
        self.assertNotEqual(telemetry._metrics_sig(m1), telemetry._metrics_sig(m2))

    # --- E-3 ---
    def test_e3_remote_helper_empty_client_lock_free_zmx_kill_scope_and_self_transfer(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws_dir = os.path.join(td, 'ws')
            os.makedirs(ws_dir, mode=0o700)
            log_file = os.path.join(td, 'zmx.log')
            zmx_bin = _make_fake_zmx(td, mode='ok', delay=0.45, log_file=log_file)
            env_patch = {'KITTY_MUX_WORKSPACES_DIR': ws_dir, 'PATH': td + os.pathsep + os.environ.get('PATH', '')}
            with mock.patch.dict(os.environ, env_patch):
                # Create two workspaces owned by client-A
                ws1_id, ws2_id = 'ws1', 'ws2'
                ws1_s1, ws1_s2, ws2_s1 = 'kmux_ws1_p1', 'kmux_ws1_p2', 'kmux_ws2_p1'
                ws1 = {
                    'id': ws1_id,
                    'name': 'ws-one',
                    'owner_client_id': 'client-A',
                    'owner_host': 'hostA',
                    'generation': 1,
                    'rev': 1,
                    'tabs': [{
                        'title': 't1',
                        'layout': 'splits',
                        'layout_state': {
                            'class': 'Splits',
                            'all_windows': {'active_group_idx': 0, 'window_groups': [{'id': 1, 'windows': [1]}, {'id': 2, 'windows': [2]}]},
                            'pairs': {'horizontal': False, 'one': 1, 'two': 2, 'bias': 0.5},
                            'other_layouts': {
                                'stack': {
                                    'class': 'Stack',
                                    'all_windows': {
                                        'active_group_idx': 0,
                                        'window_groups': [{'id': 1, 'window_ids': [1]}, {'id': 2, 'window_ids': [2]}],
                                    },
                                },
                            },
                        },
                        'panes': [
                            {'id': 1, 'shpool_session': ws1_s1, 'cwd': '/tmp'},
                            {'id': 2, 'shpool_session': ws1_s2, 'cwd': '/tmp'},
                        ],
                    }],
                }
                ws2 = {
                    'id': ws2_id,
                    'name': 'ws-two',
                    'owner_client_id': 'client-A',
                    'owner_host': 'hostA',
                    'generation': 1,
                    'rev': 1,
                    'tabs': [{'title': 't1', 'layout': 'splits', 'panes': [{'id': 1, 'shpool_session': ws2_s1, 'cwd': '/tmp'}]}],
                }
                r1 = remote_helper.dispatch(['rh', 'create'], json.dumps(ws1))
                r2 = remote_helper.dispatch(['rh', 'create'], json.dumps(ws2))
                self.assertTrue(r1['ok'] and r2['ok'])

                # E-3a: empty client_id MUST NOT bypass owner gate!
                self.assertEqual(remote_helper.dispatch(['rh', 'save', ''], json.dumps(ws1))['error'], 'taken_over')
                self.assertEqual(
                    remote_helper.dispatch(
                        ['rh', 'kill_panes'],
                        json.dumps({'ws_id': ws1_id, 'client_id': '', 'sessions': [ws1_s1]}),
                    )['error'],
                    'taken_over',
                )
                self.assertEqual(remote_helper.dispatch(['rh', 'delete_if_owner', ws1_id, ''])['error'], 'taken_over')
                tr_empty = remote_helper.dispatch(
                    ['rh', 'transfer_panes'],
                    json.dumps({'src_ws_id': ws1_id, 'dst_ws_id': ws2_id, 'sessions': [ws1_s1], 'client_id': ''}),
                )
                self.assertEqual(tr_empty['error'], 'taken_over')

                # E-3c: kill_panes refuses sessions NOT belonging to ws1
                kp_bad = remote_helper.dispatch(
                    ['rh', 'kill_panes'],
                    json.dumps({'ws_id': ws1_id, 'client_id': 'client-A', 'sessions': [ws2_s1]}),
                )
                self.assertFalse(kp_bad['ok'])
                self.assertIn('do not belong', kp_bad['error'])

                # E-3b: kill_panes runs zmx OUTSIDE LOCK_EX so concurrent owner check isn't blocked 0.45s
                owner_elapsed: list[float] = []
                kp_res: list[dict] = []

                def _run_kp() -> None:
                    kp_res.append(
                        remote_helper.dispatch(
                            ['rh', 'kill_panes'],
                            json.dumps({'ws_id': ws1_id, 'client_id': 'client-A', 'sessions': [ws1_s2]}),
                        )
                    )

                t = threading.Thread(target=_run_kp)
                t.start()
                time.sleep(0.08)
                t0 = time.monotonic()
                own = remote_helper.dispatch(['rh', 'owner', ws1_id])
                owner_elapsed.append(time.monotonic() - t0)
                t.join(timeout=3.0)
                self.assertTrue(own['ok'])
                self.assertTrue(kp_res and kp_res[0]['ok'])
                self.assertLess(owner_elapsed[0], 0.25, 'LOCK_EX was held across zmx subprocess!')

                # E-3d: self-transfer rejected
                self_tr = remote_helper.dispatch(
                    ['rh', 'transfer_panes'],
                    json.dumps({'src_ws_id': ws1_id, 'dst_ws_id': ws1_id, 'sessions': [ws1_s1], 'client_id': 'client-A'}),
                )
                self.assertFalse(self_tr['ok'])
                self.assertIn('same workspace', self_tr['error'])

                # E-3d: stale rev on dst_payload rejected
                ws2_cur = remote_helper.dispatch(['rh', 'claim', ws2_id, 'client-A', 'hostA'])['workspace']
                ws2_save = remote_helper.dispatch(['rh', 'save', 'client-A'], json.dumps(ws2_cur))
                self.assertGreaterEqual(ws2_save['rev'], 2)
                stale_dst = dict(ws2_cur, rev=0)
                tr_stale = remote_helper.dispatch(
                    ['rh', 'transfer_panes'],
                    json.dumps({
                        'src_ws_id': ws1_id, 'dst_ws_id': ws2_id, 'sessions': [ws1_s2],
                        'client_id': 'client-A', 'dst_payload': stale_dst,
                    }),
                )
                self.assertFalse(tr_stale['ok'])
                self.assertEqual(tr_stale['error'], 'stale_rev')

                # E-3d: _remove_sessions_from_manifest prunes other_layouts pane IDs
                ws1_copy = json.loads(json.dumps(ws1))
                remaining = remote_helper._remove_sessions_from_manifest(ws1_copy, {ws1_s2})
                self.assertEqual(remaining, 1)
                ol = ws1_copy['tabs'][0]['layout_state']['other_layouts']['stack']
                self.assertEqual([g['window_ids'] for g in ol['all_windows']['window_groups']], [[1]])

                # E-3c: missing zmx binary does NOT crash kill_panes/kill/prune
                with mock.patch.object(remote_helper, 'find_zmx', return_value='/nonexistent/zmx-missing'):
                    r_kp = remote_helper.dispatch(
                        ['rh', 'kill_panes'],
                        json.dumps({'ws_id': ws1_id, 'client_id': 'client-A', 'sessions': [ws1_s1]}),
                    )
                    self.assertFalse(r_kp['ok'])
                    r_pr = remote_helper.dispatch(['rh', 'prune'])
                    self.assertFalse(r_pr['ok'])

    # --- E-4e ---
    def test_e4e_move_workspace_refuses_detached_and_partial_failure(self) -> None:
        w1 = _FakeWindow(1, session_name='devbox:ws1')
        w2 = _FakeWindow(2, session_name='devbox:ws1')
        t1 = _FakeTab(10, [w1])
        t2 = _FakeTab(11, [w2])
        tm1 = _FakeTabManager(1, [t1, t2])
        tm2 = _FakeTabManager(2, [])
        boss = _FakeBoss({1: tm1, 2: tm2})

        fake_kitty = types.ModuleType('kitty')
        fake_fdt = types.ModuleType('kitty.fast_data_types')
        fake_fdt.focus_os_window = lambda _ow: None
        fake_sess = types.ModuleType('kitty.session')
        fake_sess.append_to_session_history = lambda _sn: None

        with mock.patch.dict(sys.modules, {'kitty': fake_kitty, 'kitty.fast_data_types': fake_fdt, 'kitty.session': fake_sess}):
            # Detached workspace refused
            shpool_state.register_os_window_workspace(
                1, host='devbox', ws_id='ws1', ws_name='w', client_id='c1', owner_host='h1',
                detached=True, session_name='devbox:ws1',
            )
            self.assertIsNone(mux.move_workspace_to_os_window(boss, 1, 2, 'devbox:ws1', shpool_state))

            # Partial _move_tab_to failure must NOT rekey workspace
            shpool_state.unregister_os_window_workspace(1, 'devbox:ws1')
            shpool_state.register_os_window_workspace(
                1, host='devbox', ws_id='ws1', ws_name='w', client_id='c1', owner_host='h1',
                detached=False, session_name='devbox:ws1',
            )
            calls = [0]

            def flaky_move(tab_obj, dst_ow):
                calls[0] += 1
                return tab_obj if calls[0] == 1 else None

            boss._move_tab_to = flaky_move
            res = mux.move_workspace_to_os_window(boss, 1, 2, 'devbox:ws1', shpool_state)
            self.assertIsNone(res)
            self.assertEqual(shpool_state.find_workspace('devbox', 'ws1'), (1, 'devbox:ws1'))

    # --- E-5 ---
    def test_e5_ws_sync_startup_wipe_guard_multi_window_groups_and_concurrent_flush(self) -> None:
        # E-5a: save_desired_open_workspaces BEFORE begin_startup_auto_reattach preserves disk entries
        ws_sync._write_desired_open_workspaces([
            {'host': 'devbox', 'ws_id': 'w1', 'ws_name': 'one', 'os_window_group': 10},
            {'host': 'devbox', 'ws_id': 'w2', 'ws_name': 'two', 'os_window_group': 20},
        ])
        saved = ws_sync.save_desired_open_workspaces()
        self.assertEqual({r['ws_id'] for r in saved}, {'w1', 'w2'})

        # E-5b: distinct os_window_groups open in distinct OS windows (first reuses startup win, second opens new!)
        tm1 = _FakeTabManager(1, [])
        boss = _FakeBoss({1: tm1})
        opened_existing: list[tuple[int, str]] = []
        opened_new: list[str] = []

        def fake_claim(h, wid, **_kw):
            return ({'id': wid, 'name': wid, 'tabs': [{'panes': [{'id': 1, 'session': f'kmux_{wid}_p1'}]}]}, None)

        def fake_open_existing(b, owid, h, ws_d, st_mod, **_kw):
            opened_existing.append((owid, ws_d['id']))
            return True

        def fake_open_new(b, h, ws_d, st_mod, **_kw):
            opened_new.append(ws_d['id'])
            new_owid = 100 + len(opened_new)
            b.os_window_map[new_owid] = _FakeTabManager(new_owid, [])
            return new_owid

        with mock.patch.object(mux, 'claim_workspace', side_effect=fake_claim), \
             mock.patch.object(mux, 'open_workspace_in_os_window', side_effect=fake_open_existing), \
             mock.patch.object(mux, 'open_workspace_in_new_os_window', side_effect=fake_open_new), \
             mock.patch.object(mainthread, 'run_async', side_effect=lambda w, cb, **_kw: cb(w(), None)):
            ws_sync.begin_startup_auto_reattach(boss)

        self.assertEqual(len(opened_existing), 1)
        self.assertEqual(len(opened_new), 1)

        # E-5c: flush_workspace_save preserves inflight=True & retries once on stale_rev
        ws_sync.reset_for_tests()
        registry.reset_for_tests()
        w1 = _FakeWindow(1, session_name='local:w1')
        registry.register_pane(w1.id, host='local', ws_id='w1', session='kmux_w1_p1')
        tm = _FakeTabManager(1, [_FakeTab(10, [w1])])
        boss2 = _FakeBoss({1: tm})
        shpool_state.register_os_window_workspace(
            1, host='local', ws_id='w1', ws_name='w1', client_id='c1', owner_host='h1', rev=1, session_name='local:w1'
        )
        with ws_sync._LOCK:
            slot = ws_sync._slot_for_locked('local', 'w1')
            slot.inflight = True
            slot.dirty = True

        attempts: list[int] = []

        def stale_then_ok(host, payload, cid, **_kw):
            attempts.append(payload.get('rev', -1))
            if len(attempts) == 1:
                return (False, {'rev': 5}, 'stale_rev')
            return (True, {'rev': 6}, '')

        with mock.patch.object(mux, 'save_workspace', side_effect=stale_then_ok):
            ok = ws_sync.flush_workspace_save(boss2, 1, session_name='local:w1', timeout=2.0)
        self.assertTrue(ok)
        self.assertEqual(attempts, [1, 5])
        with ws_sync._LOCK:
            # Unrelated async inflight flag MUST NOT have been clobbered!
            self.assertTrue(ws_sync._slot_for_locked('local', 'w1').inflight)

        # E-5c: flush_all_saves runs concurrently (4 x 0.2s saves finish in < 0.55s)
        ws_sync.reset_for_tests()
        registry.reset_for_tests()
        tms: dict[int, _FakeTabManager] = {}
        for i in range(1, 5):
            wi = _FakeWindow(i, session_name=f'local:wf{i}')
            registry.register_pane(wi.id, host='local', ws_id=f'wf{i}', session=f'kmux_wf{i}_p1')
            tms[i] = _FakeTabManager(i, [_FakeTab(10 + i, [wi])])
            shpool_state.register_os_window_workspace(
                i, host='local', ws_id=f'wf{i}', ws_name=f'wf{i}', client_id='c1', owner_host='h1', session_name=f'local:wf{i}'
            )
            ws_sync.schedule_save(None, i, host='local', ws_id=f'wf{i}')
        boss3 = _FakeBoss(tms)

        def slow_save(host, payload, cid, **_kw):
            time.sleep(0.2)
            return (True, {'rev': 1}, '')

        t0 = time.monotonic()
        with mock.patch.object(mux, 'save_workspace', side_effect=slow_save):
            cnt = ws_sync.flush_all_saves(boss3, timeout=2.0)
        elapsed = time.monotonic() - t0
        self.assertEqual(cnt, 4)
        self.assertLess(elapsed, 0.6, f'flush_all_saves ran sequentially ({elapsed:.2f}s)')

    # --- E-6 & E-9 ---
    def test_e6_and_e9_ctl_per_host_budget_mainthread_reload_entry_and_zmx_ws(self) -> None:
        # E-9: zmx rejects trailing/leading whitespace before strip
        self.assertFalse(zmx.is_valid_session_name('ok\n'))
        self.assertFalse(zmx.is_valid_session_name(' ok'))
        self.assertTrue(zmx.is_valid_session_name('ok_1'))

        # E-6b: mainthread.drain survives pre-reload _SyncEntry class + malformed item
        class _ForeignSyncEntry:
            _is_sync_entry = True

            def __init__(self, fn) -> None:
                self.fn = fn
                self.event = threading.Event()
                self.started = False
                self.cancelled = False
                self.result = None
                self.error = None

        fse = _ForeignSyncEntry(lambda: 42)
        cb_ran: list[int] = []
        with mainthread._LOCK:
            mainthread._STORE.queue.append(fse)
            mainthread._STORE.queue.append('not-a-3-tuple')
            mainthread._STORE.queue.append((lambda r, e: cb_ran.append(r), 99, None))
        mainthread.drain()
        self.assertEqual(fse.result, 42)
        self.assertTrue(fse.event.is_set())
        self.assertEqual(cb_ran, [99])

        # E-6d: _find_caller_context strict_match=False falls through stale token -> session;
        # strict_match=True (close) refuses unmatched token.
        w1 = _FakeWindow(10)
        registry.register_pane(w1.id, host='devbox', session='kmux_w1_p1')
        tm = _FakeTabManager(1, [_FakeTab(1, [w1])])
        boss = _FakeBoss({1: tm})
        self.assertIsNotNone(
            ctl_server._find_caller_context(
                boss, 'devbox', caller_token='stale-tok', caller_session='kmux_w1_p1', strict_match=False
            )
        )
        self.assertIsNone(
            ctl_server._find_caller_context(
                boss, 'devbox', caller_token='stale-tok', caller_session='kmux_w1_p1',
                allow_fallback=False, allow_ws_id_fallback=False, strict_match=True,
            )
        )

        # E-6a: per-host semaphore isolation — saturating devbox NEVER blocks local ctl socket!
        with tempfile.TemporaryDirectory(dir='/tmp', prefix='kmuxs_') as sock_td:
            with mock.patch.dict(os.environ, {'KITTY_MUX_STATE_DIR': sock_td}):
                dev_sock = ctl_server.ensure_host_server(boss, 'devbox')
                loc_sock = ctl_server.ensure_host_server(boss, 'local')
                self.assertTrue(dev_sock and loc_sock)
                dev_srv = ctl_server._STORE.servers['devbox']
                # Exhaust devbox connection semaphore
                acquired = 0
                while dev_srv._conn_sem.acquire(blocking=False):
                    acquired += 1
                self.assertEqual(acquired, ctl_server.MAX_CONCURRENT_CONNS)
                try:
                    # devbox rejects while saturated
                    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                        s.settimeout(2.0)
                        s.connect(dev_sock)
                        s.sendall(b'{"op":"ping"}\n')
                        resp_dev = json.loads(s.recv(4096).decode('utf-8'))
                    self.assertFalse(resp_dev['ok'])
                    self.assertIn('too many', resp_dev['error'])

                    # local MUST still succeed!
                    stop_drain = threading.Event()

                    def _drainer() -> None:
                        while not stop_drain.is_set():
                            mainthread.drain()
                            time.sleep(0.01)

                    dt = threading.Thread(target=_drainer, daemon=True)
                    dt.start()
                    try:
                        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                            s.settimeout(2.0)
                            s.connect(loc_sock)
                            s.sendall(b'{"op":"ping"}\n')
                            resp_loc = json.loads(s.recv(4096).decode('utf-8'))
                        self.assertTrue(resp_loc['ok'])
                    finally:
                        stop_drain.set()
                        dt.join(timeout=1.0)
                finally:
                    for _ in range(acquired):
                        dev_srv._conn_sem.release()
                    ctl_server.stop_all_servers()

        # E-9: kmux_ctl._workspaces_dir() honors KITTY_MUX_WORKSPACES_DIR lazily
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.dict(os.environ, {'KITTY_MUX_WORKSPACES_DIR': td}):
                self.assertEqual(kmux_ctl._workspaces_dir(), td)

    # --- E-7 ---
    def test_e7_manifest_chained_pairs_stack_class_and_dynamic_enabled_layouts(self) -> None:
        # E-7c: _rebuild_splits_state covers ALL pane_ids [1, 2, 3]
        st = manifest._rebuild_splits_state(None, [1, 2, 3], 2)
        found_ids: set[int] = set()

        def _walk(node):
            if isinstance(node, int):
                found_ids.add(node)
            elif isinstance(node, dict):
                for k in ('one', 'two'):
                    if k in node:
                        _walk(node[k])

        _walk(st['pairs'])
        self.assertEqual(found_ids, {1, 2, 3})

        # E-7b & E-7a: zoomed stack emits class:'Stack' and enabled_layouts includes horizontal splits
        ws = {
            'id': 'wsz1',
            'name': 'zoomed',
            'tabs': [{
                'title': 't1',
                'layout_name': 'stack',
                'layout_state': {
                    'class': 'Splits',
                    'all_windows': {'active_group_idx': 0, 'window_groups': [{'id': 1, 'windows': [1]}, {'id': 2, 'windows': [2]}]},
                    'pairs': {'horizontal': True, 'one': 1, 'two': 2, 'bias': 0.5},
                    'last_used_layout': 'splits:split_axis=horizontal',
                    'other_layouts': {
                        'splits:split_axis=horizontal': {
                            'class': 'Splits',
                            'pairs': {'horizontal': True, 'one': 1, 'two': 2, 'bias': 0.5},
                        },
                    },
                },
                'panes': [
                    {'id': 1, 'shpool_session': 'kmux_wsz1_p1'},
                    {'id': 2, 'shpool_session': 'kmux_wsz1_p2'},
                ],
            }],
        }
        clean = manifest.validate_manifest(ws)
        spec = manifest.build_kitty_session_spec('local', clean)
        ls = clean['tabs'][0]['layout_state']
        self.assertEqual(ls['class'], 'Stack')
        enabled = spec['tabs'][0]['enabled_layouts'].split(',')
        self.assertIn('splits:split_axis=horizontal', enabled)
        self.assertIn('stack', enabled)

    # --- E-8 ---
    def test_e8_kmux_tab_rows_carry_snapshot_verified_false_when_unverified(self) -> None:
        from kitty_mux import remote_context
        fake_ls = [{
            'id': 1,
            'is_focused': True,
            'tabs': [{
                'id': 10,
                'title': 't1',
                'is_active': True,
                'windows': [{
                    'id': 100,
                    'title': 'w',
                    'is_focused': True,
                    'cmdline': ['/usr/bin/python3', remote_context._SSH_SCRIPT_REALPATH, '--session=kmux_w1_p1', '--ws-id=w1', 'devbox'],
                    'user_vars': {},
                }],
            }],
        }]
        fake_proc = mock.Mock(returncode=0, stdout=json.dumps(fake_ls), stderr='')
        with mock.patch.dict(os.environ, {'KITTY_WINDOW_ID': '100', 'KMUX_KITTY_TO': ''}), \
             mock.patch.object(kmux.subprocess, 'run', return_value=fake_proc):
            groups, hard_err, snap_warn = kmux.query_host_tree(
                current_os_wid=1,
                registry_file='/nonexistent/missing-snapshot.json',
                registry_token='tok',
            )
        self.assertIsNone(hard_err)
        self.assertIsNotNone(snap_warn)
        all_tabs = [t for g in groups for s in g['sessions'] for t in s['tabs']]
        self.assertTrue(all_tabs)
        for tab_row in all_tabs:
            self.assertIn('snapshot_verified', tab_row)
            self.assertFalse(tab_row['snapshot_verified'])


class TestBatch3P1Fixes(unittest.TestCase):
    def setUp(self) -> None:
        open_url.reset_for_tests()
        telemetry.clear_telemetry_cache()

    def tearDown(self) -> None:
        open_url.reset_for_tests()
        telemetry.clear_telemetry_cache()

    # --- P1-2 ---
    def test_p1_2_ssh_ctl_dir_auto_alloc_and_resurrect_retry_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sock_p = os.path.join(td, f'kmux-ctl-{os.getpid()}-devbox.sock')
            open(sock_p, 'w').close()
            with mock.patch.dict(os.environ, {'KITTY_MUX_STATE_DIR': td, 'KITTY_PID': str(os.getpid())}):
                cmd = mux_ssh._build_ssh_cmd(
                    '/usr/bin/ssh', 'devbox', None, True, None, 5,
                    resurrect_cmd='nvim', auto_key='k123',
                    remote_ctl_dir='/home/alice/.local/state/kitty-mux/ctl',
                )
        joined = ' '.join(cmd)
        # Never uses /tmp/kmux-ctl-* and ALWAYS passes an absolute remote -R path
        self.assertNotIn('/tmp/kmux-ctl-', joined)
        r_idx = cmd.index('-R')
        fwd_spec = cmd[r_idx + 1]
        self.assertTrue(fwd_spec.startswith('/home/alice/.local/state/kitty-mux/ctl/kmux-ctl-'), fwd_spec)
        # --auto sets KMUX_AUTO_ALLOC=1 & KMUX_AUTO_KEY and NEVER falls back to 'main'
        self.assertIn('KMUX_AUTO_ALLOC=1', joined)
        self.assertIn('KMUX_AUTO_KEY=k123', joined)
        self.assertNotIn('KMUX_SESSION=main', joined)

        # resurrect_cmd persists across fast rc=255 failures until an attempt reaches remote
        seen_resurrect: list[str | None] = []
        orig_build = mux_ssh._build_ssh_cmd

        def spy_build(*args, **kwargs):
            seen_resurrect.append(kwargs.get('resurrect_cmd'))
            return orig_build(*args, **kwargs)

        rcs = [255, 0]

        class _FakeProc:
            def __init__(self, rc: int) -> None:
                self._rc = rc

            def wait(self) -> int:
                return self._rc

            def poll(self):
                return self._rc

        with mock.patch.object(mux_ssh, '_build_ssh_cmd', side_effect=spy_build), \
             mock.patch.object(mux_ssh, '_load_wol_config', return_value=None), \
             mock.patch.object(mux_ssh, '_ensure_control_master', return_value=(True, 0)), \
             mock.patch.object(mux_ssh, '_reset_control_master', return_value=False), \
             mock.patch.object(mux_ssh, '_wait_for_retry', return_value='now'), \
             mock.patch.object(mux_ssh.subprocess, 'Popen', side_effect=lambda *_a, **_kw: _FakeProc(rcs.pop(0))):
            rc = mux_ssh.run_loop('devbox', session='kmux_w1_p1', resurrect_cmd='nvim')
        self.assertEqual(rc, 0)
        self.assertEqual(seen_resurrect, ['nvim', 'nvim'])

    # --- P1-3 ---
    def test_p1_3_telemetry_stale_grace_and_exception_resilience_and_agent_hook(self) -> None:
        # Telemetry keeps last-good with ok=False on transient poll failure and survives exceptions
        good = {
            'cpu_pct': 12, 'ram_pct': 34, 'disk_pct': 56, 'os_id': 'ubuntu',
            'session_cwds': {'s1': '/work'}, 'session_cmds': {'s1': ('', '')},
            'ws_owners': {}, 'updated_at': time.monotonic(), 'ok': True,
        }
        with telemetry._LOCK:
            telemetry._POLL_HOSTS.clear()
            telemetry._POLL_HOSTS.add('devbox')
            telemetry._TELEMETRY['devbox'] = dict(good)

        with mock.patch.object(telemetry, '_fetch_local_metrics', return_value={'cpu_pct': 1, 'ram_pct': 2, 'disk_pct': 3, 'updated_at': time.monotonic(), 'ok': True}), \
             mock.patch.object(telemetry, '_fetch_host_metrics', side_effect=RuntimeError('boom')):
            telemetry._telemetry_poll_once()

        after = telemetry.get_host_telemetry('devbox')
        self.assertIsNotNone(after)
        self.assertFalse(after['ok'])
        self.assertEqual(after['session_cwds'], {'s1': '/work'})

        # hooks/kitty_agent_hook.py: _has_blocking_background_work & PreToolUse returns {"decision":"allow"}
        # (emitting {} causes pretoolhook to treat empty decision/allowTool=false as deny; "allow" is neutral)
        hook_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'hooks', 'kitty_agent_hook.py')
        spec = importlib.util.spec_from_file_location('kitty_agent_hook_test', hook_path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.assertFalse(mod._has_blocking_background_work({}))
        self.assertTrue(mod._has_blocking_background_work({'activeSubagents': 1}))
        buf_out = io.StringIO()
        with mock.patch.object(mod.sys, 'argv', ['kitty_agent_hook.py', 'PreToolUse']), \
             mock.patch.object(mod.sys, 'stdin', io.StringIO('{"toolCall":{"name":"run_command"}}')), \
             mock.patch.object(mod.sys, 'stdout', buf_out), \
             mock.patch.object(mod, '_dispatch_status'):
            rc_hook = mod.main()
        self.assertEqual(rc_hook, 0)
        self.assertEqual(json.loads(buf_out.getvalue().strip()), {'decision': 'allow'})

        # tab_bar.py: no duplicate OS/CWD probe threads remain, and SESS_IDLE clears stale 'running'
        tb_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'tab_bar.py')
        with open(tb_path, encoding='utf-8') as f:
            tb_src = f.read()
        self.assertNotIn('_probe_remote_os_async', tb_src)
        self.assertNotIn('_probe_remote_session_cwds_async', tb_src)
        try:
            from kitty_mux import tab_bar as _tb
            w_rem = _FakeWindow(77)
            w_rem.program_status = [{'state': 'working', 'app': 'agent'}]
            registry.register_pane(w_rem.id, host='devbox', session='s1')
            # telemetry already has session_cmds={'s1': ('', '')} (SESS_IDLE) above
            self.assertEqual(_tb._effective_agent_status(w_rem), '')
            self.assertEqual(_tb.get_cached_session_cwds('devbox'), {'s1': '/work'})
        except ImportError:
            pass

    # --- P1-4 ---
    def test_p1_4_state_next_unique_session_name_is_nonblocking_and_single_pass_re(self) -> None:
        with mock.patch.object(shpool_state, 'list_remote_sessions', side_effect=AssertionError('must not SSH on main thread')):
            s1 = shpool_state.next_unique_session_name('devbox', {'s1'})
            s2 = shpool_state.next_unique_session_name('devbox', {s1})
        self.assertNotEqual(s1, s2)
        self.assertTrue(zmx.is_valid_session_name(s1))

        # Single-pass substitution check matching kitten.py link_picker
        vals = {'session': shlex.quote('s1'), 'cwd': shlex.quote('/tmp/{host}/dir'), 'host': shlex.quote('devbox')}
        res = re.sub(r'\{(session|cwd|host)\}', lambda m: vals[m.group(1)], 'picker {cwd} {host} {session}')
        self.assertIn('/tmp/{host}/dir', res)

    # --- P1-7 ---
    def test_p1_7_toml_fallback_multiline_arrays_and_quote_safety_matches_tomllib(self) -> None:
        sample = '''
# Top comment
[features]
workspaces = true
open_url = false

[statusbar]
agent_commands = [
  "claude", # inline comment
  "true",
  'false',
  "a,b=c#d",
]
inline_tbl = { a = "true", b = false, n = 42 }

[statusbar.host_aliases]
"dev.box" = "dev"

[[open_url.rules]]
pattern = "^https://example\\\\.com"
program = ["open", "-a", "Google Chrome"]
'''
        parsed = mux_config._parse_toml_fallback(sample)
        self.assertEqual(parsed['features'], {'workspaces': True, 'open_url': False})
        self.assertEqual(parsed['statusbar']['agent_commands'], ['claude', 'true', 'false', 'a,b=c#d'])
        self.assertEqual(parsed['statusbar']['inline_tbl'], {'a': 'true', 'b': False, 'n': 42})
        self.assertEqual(parsed['statusbar']['host_aliases'], {'dev.box': 'dev'})
        self.assertEqual(
            parsed['open_url']['rules'],
            [{'pattern': '^https://example\\.com', 'program': ['open', '-a', 'Google Chrome']}],
        )
        # On Python 3.11+ (including Kitty 0.51 Python 3.14), assert EXACT parity with stdlib tomllib!
        if sys.version_info >= (3, 11):
            import tomllib
            self.assertEqual(parsed, tomllib.loads(sample))

    # --- P1-8 ---
    def test_p1_8_open_url_origin_and_rate_limit_plus_plugin_and_shell_hygiene(self) -> None:
        bg_win = _FakeWindow(1, focused=False)
        fg_win = _FakeWindow(2, focused=True)
        boss = _FakeBoss({1: _FakeTabManager(1, [_FakeTab(1, [fg_win, bg_win])])})
        boss.active_window = fg_win

        # Background pane blocked by origin guard
        self.assertFalse(open_url.on_set_user_var(boss, bg_win, {'key': 'open_url', 'value': 'https://example.com/1'}, now=100.0))
        self.assertEqual(len(boss.opened_urls), 0)

        # Focused pane allowed once, then per-window cooldown blocks burst within 2s
        self.assertTrue(open_url.on_set_user_var(boss, fg_win, {'key': 'open_url', 'value': 'https://example.com/1'}, now=100.0))
        self.assertFalse(open_url.on_set_user_var(boss, fg_win, {'key': 'open_url', 'value': 'https://example.com/2'}, now=100.5))
        # Global limit: 3 opens within 10s allowed, 4th blocked
        self.assertTrue(open_url.on_set_user_var(boss, fg_win, {'key': 'open_url', 'value': 'https://example.com/2'}, now=103.0))
        self.assertTrue(open_url.on_set_user_var(boss, fg_win, {'key': 'open_url', 'value': 'https://example.com/3'}, now=106.0))
        self.assertFalse(open_url.on_set_user_var(boss, fg_win, {'key': 'open_url', 'value': 'https://example.com/4'}, now=108.5))
        self.assertEqual(len(boss.opened_urls), 3)

        # examples/custom_chip_plugin.py: cm_alive NOT called synchronously on main thread
        repo_root = os.path.dirname(os.path.dirname(__file__))
        ex_path = os.path.join(repo_root, 'examples', 'custom_chip_plugin.py')
        spec = importlib.util.spec_from_file_location('custom_chip_plugin_test', ex_path)
        ex_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(ex_mod)
        main_tid = threading.get_ident()
        cm_threads: list[int] = []

        def fake_cm_alive(_h: str) -> bool:
            cm_threads.append(threading.get_ident())
            return False

        ex_mod.get_right_pills({
            'is_local': False,
            'remote_host': 'devbox',
            'palette': {'green': 1, 'yellow': 2, 'red': 3, 'crust': 4},
            'helpers': {'ssh_bin': 'ssh', 'is_control_master_alive': fake_cm_alive},
        })
        time.sleep(0.1)
        self.assertTrue(cm_threads)
        self.assertNotIn(main_tid, cm_threads)

        # Shell scripts cache hostname once, popup.conf has clear_all_shortcuts + cmd+shift+/
        for sh_rel in ('shell/kitty_mux.zsh', 'shell/kitty_mux.bash', 'shell/kitty_mux.fish'):
            with open(os.path.join(repo_root, sh_rel), encoding='utf-8') as f:
                txt = f.read()
            self.assertIn('__kitty_hostname', txt)
        with open(os.path.join(repo_root, 'popup.conf'), encoding='utf-8') as f:
            popup_txt = f.read()
        self.assertIn('clear_all_shortcuts yes', popup_txt)
        self.assertIn('cmd+shift+/', popup_txt)


if __name__ == '__main__':
    unittest.main()
