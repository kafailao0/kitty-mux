"""End-to-end stateful lifecycle tests for variable schema, sticky telemetry, CWD propagation, and reconnect/reload."""

from __future__ import annotations

import ast
import base64
from contextlib import contextmanager
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import types
import unittest
from typing import Any, Iterator
from unittest import mock

import _bootstrap  # noqa: F401 - ensures hermetic state/workspaces dirs and local checkout

from kitty_mux import actions_workspace
from kitty_mux import kmux_ctl
from kitty_mux import mux as shpool_mux
from kitty_mux import registry
from kitty_mux import ssh as mux_ssh
from kitty_mux import state as shpool_state
from kitty_mux import telemetry
from kitty_mux import var_schema

_PKG_DIR = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
_PKG_PARENT = os.path.dirname(_PKG_DIR)

_OSC_SET_USER_VAR_RE = re.compile(r'\x1b\]1337;SetUserVar=([A-Za-z0-9_]+)=([A-Za-z0-9+/=]*)\x1b\\')


class _FakeWin:
    def __init__(
        self,
        wid: int,
        *,
        user_vars: dict[str, str] | None = None,
        is_focused: bool = False,
        destroyed: bool = False,
        title: str = '',
        cmdline: list[str] | None = None,
        os_window_id: int = 1,
        session_name: str = '',
    ) -> None:
        self.id = wid
        self.user_vars = dict(user_vars or {})
        self.is_focused = is_focused
        self.needs_attention = False
        self.destroyed = destroyed
        self.title = title or f'win-{wid}'
        self.created_at = 0
        self.os_window_id = os_window_id
        self.created_in_session_name = session_name
        self.child = types.SimpleNamespace(
            argv=list(cmdline or ['/bin/zsh']),
            foreground_processes=[],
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
        layout_name: str = 'splits:split_axis=vertical',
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
        self._tm: Any = None
        for w in self.windows:
            w._tab = self
            if session_name and not w.created_in_session_name:
                w.created_in_session_name = session_name

    def tab_manager_ref(self) -> Any:
        return self._tm

    def goto_layout(self, name: str) -> None:
        self._current_layout_name = name
        self.current_layout = types.SimpleNamespace(name=name)

    def layout_action(self, *_a: Any, **_kw: Any) -> None:
        pass

    def relayout_borders(self) -> None:
        pass


class _FakeTM:
    def __init__(
        self,
        os_window_id: int,
        tabs: list[_FakeTab],
        *,
        active_tab: _FakeTab | None = None,
    ) -> None:
        self.os_window_id = os_window_id
        self.tabs = list(tabs)
        self.active_tab = active_tab or (tabs[0] if tabs else None)
        self.dirty_count = 0
        for t in self.tabs:
            t._tm = self

    @property
    def active_window(self) -> Any:
        return self.active_tab.active_window if self.active_tab is not None else None

    def mark_tab_bar_dirty(self) -> None:
        self.dirty_count += 1


class _FakeBoss:
    def __init__(self, tms: list[_FakeTM]) -> None:
        self.all_tab_managers = list(tms)
        self.os_window_map = {tm.os_window_id: tm for tm in tms}
        self.active_tab_manager = tms[0] if tms else None
        self.notification_manager = None

    @property
    def all_windows(self) -> list[_FakeWin]:
        return [w for tm in self.all_tab_managers for t in tm.tabs for w in t.windows]

    @property
    def window_id_map(self) -> dict[int, _FakeWin]:
        return {w.id: w for w in self.all_windows}


@contextmanager
def _with_kitty_module(module_name: str) -> Iterator[Any]:
    """Import a Kitty-hosted `kitty_mux` module, stubbing `kitty.*` only on non-Kitty Python (e.g. macOS 3.9)."""
    try:
        __import__(module_name)
        yield sys.modules[module_name]
        return
    except ImportError:
        pass

    fake_kitty = types.ModuleType('kitty')
    fake_kitty.__path__ = []  # type: ignore[attr-defined]
    fake_boss = types.ModuleType('kitty.boss')
    fake_boss.Boss = Any  # type: ignore[attr-defined]
    fake_const = types.ModuleType('kitty.constants')
    fake_const.config_dir = _PKG_PARENT  # type: ignore[attr-defined]
    fake_fdt = types.ModuleType('kitty.fast_data_types')
    fake_fdt.add_timer = lambda *_a, **_kw: 1  # type: ignore[attr-defined]
    fake_fdt.get_options = lambda: types.SimpleNamespace(shell='.')  # type: ignore[attr-defined]
    fake_fdt.remove_timer = lambda *_a, **_kw: None  # type: ignore[attr-defined]
    fake_notif = types.ModuleType('kitty.notifications')
    fake_notif.OnlyWhen = types.SimpleNamespace(always='always', unfocused='unfocused', unset='unset')  # type: ignore[attr-defined]
    fake_utils = types.ModuleType('kitty.utils')
    fake_utils.log_error = lambda *_a, **_kw: None  # type: ignore[attr-defined]
    fake_utils.resolved_shell = lambda _opts=None: ['/bin/sh']  # type: ignore[attr-defined]
    fake_win = types.ModuleType('kitty.window')
    fake_win.Window = Any  # type: ignore[attr-defined]

    stubs = {
        'kitty': fake_kitty,
        'kitty.boss': fake_boss,
        'kitty.constants': fake_const,
        'kitty.fast_data_types': fake_fdt,
        'kitty.notifications': fake_notif,
        'kitty.utils': fake_utils,
        'kitty.window': fake_win,
    }
    ephemeral_mods = ('kitty_mux.watcher', 'kitty_mux.actions_admin', 'kitty_mux.session_prefill')
    had_mods = {m for m in ephemeral_mods if m in sys.modules}
    with mock.patch.dict(sys.modules, stubs):
        try:
            __import__(module_name)
            yield sys.modules[module_name]
        finally:
            for m in ephemeral_mods:
                if m not in had_mods:
                    sys.modules.pop(m, None)


@contextmanager
def _with_watcher_module() -> Iterator[Any]:
    with _with_kitty_module('kitty_mux.watcher') as mod:
        yield mod


def _run_remote_replay_from_ssh_cmd(
    ssh_cmd: list[str],
    *,
    home_dir: str,
    live_sessions: list[str] | None,
) -> subprocess.CompletedProcess[str]:
    """Execute the exact remote shell script produced by `ssh._build_ssh_cmd` with a stub `zmx`."""
    remote_cmdline = ssh_cmd[-1]
    parts = shlex.split(remote_cmdline)
    sh_idx = parts.index('-c')
    sh_script = parts[sh_idx + 1]
    # Replace zmx attach at the end with no-op so we execute the exact pane-vars replay path.
    test_script = sh_script.replace('"$b" attach', 'true')

    env: dict[str, str] = {}
    for tok in parts[1:sh_idx]:
        if tok == 'sh':
            break
        if '=' in tok:
            k, v = tok.split('=', 1)
            env[k] = v

    fake_bin = os.path.join(home_dir, 'bin')
    os.makedirs(fake_bin, exist_ok=True)
    fake_zmx = os.path.join(fake_bin, 'zmx')
    if live_sessions is None:
        zmx_body = 'if [ "$1" = "list" ]; then exit 1; fi; exit 0'
    else:
        lines = '\\n'.join(live_sessions)
        zmx_body = f'if [ "$1" = "list" ]; then printf "{lines}\\n"; exit 0; fi; exit 0'
    with open(fake_zmx, 'w', encoding='utf-8') as f:
        f.write('#!/bin/sh\n' + zmx_body + '\n')
    os.chmod(fake_zmx, stat.S_IRWXU)

    env['HOME'] = home_dir
    env['PATH'] = f'{fake_bin}:/usr/bin:/bin:/opt/homebrew/bin:/usr/local/bin'
    return subprocess.run(
        ['/bin/sh', '-c', test_script],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _apply_osc_user_vars_to_window(
    stdout: str,
    window: _FakeWin,
    *,
    boss: Any = None,
    watcher_mod: Any = None,
) -> list[tuple[str, str]]:
    """Parse ST-terminated OSC 1337 SetUserVar sequences and apply them onto `window`."""
    applied: list[tuple[str, str]] = []
    for m in _OSC_SET_USER_VAR_RE.finditer(stdout):
        key = m.group(1)
        b64 = m.group(2)
        val = base64.b64decode(b64).decode('utf-8') if b64 else ''
        window.set_user_var(key, val)
        applied.append((key, val))
        if watcher_mod is not None and boss is not None:
            watcher_mod.on_set_user_var(boss, window, {'key': key, 'value': val or None})
    return applied


class TestVarSchemaParityAndGenerators(unittest.TestCase):
    def test_schema_parity_with_standalone_kmux_ctl(self) -> None:
        self.assertEqual(
            set(var_schema.PERSISTED_PANE_VARS),
            set(kmux_ctl.PERSISTED_PANE_VARS),
        )
        self.assertEqual(
            var_schema.STRUCTURAL_PANE_VARS,
            ('pin_icon', 'tab_name'),
        )
        self.assertEqual(
            var_schema.RUNTIME_PANE_VARS,
            ('pin_badge', 'tab_badge', 'notify_priority', 'notify_suppress', 'notify_always'),
        )
        self.assertTrue(var_schema.STRUCTURAL_PANE_VARS_SET.isdisjoint(var_schema.RUNTIME_PANE_VARS_SET))
        self.assertEqual(
            var_schema.PERSISTED_PANE_VARS,
            var_schema.STRUCTURAL_PANE_VARS + var_schema.RUNTIME_PANE_VARS,
        )
        self.assertEqual(mux_ssh.REPLAY_PRESERVE_KEYS, var_schema.STRUCTURAL_PANE_VARS)

    def test_kmux_ctl_remains_zero_external_import_standalone(self) -> None:
        ctl_path = os.path.join(_PKG_DIR, 'kmux_ctl.py')
        with open(ctl_path, encoding='utf-8') as f:
            tree = ast.parse(f.read(), filename=ctl_path)
        imported_roots: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported_roots.add(alias.name.split('.')[0])
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0, 'kmux_ctl.py must not use relative imports')
                if node.module:
                    imported_roots.add(node.module.split('.')[0])
        self.assertNotIn('kitty_mux', imported_roots)
        self.assertNotIn('kitty', imported_roots)

    def test_ssh_and_telemetry_have_no_duplicated_inline_allowlists(self) -> None:
        for fname in ('ssh.py', 'telemetry.py'):
            fpath = os.path.join(_PKG_DIR, fname)
            with open(fpath, encoding='utf-8') as f:
                tree = ast.parse(f.read(), filename=fpath)
            str_lits: set[str] = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    str_lits.add(node.value)
            # Neither module should hardcode persisted pane-var allowlist tuples/sets inline
            self.assertFalse(
                var_schema.PERSISTED_PANE_VARS_SET.issubset(str_lits),
                f'{fname} must import pane-var schema from var_schema instead of duplicating allowlists',
            )
            self.assertNotIn('pin_badge', str_lits, f'{fname} should not hardcode pin_badge allowlist')
            self.assertNotIn('tab_badge', str_lits, f'{fname} should not hardcode tab_badge allowlist')

    def test_remote_replay_and_persist_snippet_generators(self) -> None:
        replay_py = var_schema.build_remote_replay_py()
        self.assertNotIn("'", replay_py, 'remote replay snippet must stay single-quote-free for sh -c')
        self.assertNotIn('chr(7)', replay_py)
        self.assertIn('SetUserVar=', replay_py)

        # Execute the exact remote persist b64 snippet via `python3 -c` (never sys.executable,
        # which is the `kitty` binary under `kitty +runpy`).
        py3 = shutil.which('python3') or '/usr/bin/python3'
        persist_b64 = var_schema.build_remote_persist_py_b64()
        with tempfile.TemporaryDirectory() as td:
            env = dict(os.environ, KITTY_MUX_PANE_VARS_DIR=td)
            payload = json.dumps({
                'pin_badge': '4',
                'notify_priority': 'high',
                'agent_status': 'running',  # non-persisted -> ignored
                'pin_icon': '\U000f01ee',
            })
            res = subprocess.run(
                [
                    py3, '-c',
                    'import base64,sys; exec(base64.b64decode(sys.argv[1]))',
                    persist_b64, 'kmux_t1_p1', payload,
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=5.0,
                check=False,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            pv_path = os.path.join(td, 'kmux_t1_p1.json')
            self.assertTrue(os.path.isfile(pv_path))
            with open(pv_path, encoding='utf-8') as f:
                saved = json.load(f)
            self.assertEqual(
                saved,
                {'pin_badge': '4', 'notify_priority': 'high', 'pin_icon': '\U000f01ee'},
            )

            # Path traversal rejected
            res_bad = subprocess.run(
                [
                    py3, '-c',
                    'import base64,sys; exec(base64.b64decode(sys.argv[1]))',
                    persist_b64, '../escape', json.dumps({'pin_badge': '9'}),
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=5.0,
                check=False,
            )
            self.assertEqual(res_bad.returncode, 0)
            self.assertFalse(os.path.exists(os.path.join(os.path.dirname(td), 'escape.json')))

            # Clearing all stored keys deletes the file cleanly
            clear_payload = json.dumps({'pin_badge': '', 'notify_priority': '', 'pin_icon': ''})
            res_clr = subprocess.run(
                [
                    py3, '-c',
                    'import base64,sys; exec(base64.b64decode(sys.argv[1]))',
                    persist_b64, 'kmux_t1_p1', clear_payload,
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=5.0,
                check=False,
            )
            self.assertEqual(res_clr.returncode, 0, res_clr.stderr)
            self.assertFalse(os.path.exists(pv_path))


class TestTabLifecycleE2E(unittest.TestCase):
    def setUp(self) -> None:
        registry.reset_for_tests()
        telemetry.clear_telemetry_cache(clear_sticky=True)
        with telemetry._LOCK:
            telemetry._NOTIFICATIONS.clear()
            telemetry._TAB_BAR_OVERRIDES.clear()
            telemetry._POLL_HOSTS.clear()
            telemetry._ATTACH_GRACE_TS.clear()
            telemetry._ACTIVE_GRACE_WIDS.clear()

    def tearDown(self) -> None:
        registry.reset_for_tests()
        telemetry.clear_telemetry_cache(clear_sticky=True)
        with telemetry._LOCK:
            telemetry._NOTIFICATIONS.clear()
            telemetry._TAB_BAR_OVERRIDES.clear()
            telemetry._POLL_HOSTS.clear()
            telemetry._ATTACH_GRACE_TS.clear()
            telemetry._ACTIVE_GRACE_WIDS.clear()

    def test_e2e_cwd_drift_split_disconnect_sticky_and_reconnect_lifecycle(self) -> None:
        """Scenario (a): proj -> cd app && agent -> telemetry -> watcher sync -> split -> >60s disconnect -> reconnect."""
        host = 'devbox'
        ws_id = 'ws1'
        sess = 'kmux_ws1_p1'
        sname = shpool_state.make_kitty_session_name(host, ws_id)

        # 1. Create managed workspace tab originally launched in /srv/src/proj
        w1 = _FakeWin(
            101,
            user_vars={
                'shpool_host': host,
                'shpool_session': sess,
                'shpool_ws_id': ws_id,
                'remote_cwd': '/srv/src/proj',
                'pin_icon': '\U000f01ee',
                'tab_name': 'app-work',
                'pin_badge': '5',  # stale dynamic badge that must clear on reconnect
            },
            is_focused=True,
            session_name=sname,
        )
        registry.register_pane(w1.id, host=host, session=sess, ws_id=ws_id, ws_name='dev')
        shpool_state.register_os_window_workspace(
            1,
            host=host,
            ws_id=ws_id,
            ws_name='dev',
            client_id='c1',
            owner_host='mac',
            generation=1,
            next_pane_seq=2,
            rev=1,
            detached=False,
            session_name=sname,
        )
        tab1 = _FakeTab(201, [w1], name='', session_name=sname)
        tm = _FakeTM(1, [tab1], active_tab=tab1)
        boss = _FakeBoss([tm])

        # 2. User runs `cd /srv/src/app && claude` (shell OSC 7 never fires -> remote_cwd still /srv/src/proj).
        # 3. Telemetry polls remote host and parses OS + live /proc/<pid>/cwd = /srv/src/app + fg claude.
        probe_stdout = '\n'.join([
            'STAT 1000 400',
            'LOAD 1.25',
            'NCPU 4',
            'MEM 42',
            'DISK 55',
            'OS debian',
            f'SESS_CWD 1001 {sess} /srv/src/app',
            f'SESS_CMD_JSON {sess} {{"comm":"claude","argv":["claude"]}}',
        ])
        t_poll = time.monotonic()
        with mock.patch.object(telemetry.time, 'monotonic', return_value=t_poll):
            parsed = telemetry._parse_host_metrics_output(host, probe_stdout)
            self.assertIsNotNone(parsed)
            assert parsed is not None
            telemetry._apply_remote_host_result(host, parsed)

        vol = telemetry.get_host_telemetry(host)
        self.assertIsNotNone(vol)
        assert vol is not None
        self.assertTrue(vol['ok'])
        self.assertEqual(vol['os_id'], 'debian')
        self.assertEqual(vol['session_cwds'][sess], '/srv/src/app')
        self.assertEqual(telemetry.resolve_window_cwd(w1), '/srv/src/app')

        # 4. Watcher syncs live telemetry CWD back into window.user_vars['remote_cwd']
        with _with_watcher_module() as watcher_mod:
            self.assertTrue(watcher_mod._sync_live_cwds_to_user_vars(boss))
            self.assertEqual(w1.user_vars['remote_cwd'], '/srv/src/app')
            self.assertFalse(watcher_mod._sync_live_cwds_to_user_vars(boss))

        # 5. Split pane inherits live /srv/src/app (NOT launch-time /srv/src/proj)
        launched_splits: list[tuple[Any, ...]] = []

        def _fake_launch(_boss: Any, lhost: str, lsess: str, lcwd: str | None, ltype: str, **kw: Any) -> None:
            launched_splits.append((lhost, lsess, lcwd, ltype, kw))

        with mock.patch.object(actions_workspace.common, 'launch_remote_shpool', side_effect=_fake_launch):
            actions_workspace.handle_launch_tab_or_split(['kitten', 'vsplit'], w1.id, boss, w1, tab1)

        self.assertEqual(len(launched_splits), 1)
        self.assertEqual(launched_splits[0][0], host)
        self.assertEqual(launched_splits[0][2], '/srv/src/app')
        self.assertEqual(launched_splits[0][3], 'window')

        # 6a. Transient SSH drop (<45s): volatile metrics retained with ok=False (dimmed sysstat)
        with mock.patch.object(telemetry.time, 'monotonic', return_value=t_poll + 20.0):
            telemetry._apply_remote_host_result(host, None)
            dimmed = telemetry.get_host_telemetry(host)
        self.assertIsNotNone(dimmed)
        assert dimmed is not None
        self.assertFalse(dimmed['ok'])
        self.assertEqual(telemetry.get_cached_os_id(host), 'debian')
        self.assertEqual(telemetry.get_cached_session_cwd(host, sess), '/srv/src/app')

        # 6b. Extended SSH disconnect (>60s > TELEMETRY_STALE_AFTER=45s):
        #     volatile telemetry EXPIRES (sysstat shows unavailable), sticky metadata SURVIVES!
        with mock.patch.object(telemetry.time, 'monotonic', return_value=t_poll + 65.0):
            telemetry._apply_remote_host_result(host, None)
            self.assertIsNone(telemetry.get_host_telemetry(host))
            self.assertIsNone(telemetry.get_fresh_session_cwd(host, sess))

            sticky = telemetry.get_sticky_host_meta(host)
            self.assertIsNotNone(sticky)
            assert sticky is not None
            self.assertEqual(sticky['os_id'], 'debian')
            self.assertEqual(sticky['session_cwds'], {sess: '/srv/src/app'})
            self.assertEqual(telemetry.get_cached_os_id(host), 'debian')
            self.assertEqual(telemetry.get_cached_session_cwd(host, sess), '/srv/src/app')
            self.assertEqual(telemetry.resolve_window_cwd(w1), '/srv/src/app')

            # A pane with no remote_cwd user_var yet falls back to sticky session_cwds -> /srv/src/app
            w_no_cwd = _FakeWin(
                102,
                user_vars={'shpool_host': host, 'shpool_session': sess},
                session_name=sname,
            )
            registry.register_pane(w_no_cwd.id, host=host, session=sess, ws_id=ws_id, ws_name='dev')
            self.assertEqual(telemetry.resolve_window_cwd(w_no_cwd), '/srv/src/app')

        # 7. SSH reconnects (`KMUX_IS_RECONNECT=1`): remote pane-vars file has no structural vars
        #    and stale `pin_badge` is absent (cleared while disconnected).
        ssh_cmd = mux_ssh._build_ssh_cmd('/usr/bin/ssh', host, sess, False, None, 5, is_reconnect=True)
        self.assertIn('KMUX_IS_RECONNECT=1', ssh_cmd[-1])

        with tempfile.TemporaryDirectory() as fake_home:
            # No pane-vars file present (all runtime badges cleared while disconnected)
            res = _run_remote_replay_from_ssh_cmd(ssh_cmd, home_dir=fake_home, live_sessions=[sess])
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertNotIn('\x07', res.stdout)

            with _with_watcher_module() as watcher_mod:
                with mock.patch.object(watcher_mod, 'schedule_workspace_save'):
                    _apply_osc_user_vars_to_window(res.stdout, w1, boss=boss, watcher_mod=watcher_mod)

        # Assert structural vars preserved, dynamic stale pin_badge cleared, CWD still /srv/src/app
        self.assertEqual(w1.user_vars.get('pin_icon'), '\U000f01ee')
        self.assertEqual(w1.user_vars.get('tab_name'), 'app-work')
        self.assertNotIn('pin_badge', w1.user_vars)
        self.assertEqual(w1.user_vars.get('remote_cwd'), '/srv/src/app')
        with mock.patch.object(telemetry.time, 'monotonic', return_value=t_poll + 70.0):
            self.assertEqual(telemetry.resolve_window_cwd(w1), '/srv/src/app')
            self.assertEqual(telemetry.get_cached_os_id(host), 'debian')

    def test_e2e_pinned_dash_manifest_only_pin_icon_survives_reconnect(self) -> None:
        """Scenario (b): pinned dash app with pin_icon only in manifest (absent from pane-vars) survives SSH reconnect."""
        host = 'devbox'
        ws_id = 'ws2'
        sess = 'kmux_ws2_p1'
        sname = shpool_state.make_kitty_session_name(host, ws_id)
        pin_glyph = '\U000f01ee'

        # Pinned tab restored from manifest: Kitty user_vars has pin_icon + tab_name + old runtime pin_badge
        w_dash = _FakeWin(
            201,
            user_vars={
                'shpool_host': host,
                'shpool_session': sess,
                'shpool_ws_id': ws_id,
                'remote_cwd': '/srv/home/alice',
                'pin_icon': pin_glyph,
                'tab_name': 'mail',
                'pin_badge': '9',
                'notify_priority': 'high',
            },
            session_name=sname,
        )
        registry.register_pane(w_dash.id, host=host, session=sess, ws_id=ws_id, ws_name='main')
        tab_dash = _FakeTab(301, [w_dash], name='', session_name=sname)
        tm = _FakeTM(1, [tab_dash], active_tab=tab_dash)
        boss = _FakeBoss([tm])
        ws_meta = {
            'host': host,
            'ws_id': ws_id,
            'ws_name': 'main',
            'client_id': 'c1',
            'owner_host': 'mac',
            'session_name': sname,
            'generation': 1,
            'rev': 1,
            'next_pane_seq': 2,
        }

        ssh_cmd = mux_ssh._build_ssh_cmd('/usr/bin/ssh', host, sess, False, None, 5, is_reconnect=True)
        with tempfile.TemporaryDirectory() as fake_home:
            pv_dir = os.path.join(fake_home, '.local', 'state', 'kitty-mux', 'pane-vars')
            os.makedirs(pv_dir, exist_ok=True)
            # Remote pane-vars ONLY has runtime pin_badge='2' (pin_icon & tab_name live in manifest only!)
            pv_file = os.path.join(pv_dir, f'{sess}.json')
            with open(pv_file, 'w', encoding='utf-8') as f:
                json.dump({'pin_badge': '2'}, f)

            res1 = _run_remote_replay_from_ssh_cmd(ssh_cmd, home_dir=fake_home, live_sessions=[sess])
            self.assertEqual(res1.returncode, 0, res1.stderr)
            with _with_watcher_module() as watcher_mod:
                with mock.patch.object(watcher_mod, 'schedule_workspace_save'):
                    _apply_osc_user_vars_to_window(res1.stdout, w_dash, boss=boss, watcher_mod=watcher_mod)

            # pin_icon & tab_name preserved; runtime pin_badge updated to '2'; absent notify_priority cleared
            self.assertEqual(w_dash.user_vars.get('pin_icon'), pin_glyph)
            self.assertEqual(w_dash.user_vars.get('tab_name'), 'mail')
            self.assertEqual(w_dash.user_vars.get('pin_badge'), '2')
            self.assertNotIn('notify_priority', w_dash.user_vars)

            # Serialize workspace manifest -> pin_icon and title MUST remain intact!
            manifest_1 = shpool_mux.serialize_tab_manager_to_workspace(tm, ws_meta)
            self.assertIsNotNone(manifest_1)
            assert manifest_1 is not None
            self.assertEqual(manifest_1['tabs'][0]['title'], 'mail')
            self.assertEqual(manifest_1['tabs'][0]['panes'][0].get('pin_icon'), pin_glyph)

            # Second reconnect when pane-vars file is completely absent (all badges cleared)
            os.unlink(pv_file)
            res2 = _run_remote_replay_from_ssh_cmd(ssh_cmd, home_dir=fake_home, live_sessions=[sess])
            self.assertEqual(res2.returncode, 0, res2.stderr)
            with _with_watcher_module() as watcher_mod:
                with mock.patch.object(watcher_mod, 'schedule_workspace_save'):
                    _apply_osc_user_vars_to_window(res2.stdout, w_dash, boss=boss, watcher_mod=watcher_mod)

            self.assertEqual(w_dash.user_vars.get('pin_icon'), pin_glyph)
            self.assertEqual(w_dash.user_vars.get('tab_name'), 'mail')
            self.assertNotIn('pin_badge', w_dash.user_vars)

            manifest_2 = shpool_mux.serialize_tab_manager_to_workspace(tm, ws_meta)
            self.assertIsNotNone(manifest_2)
            assert manifest_2 is not None
            self.assertEqual(manifest_2['tabs'][0]['title'], 'mail')
            self.assertEqual(manifest_2['tabs'][0]['panes'][0].get('pin_icon'), pin_glyph)

        # Also verify local zmx attach replay preserves structural vars while clearing stale runtime vars
        with tempfile.TemporaryDirectory() as pv_td:
            emitted: list[tuple[str, str]] = []
            with mock.patch.dict(os.environ, {'KITTY_MUX_PANE_VARS_DIR': pv_td}), \
                 mock.patch.object(mux_ssh, '_emit_kitty_user_var', side_effect=lambda k, v: emitted.append((k, v))):
                mux_ssh._replay_local_pane_vars(
                    'kmux_loc_p1',
                    already_live=True,
                    clear_missing=True,
                    preserve_keys=mux_ssh.REPLAY_PRESERVE_KEYS,
                )
            emitted_keys = {k for k, _ in emitted}
            self.assertEqual(emitted_keys, var_schema.RUNTIME_PANE_VARS_SET)
            self.assertTrue(all(v == '' for _, v in emitted))

    def test_e2e_reload_telemetry_preserves_sticky_meta_and_notifications(self) -> None:
        """Scenario (c): reload_config (`_reload_telemetry_module`) preserves sticky os_id, session_cwds, and notifications."""
        host = 'devbox'
        sess = 'kmux_ws3_p1'
        t0 = time.monotonic()

        # Seed telemetry via real poll commit, then expire volatile stats (>60s disconnect)
        # so ONLY `_STICKY_HOST_META` holds `os_id` and `session_cwds`.
        metrics = {
            'cpu_pct': 18,
            'ram_pct': 45,
            'disk_pct': 60,
            'load1': '0.50',
            'os_id': 'ubuntu',
            'session_cwds': {sess: '/srv/src/app'},
            'session_cmds': {sess: ('', '')},
            'session_cmd_argvs': {},
            'session_cmd_chains': {},
            'ws_owners': {},
            'updated_at': t0,
            'ok': True,
        }
        with mock.patch.object(telemetry.time, 'monotonic', return_value=t0):
            telemetry._apply_remote_host_result(host, metrics)
        telemetry.record_notification(42, 'Agent Done', 'Tests passed', kind='done')
        telemetry.set_tab_bar_override(7, True)

        with mock.patch.object(telemetry.time, 'monotonic', return_value=t0 + 65.0):
            telemetry._apply_remote_host_result(host, None)
            self.assertIsNone(telemetry.get_host_telemetry(host))

        # 1. Verify telemetry's export_reload_state / import_reload_state round-trip directly
        snap = telemetry.export_reload_state()
        self.assertIn(host, snap['sticky_host_meta'])
        self.assertEqual(snap['sticky_host_meta'][host]['os_id'], 'ubuntu')
        self.assertEqual(snap['sticky_host_meta'][host]['session_cwds'], {sess: '/srv/src/app'})
        self.assertIn(42, snap['notifications'])

        telemetry.clear_telemetry_cache(clear_sticky=True)
        with telemetry._LOCK:
            telemetry._NOTIFICATIONS.clear()
            telemetry._TAB_BAR_OVERRIDES.clear()
        self.assertIsNone(telemetry.get_sticky_host_meta(host))

        telemetry.import_reload_state(snap)
        self.assertEqual(telemetry.get_cached_os_id(host), 'ubuntu')
        self.assertEqual(telemetry.get_cached_session_cwd(host, sess), '/srv/src/app')
        self.assertEqual(telemetry.get_notification(42)['title'], 'Agent Done')
        self.assertTrue(telemetry.get_tab_bar_override(7))

        # 2. Verify full `actions_admin._reload_telemetry_module()` preserves sticky meta + notifications
        #    Prevent spawning a real background poller thread during the test reload.
        try:
            with _with_kitty_module('kitty_mux.actions_admin') as actions_admin_mod:
                with mock.patch('threading.Thread') as m_thr:
                    m_thr.return_value.start = lambda: None
                    m_thr.return_value.is_alive = lambda: False
                    actions_admin_mod._reload_telemetry_module()

            reloaded = sys.modules['kitty_mux.telemetry']
            self.assertEqual(reloaded.get_cached_os_id(host), 'ubuntu')
            self.assertEqual(reloaded.get_cached_session_cwd(host, sess), '/srv/src/app')
            sticky_after = reloaded.get_sticky_host_meta(host)
            self.assertIsNotNone(sticky_after)
            assert sticky_after is not None
            self.assertEqual(sticky_after['os_id'], 'ubuntu')
            self.assertEqual(sticky_after['session_cwds'], {sess: '/srv/src/app'})
            notif_after = reloaded.get_notification(42)
            self.assertIsNotNone(notif_after)
            assert notif_after is not None
            self.assertEqual(notif_after['title'], 'Agent Done')
            self.assertTrue(reloaded.get_tab_bar_override(7))
            # Volatile metrics remained expired (sysstat stays unavailable until next poll)
            self.assertIsNone(reloaded.get_host_telemetry(host))
        finally:
            reloaded = sys.modules.get('kitty_mux.telemetry')
            if reloaded is not None:
                with reloaded._LOCK:
                    reloaded._POLLER_STARTED = False
                    reloaded._POLLER_THREAD = None
                reloaded._STOP_EVENT.clear()

    def test_reset_ssh_control_masters_clears_volatile_but_preserves_sticky_meta(self) -> None:
        host = 'devbox'
        sess = 'kmux_ws4_p1'
        telemetry._apply_remote_host_result(
            host,
            {
                'cpu_pct': 25,
                'ram_pct': 50,
                'disk_pct': 60,
                'load1': '0.30',
                'os_id': 'fedora',
                'session_cwds': {sess: '/srv/src/app'},
                'session_cmds': {},
                'session_cmd_argvs': {},
                'session_cmd_chains': {},
                'ws_owners': {},
                'updated_at': time.monotonic(),
                'ok': True,
            },
        )
        with mock.patch.object(telemetry.ssh_util, 'reset_ssh_control_masters', return_value=[host]):
            closed = telemetry.reset_ssh_control_masters({host})
        self.assertEqual(closed, [host])
        # Volatile telemetry cleared so sysstat resets while reconnecting
        self.assertIsNone(telemetry.get_host_telemetry(host))
        # Sticky distro icon & session CWD survive SSH ControlMaster reset
        self.assertEqual(telemetry.get_cached_os_id(host), 'fedora')
        self.assertEqual(telemetry.get_cached_session_cwd(host, sess), '/srv/src/app')

    def test_reset_ssh_control_masters_scoped_preserves_other_hosts_telemetry_and_latency(self) -> None:
        host_a = 'devbox-a'
        host_b = 'devbox-b'
        now = time.monotonic()
        for h in (host_a, host_b):
            telemetry._apply_remote_host_result(
                h,
                {
                    'cpu_pct': 20,
                    'ram_pct': 40,
                    'disk_pct': 50,
                    'load1': '0.20',
                    'os_id': 'debian',
                    'session_cwds': {},
                    'session_cmds': {},
                    'session_cmd_argvs': {},
                    'session_cmd_chains': {},
                    'ws_owners': {},
                    'updated_at': now,
                    'ok': True,
                },
            )
            telemetry.update_host_tunnel_latency(
                h,
                {'p50_ms': 30, 'p90_ms': 220, 'health': 'elevated', 'updated_at': now},
            )
        with mock.patch.object(telemetry.ssh_util, 'reset_ssh_control_masters', return_value=[host_a]):
            closed = telemetry.reset_ssh_control_masters({host_a}, include_all_config_hosts=False)
        self.assertEqual(closed, [host_a])
        self.assertIsNone(telemetry.get_host_telemetry(host_a))
        self.assertIsNone(telemetry.get_host_tunnel_latency(host_a))
        self.assertIsNotNone(telemetry.get_host_telemetry(host_b))
        self.assertIsNotNone(telemetry.get_host_tunnel_latency(host_b))

    def test_handle_reset_ssh_scopes_to_active_remote_host_and_supports_all(self) -> None:
        with _with_kitty_module('kitty_mux.actions_admin') as actions_admin_mod:
            win_a = mock.Mock(id=1)
            win_b = mock.Mock(id=2)
            win_local = mock.Mock(id=3)
            ctx_map = {
                win_a: {'host': 'box-a'},
                win_b: {'host': 'box-b'},
                win_local: {'host': ''},
            }

            def _run_sync(work_fn: Any, done_fn: Any, **_kw: Any) -> None:
                try:
                    res = work_fn()
                except BaseException as exc:
                    done_fn(None, exc)
                else:
                    done_fn(res, None)

            def _invoke(args: list[str], active_win: Any) -> tuple[mock.Mock, mock.Mock, mock.Mock]:
                boss = mock.Mock()
                boss.active_window = active_win
                boss.all_windows = [win_a, win_b, win_local]
                boss.all_tab_managers = []
                reset_mock = mock.Mock(side_effect=lambda hosts, include_all_config_hosts=False: sorted(hosts))
                notify_mock = mock.Mock()
                with mock.patch.object(actions_admin_mod.shpool_state, 'get_workspace_for_window', return_value=None), \
                        mock.patch.object(actions_admin_mod.telemetry, 'detect_remote_context', side_effect=lambda w: ctx_map[w]), \
                        mock.patch.object(actions_admin_mod.telemetry, 'reset_ssh_control_masters', reset_mock), \
                        mock.patch.object(actions_admin_mod.common, 'notify', notify_mock), \
                        mock.patch.object(actions_admin_mod.mainthread, 'run_async', side_effect=_run_sync), \
                        mock.patch.object(actions_admin_mod.shpool_state, 'sync_tab_bar_filter'), \
                        mock.patch.object(actions_admin_mod.ctl_server, 'sync_servers_for_boss'):
                    actions_admin_mod.handle_reset_ssh(args, active_win.id, boss, active_win, None)
                return boss, reset_mock, notify_mock

            # 1. Remote active pane: Cmd+B x resets ONLY active host and does not close all shared connections.
            boss1, reset1, notify1 = _invoke(['kitten.py', 'reset_ssh'], win_a)
            boss1.close_shared_ssh_connections.assert_not_called()
            reset1.assert_called_once_with({'box-a'}, include_all_config_hosts=False)
            self.assertIn('box-a', notify1.call_args[0][2])

            # 2. Remote active pane with explicit "all" (Cmd+B Shift+X): resets all hosts + shared connections.
            boss2, reset2, notify2 = _invoke(['kitten.py', 'reset_ssh', 'all'], win_a)
            boss2.close_shared_ssh_connections.assert_called_once()
            reset2.assert_called_once_with({'box-a', 'box-b'}, include_all_config_hosts=True)
            self.assertEqual(notify2.call_args[0][2], 'SSH ControlMaster reset')

            # 3. Local active pane: Cmd+B x falls back to resetting all hosts.
            boss3, reset3, notify3 = _invoke(['kitten.py', 'reset_ssh'], win_local)
            boss3.close_shared_ssh_connections.assert_called_once()
            reset3.assert_called_once_with({'box-a', 'box-b'}, include_all_config_hosts=True)
            self.assertEqual(notify3.call_args[0][2], 'SSH ControlMaster reset')

            # 4. Explicit host argument resets only that host regardless of active pane.
            boss4, reset4, notify4 = _invoke(['kitten.py', 'reset_ssh', 'box-b'], win_local)
            boss4.close_shared_ssh_connections.assert_not_called()
            reset4.assert_called_once_with({'box-b'}, include_all_config_hosts=False)
            self.assertIn('box-b', notify4.call_args[0][2])

    def test_sticky_meta_updates_on_reconnect_and_survives_local_zmx_glitch(self) -> None:
        host = 'devbox'
        t0 = time.monotonic()
        with mock.patch.object(telemetry.time, 'monotonic', return_value=t0):
            telemetry._apply_remote_host_result(
                host,
                {
                    'cpu_pct': 10,
                    'ram_pct': 20,
                    'disk_pct': 30,
                    'os_id': 'arch',
                    'session_cwds': {'kmux_w5_p1': '/srv/src/app', 'kmux_w5_p2': '/srv/src/old'},
                    'session_cmds': {},
                    'ws_owners': {},
                    'updated_at': t0,
                    'ok': True,
                },
            )
        # Expire volatile stats (>60s disconnect)
        with mock.patch.object(telemetry.time, 'monotonic', return_value=t0 + 65.0):
            telemetry._apply_remote_host_result(host, None)
            self.assertIsNone(telemetry.get_host_telemetry(host))
            self.assertEqual(telemetry.get_cached_os_id(host), 'arch')
            self.assertEqual(telemetry.get_cached_session_cwd(host, 'kmux_w5_p1'), '/srv/src/app')

        # Reconnect poll succeeds: p1 moved to svc, p2 closed -> sticky updates & prunes closed p2
        t1 = t0 + 70.0
        with mock.patch.object(telemetry.time, 'monotonic', return_value=t1):
            telemetry._apply_remote_host_result(
                host,
                {
                    'cpu_pct': 15,
                    'ram_pct': 25,
                    'disk_pct': 30,
                    'os_id': 'arch',
                    'session_cwds': {'kmux_w5_p1': '/srv/src/svc'},
                    'session_cmds': {},
                    'ws_owners': {},
                    'updated_at': t1,
                    'ok': True,
                },
            )
            self.assertIsNotNone(telemetry.get_host_telemetry(host))
            self.assertEqual(telemetry.get_cached_session_cwd(host, 'kmux_w5_p1'), '/srv/src/svc')
            self.assertIsNone(telemetry.get_cached_session_cwd(host, 'kmux_w5_p2'))

        # Local poll glitch (_zmx_cmd_ok=False) preserves prior sticky session_cwds
        loc_good = {
            'cpu_pct': 5, 'ram_pct': 40, 'disk_pct': 50, 'load1': '0.20',
            'session_cwds': {'kmux_l1_p1': '/Users/alice/project'},
            'session_cmds': {}, 'session_cmd_argvs': {}, 'session_cmd_chains': {},
            '_zmx_cmd_ok': True, 'updated_at': t1, 'ok': True,
        }
        loc_glitch = {
            'cpu_pct': 6, 'ram_pct': 41, 'disk_pct': 50, 'load1': '0.25',
            'session_cwds': {}, 'session_cmds': {}, 'session_cmd_argvs': {}, 'session_cmd_chains': {},
            '_zmx_cmd_ok': False, 'updated_at': t1 + 4.0, 'ok': True,
        }
        with mock.patch.object(telemetry, '_fetch_local_metrics', side_effect=[loc_good, loc_glitch]):
            telemetry._telemetry_poll_once()
            self.assertEqual(telemetry.get_cached_session_cwd('local', 'kmux_l1_p1'), '/Users/alice/project')
            telemetry._telemetry_poll_once()
            self.assertEqual(telemetry.get_cached_session_cwd('local', 'kmux_l1_p1'), '/Users/alice/project')

    def test_sticky_never_overrides_newer_osc_remote_cwd_or_rewrites_watcher(self) -> None:
        """Regression test (F1): stale/sticky telemetry must never overwrite or outrank a newer OSC remote_cwd."""
        host = 'devbox'
        ws_id = 'ws6'
        sess = 'kmux_ws6_p1'
        sname = shpool_state.make_kitty_session_name(host, ws_id)

        w = _FakeWin(
            601,
            user_vars={'shpool_host': host, 'shpool_session': sess, 'remote_cwd': '/srv/src/old'},
            session_name=sname,
        )
        registry.register_pane(w.id, host=host, session=sess, ws_id=ws_id, ws_name='proj')
        tab = _FakeTab(610, [w], name='', session_name=sname)
        tm = _FakeTM(1, [tab], active_tab=tab)
        boss = _FakeBoss([tm])

        t0 = time.monotonic()
        with mock.patch.object(telemetry.time, 'monotonic', return_value=t0):
            telemetry._apply_remote_host_result(
                host,
                {
                    'cpu_pct': 12,
                    'ram_pct': 30,
                    'disk_pct': 40,
                    'os_id': 'debian',
                    'session_cwds': {sess: '/srv/src/old'},
                    'session_cmds': {},
                    'ws_owners': {},
                    'updated_at': t0,
                    'ok': True,
                },
            )

        # Case 1: Transient poll failure (t+20s, ok=False dimmed volatile) while pane's own SSH stays up
        with mock.patch.object(telemetry.time, 'monotonic', return_value=t0 + 20.0):
            telemetry._apply_remote_host_result(host, None)
            w.user_vars['remote_cwd'] = '/srv/src/mid'
            with _with_watcher_module() as watcher_mod:
                # Watcher must NOT overwrite newer remote_cwd using failed (ok=False) telemetry
                self.assertFalse(watcher_mod._sync_live_cwds_to_user_vars(boss))
                self.assertEqual(w.user_vars['remote_cwd'], '/srv/src/mid')
                # resolve_window_cwd must prefer newer remote_cwd over stale ok=False / sticky
                self.assertEqual(telemetry.resolve_window_cwd(w), '/srv/src/mid')
                # Firing OSC remote_cwd updates sticky metadata so tab_bar/actions_nav never freeze either
                with mock.patch.object(watcher_mod, 'schedule_workspace_save'):
                    watcher_mod.on_set_user_var(boss, w, {'key': 'remote_cwd', 'value': '/srv/src/mid'})
                self.assertEqual(telemetry.get_cached_session_cwd(host, sess), '/srv/src/mid')

        # Case 2: Extended telemetry outage (t+300s, volatile expired) while pane's own SSH stays up
        with mock.patch.object(telemetry.time, 'monotonic', return_value=t0 + 300.0):
            telemetry._apply_remote_host_result(host, None)
            self.assertIsNone(telemetry.get_host_telemetry(host))

            # Even before watcher.on_set_user_var fires, neither watcher sync nor resolve_window_cwd regresses
            w.user_vars['remote_cwd'] = '/srv/src/new'
            with _with_watcher_module() as watcher_mod:
                self.assertFalse(watcher_mod._sync_live_cwds_to_user_vars(boss))
                self.assertEqual(w.user_vars['remote_cwd'], '/srv/src/new')
                self.assertEqual(telemetry.resolve_window_cwd(w), '/srv/src/new')

                # And when OSC SetUserVar=remote_cwd fires, sticky metadata updates to /srv/src/new immediately
                with mock.patch.object(watcher_mod, 'schedule_workspace_save'):
                    watcher_mod.on_set_user_var(boss, w, {'key': 'remote_cwd', 'value': '/srv/src/new'})
                self.assertEqual(telemetry.get_cached_session_cwd(host, sess), '/srv/src/new')
                self.assertEqual(telemetry.get_cached_os_id(host), 'debian')


if __name__ == '__main__':
    unittest.main()
