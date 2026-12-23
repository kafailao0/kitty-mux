"""Unit tests for declarative `[goto]` jump table in `kitty_mux.toml`."""

from __future__ import annotations

import os
import sys
import tempfile
import types
import unittest
from typing import Any
from unittest import mock

_TESTS_DIR = os.path.dirname(os.path.realpath(__file__))
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)
import _bootstrap  # noqa: E402,F401

from kitty_mux import actions_nav
from kitty_mux import config as mux_config
from kitty_mux import hotkeys_panel
from kitty_mux import registry


class _FakeWindow:
    def __init__(self, wid: int, *, title: str = '', user_vars: dict[str, str] | None = None, session_name: str = '') -> None:
        self.id = wid
        self.destroyed = False
        self.title = title
        self.user_vars = dict(user_vars or {})
        self.created_in_session_name = session_name
        self._tab: '_FakeTab | None' = None
        self.child = mock.Mock(argv=[], foreground_processes=[])

    def tabref(self) -> '_FakeTab | None':
        return self._tab


class _FakeTab:
    def __init__(self, tid: int, *, name: str = '', title: str = '', session_name: str = '') -> None:
        self.id = tid
        self.name = name
        self.title = title
        self.created_in_session_name = session_name
        self._tm: '_FakeTabManager | None' = None
        self.windows: list[_FakeWindow] = []
        self.active_window: _FakeWindow | None = None

    def tab_manager_ref(self) -> '_FakeTabManager | None':
        return self._tm

    def add_window(self, w: _FakeWindow) -> _FakeWindow:
        w._tab = self
        self.windows.append(w)
        if self.active_window is None:
            self.active_window = w
        return w


class _FakeTabManager:
    def __init__(self, ow_id: int, tabs: list[_FakeTab]) -> None:
        self.os_window_id = ow_id
        self.tabs = list(tabs)
        for t in self.tabs:
            t._tm = self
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
        self.active_window = next(iter(self.window_id_map.values()), None)
        self.launched: list[tuple[str, ...]] = []

    def launch(self, *args: str) -> Any:
        self.launched.append(tuple(args))
        return _FakeWindow(999)


class TestGotoConfig(unittest.TestCase):
    def setUp(self) -> None:
        registry.reset_for_tests()
        mux_config._CACHE = None
        mux_config._CACHE_MTIME = -1.0
        mux_config._CACHE_LOCAL_MTIME = -1.0
        mux_config._CACHE_PATH = ''
        mux_config.clear_remote_host_config_cache()

    def tearDown(self) -> None:
        registry.reset_for_tests()
        mux_config._CACHE = None
        mux_config._CACHE_MTIME = -1.0
        mux_config._CACHE_LOCAL_MTIME = -1.0
        mux_config._CACHE_PATH = ''
        mux_config.clear_remote_host_config_cache()

    def _with_toml(self, content: str) -> Any:
        td = tempfile.TemporaryDirectory()
        p = os.path.join(td.name, 'kitty_mux.toml')
        with open(p, 'w', encoding='utf-8') as f:
            f.write(content)
        env_patch = mock.patch.dict(os.environ, {'KITTY_MUX_CONFIG': p})
        return td, p, env_patch

    def test_toml_parsing_inline_nested_shorthand_and_alias_resolution(self) -> None:
        toml_src = """
[statusbar.host_aliases]
"devbox.example.com" = "devbox"

[goto]
m = { icon = "󰇮", title_regex = "^mail(-tui)?([·(].*)?$", label = "mail-tui" }
e = { icon = "", label = "food-tui", action = "custom_food" }
s = "pick"

[goto.n]
icon = "󰎚"
title_regex = "^notes"
label = "notes"
cmd = "nvim ~/notes.md"
host = "devbox"
launch_type = "overlay"
cwd = "~/docs"
workspace = "main"
"""
        td, _p, env_patch = self._with_toml(toml_src)
        try:
            with env_patch:
                mux_config.reload_config()
                entries = mux_config.get_goto_entries()
                self.assertEqual(list(entries.keys()), ['m', 'e', 's', 'n'])
                self.assertEqual(entries['m']['icon'], '󰇮')
                self.assertEqual(entries['m']['title_regex'], '^mail(-tui)?([·(].*)?$')
                self.assertEqual(entries['m']['label'], 'mail-tui')
                self.assertEqual(entries['e']['action'], 'custom_food')
                self.assertEqual(entries['s']['action'], 'pick')
                self.assertEqual(entries['n']['cmd'], 'nvim ~/notes.md')
                self.assertEqual(entries['n']['launch_type'], 'overlay')
                self.assertEqual(entries['n']['workspace'], 'main')

                # Uppercase fallback when 'M' is not separately defined
                self.assertIsNotNone(mux_config.get_goto_entry('M'))
                self.assertEqual(mux_config.get_goto_entry('M')['label'], 'mail-tui')
                self.assertIsNone(mux_config.get_goto_entry('z'))

                # Reverse alias lookup
                self.assertEqual(mux_config.resolve_host_alias('devbox'), 'devbox.example.com')
                self.assertEqual(mux_config.resolve_host_alias('other.host'), 'other.host')

                # Also verify Python 3.9 fallback parser parses identical entries
                fb = mux_config._parse_toml_fallback(toml_src)
                self.assertEqual(fb['goto']['m']['icon'], '󰇮')
                self.assertEqual(fb['goto']['n']['launch_type'], 'overlay')
        finally:
            td.cleanup()

    def test_goto_key_jump_action_notify_and_unbound(self) -> None:
        toml_src = """
[goto]
m = { icon = "󰇮", title_regex = "^mail", label = "mail-tui" }
c = { icon = "", title_regex = "^chat", label = "chat-tui" }
e = { icon = "", label = "food-tui", action = "plugin_food" }
"""
        td, _p, env_patch = self._with_toml(toml_src)
        try:
            with env_patch:
                mux_config.reload_config()
                t1 = _FakeTab(1, title='shell')
                t2 = _FakeTab(2, title='other')
                t3 = _FakeTab(3, title='chat-tui')
                w1 = t1.add_window(_FakeWindow(101))
                t2.add_window(_FakeWindow(102, user_vars={'pin_icon': '󰇮'}))
                t3.add_window(_FakeWindow(103, title='chat-tui'))
                tm = _FakeTabManager(1, [t1, t2, t3])
                boss = _FakeBoss([tm])

                with mock.patch.object(actions_nav, '_activate_matched_tab') as m_act, \
                     mock.patch.object(actions_nav.common, 'notify') as m_notif, \
                     mock.patch('kitty_mux.plugins.dispatch_action', return_value=True) as m_plug:
                    # 1. Matches by pin_icon
                    actions_nav.handle_goto_key(['kitten', 'goto_key', 'm'], 101, boss, w1, t1)
                    m_act.assert_called_once_with(boss, tm, t2)

                    # 2. Matches by title_regex fallback
                    m_act.reset_mock()
                    actions_nav.handle_goto_key(['kitten', 'goto_key', 'c'], 101, boss, w1, t1)
                    m_act.assert_called_once_with(boss, tm, t3)

                    # 3. Dispatches plugin action
                    actions_nav.handle_goto_key(['kitten', 'goto_key', 'e'], 101, boss, w1, t1)
                    m_plug.assert_called_once_with('plugin_food', ['kitten', 'plugin_food'], 101, boss)

                    # 4. Unbound key is silent no-op (no notify, no activate)
                    m_act.reset_mock()
                    actions_nav.handle_goto_key(['kitten', 'goto_key', 'z'], 101, boss, w1, t1)
                    m_act.assert_not_called()
                    m_notif.assert_not_called()

                    # 5. Configured tab missing and no cmd -> notifies
                    t2.windows[0].user_vars.clear()
                    actions_nav.handle_goto_key(['kitten', 'goto_key', 'm'], 101, boss, w1, t1)
                    m_notif.assert_called_once()
                    self.assertIn('mail-tui', m_notif.call_args[0][3])
        finally:
            td.cleanup()

    def test_goto_key_fallback_launch_workspace_standalone_and_overlay(self) -> None:
        toml_src = """
[statusbar.host_aliases]
"devbox.example.com" = "devbox"

[goto]
m = { icon = "󰇮", title_regex = "^mail", label = "mail", cmd = "mail-tui", host = "devbox", launch_type = "tab", workspace = "dash" }
s = { icon = "", title_regex = "^solo", label = "solo", cmd = "htop", host = "other.example.com", launch_type = "tab" }
o = { icon = "", label = "menu", cmd = "menu-tui", host = "local", launch_type = "overlay", cwd = "/tmp" }
"""
        td, _p, env_patch = self._with_toml(toml_src)
        try:
            with env_patch:
                mux_config.reload_config()
                sn_work = 'devbox.example.com:w1'
                sn_dash = 'devbox.example.com:w2'
                registry.register_os_window_workspace(
                    1, host='devbox.example.com', ws_id='w1', ws_name='work',
                    client_id='c1', owner_host='mac', session_name=sn_work,
                )
                registry.register_os_window_workspace(
                    1, host='devbox.example.com', ws_id='w2', ws_name='dash',
                    client_id='c1', owner_host='mac', session_name=sn_dash,
                )
                t_work = _FakeTab(10, title='code', session_name=sn_work)
                t_dash = _FakeTab(11, title='dash', session_name=sn_dash)
                w_work = t_work.add_window(_FakeWindow(101, session_name=sn_work))
                t_dash.add_window(_FakeWindow(102, session_name=sn_dash))
                tm = _FakeTabManager(1, [t_work, t_dash])
                boss = _FakeBoss([tm])

                launched_ws: list[tuple[Any, ...]] = []

                def _fake_launch_shpool(*a: Any, **kw: Any) -> Any:
                    launched_ws.append((a, kw))
                    return _FakeWindow(201, session_name=sn_dash)

                with mock.patch.object(actions_nav.common, 'launch_remote_shpool', side_effect=_fake_launch_shpool), \
                     mock.patch.object(actions_nav, '_persist_pane_vars_for_windows') as m_persist, \
                     mock.patch.object(actions_nav.ws_sync, 'schedule_save') as m_save:
                    # 1. Missing managed tab -> launches inside preferred workspace 'dash' on devbox.example.com
                    actions_nav.handle_goto_key(['kitten', 'goto_key', 'm'], 101, boss, w_work, t_work)
                    self.assertEqual(len(launched_ws), 1)
                    l_pos, l_kw = launched_ws[0]
                    self.assertEqual(l_pos[1], 'devbox.example.com')
                    self.assertEqual(l_pos[4], 'tab')
                    self.assertEqual(l_kw['ws_id'], 'w2')
                    self.assertEqual(l_kw['ws_name'], 'dash')
                    self.assertEqual(l_kw['pin_icon'], '󰇮')
                    self.assertEqual(l_kw['exec_cmd'], 'mail-tui')
                    self.assertIs(tm.active_tab, t_dash)
                    m_persist.assert_called_once()
                    m_save.assert_called_once_with(boss, 1, session_name=sn_dash)

                    # 2. Missing tab on host with NO open workspace -> standalone Kitty tab via SSH
                    actions_nav.handle_goto_key(['kitten', 'goto_key', 's'], 101, boss, w_work, t_work)
                    self.assertEqual(len(boss.launched), 1)
                    s_args = boss.launched[0]
                    self.assertIn('--type=tab', s_args)
                    self.assertIn('--var=pin_icon=', s_args)
                    self.assertIn('other.example.com', s_args)

                    # 3. Direct local overlay
                    actions_nav.handle_goto_key(['kitten', 'goto_key', 'o'], 101, boss, w_work, t_work)
                    self.assertEqual(len(boss.launched), 2)
                    o_args = boss.launched[1]
                    self.assertIn('--type=overlay', o_args)
                    self.assertIn('--cwd=/tmp', o_args)
                    self.assertIn('menu-tui', o_args)
        finally:
            td.cleanup()

    def test_hotkeys_panel_populates_goto_section_and_ignores_generic_dispatchers(self) -> None:
        toml_src = """
[goto]
m = { icon = "󰇮", title_regex = "^mail", label = "mail-tui" }
e = { icon = "", label = "food-tui", action = "custom_food" }
"""
        td, _p, env_patch = self._with_toml(toml_src)
        try:
            kitty_conf = os.path.join(td.name, 'kitty.conf')
            mux_conf = os.path.join(os.path.dirname(_TESTS_DIR), 'kitty_mux.conf')
            with open(kitty_conf, 'w', encoding='utf-8') as f:
                f.write(f'include {mux_conf}\n')
                # Explicit override in kitty.conf should merge and win for 'x'
                f.write('map --mode goto x kitten kitty_mux/kitten.py goto_tab  ^exp exp-tui\n')

            with env_patch:
                mux_config.reload_config()
                parsed = hotkeys_panel.parse_kitty_hotkeys(kitty_conf)
                self.assertIn('goto', parsed)
                goto_items = parsed['goto']
                # Should contain m, e, and explicit override x — NOT the 62 generic goto_key a..z/0..9/A..Z bindings!
                self.assertEqual(len(goto_items), 3)
                joined = '\n'.join(f'{k}: {d}' for k, d in goto_items)
                self.assertIn('󰇮 mail-tui', joined)
                self.assertIn(' food-tui', joined)
                self.assertIn(' exp-tui', joined)
        finally:
            td.cleanup()

    def test_goto_key_matches_workspace_label_cwd_regex_and_case_sensitivity(self) -> None:
        toml_src = """
[statusbar]
path_workspace_patterns = ["^/work/[^/]+/([^/]+)(?:/.*)?$"]

[goto]
d = { icon = "󰈙", title_regex = "^docs$", label = "docs" }
D = { icon = "", title_regex = "^dev$", cwd_regex = "/dev(/|$)", label = "dev" }
K = { icon = "󰄛", title_regex = "^kitty[_-]mux$", cwd_regex = "/kitty_mux(/|$)", label = "kitty_mux" }
"""
        td, _p, env_patch = self._with_toml(toml_src)
        try:
            with env_patch:
                mux_config.reload_config()
                t_docs = _FakeTab(1, title='docs')
                t_dev = _FakeTab(2, title='agent')
                t_dev1 = _FakeTab(3, title='agent')
                t_kmux = _FakeTab(4, title='agent: kitty')
                w1 = t_docs.add_window(_FakeWindow(101, user_vars={'pin_icon': '󰈙'}))
                t_dev.add_window(_FakeWindow(102, title='agent', user_vars={'remote_cwd': '/work/u/dev/src'}))
                t_dev1.add_window(_FakeWindow(103, title='agent', user_vars={'remote_cwd': '/work/u/dev1/src'}))
                t_kmux.add_window(_FakeWindow(104, title='agent: kitty', user_vars={'remote_cwd': '/home/u/.config/kitty/kitty_mux'}))
                tm = _FakeTabManager(1, [t_docs, t_dev1, t_dev, t_kmux])
                boss = _FakeBoss([tm])

                with mock.patch.object(actions_nav, '_activate_matched_tab') as m_act:
                    # Lowercase 'd' hits docs; uppercase 'D' hits dev (NOT dev1) via rendered workspace label / cwd_regex
                    actions_nav.handle_goto_key(['kitten', 'goto_key', 'd'], 101, boss, w1, t_docs)
                    m_act.assert_called_once_with(boss, tm, t_docs)

                    m_act.reset_mock()
                    actions_nav.handle_goto_key(['kitten', 'goto_key', 'D'], 101, boss, w1, t_docs)
                    m_act.assert_called_once_with(boss, tm, t_dev)

                    m_act.reset_mock()
                    actions_nav.handle_goto_key(['kitten', 'goto_key', 'K'], 101, boss, w1, t_docs)
                    m_act.assert_called_once_with(boss, tm, t_kmux)
        finally:
            td.cleanup()

    def test_goto_key_ranks_primary_pin_over_secondary_split_and_scopes_host_workspace(self) -> None:
        toml_src = """
[statusbar]
path_workspace_patterns = ["^/work/[^/]+/([^/]+)(?:/.*)?$"]

[statusbar.host_aliases]
"devbox.example.com" = "devbox"

[goto]
d = { icon = "󰈙", title_regex = "^docs(-tui)?([·(].*)?$", label = "docs-tui", host = "*.example.com", workspace = "dash" }
x = { icon = "", title_regex = "^exp(-tui)?([·(].*)?$", label = "exp-tui", host = "devbox", workspace = "dash" }
D = { icon = "", title_regex = "^dev$", cwd_regex = "^/work/[^/]+/dev(/|$)", label = "dev", host = "*.example.com", workspace = "dash" }
K = { icon = "󰄛", title_regex = "^kitty[_-]mux$", cwd_regex = "/kitty_mux(/|$)", label = "kitty_mux", host = "local" }
"""
        td, _p, env_patch = self._with_toml(toml_src)
        try:
            with env_patch:
                mux_config.reload_config()
                sn_work = 'devbox.example.com:w1'
                sn_dash = 'devbox.example.com:w2'
                sn_other = 'otherbox.org:w3'
                sn_local = 'local:w4'
                registry.register_os_window_workspace(
                    1, host='devbox.example.com', ws_id='w1', ws_name='work',
                    client_id='c1', owner_host='mac', session_name=sn_work,
                )
                registry.register_os_window_workspace(
                    1, host='devbox.example.com', ws_id='w2', ws_name='dash',
                    client_id='c1', owner_host='mac', session_name=sn_dash,
                )
                registry.register_os_window_workspace(
                    1, host='otherbox.org', ws_id='w3', ws_name='remote',
                    client_id='c1', owner_host='mac', session_name=sn_other,
                )
                registry.register_os_window_workspace(
                    1, host='local', ws_id='w4', ws_name='main',
                    client_id='c1', owner_host='mac', session_name=sn_local,
                )

                # Tab 1 (earlier): multi-pane coding tab whose secondary split has stale pin_icon=󰈙 and cwd=/work/u/dev/src
                t_stale = _FakeTab(1, title='Agent: PR 123', session_name=sn_work)
                w_cur = t_stale.add_window(_FakeWindow(
                    101, title='Agent: PR 123', session_name=sn_work,
                    user_vars={'shpool_host': 'devbox.example.com', 'shpool_session': 'kmux_w1_p1', 'remote_cwd': '/work/u/proj/src'},
                ))
                t_stale.add_window(_FakeWindow(
                    102, title='vcs-dash', session_name=sn_work,
                    user_vars={'shpool_host': 'devbox.example.com', 'shpool_session': 'kmux_w1_p2', 'kmux_aux_pane': '1', 'remote_cwd': '/work/u/proj/src'},
                ))
                t_stale.add_window(_FakeWindow(
                    103, title='doc:Design Spec', session_name=sn_work,
                    user_vars={'shpool_host': 'devbox.example.com', 'shpool_session': 'kmux_w1_p3', 'pin_icon': '󰈙', 'remote_cwd': '/work/u/dev/src'},
                ))

                # Tab 2: remote host (otherbox.org) renamed 'dotfiles' in /home/u/.config/kitty/kitty_mux
                t_remote_kmux = _FakeTab(2, name='dotfiles', title='dotfiles', session_name=sn_other)
                t_remote_kmux.add_window(_FakeWindow(
                    104, title='agent', session_name=sn_other,
                    user_vars={'shpool_host': 'otherbox.org', 'shpool_session': 'kmux_w3_p1', 'remote_cwd': '/home/u/.config/kitty/kitty_mux'},
                ))

                # Tab 3: local kitty_mux tab
                t_local_kmux = _FakeTab(3, title='Agent: Kitty-Mux', session_name=sn_local)
                t_local_kmux.add_window(_FakeWindow(
                    105, title='Agent: Kitty-Mux', session_name=sn_local,
                    user_vars={'shpool_host': 'local', 'shpool_session': 'kmux_w4_p1', 'remote_cwd': '/Users/u/.config/kitty/kitty_mux'},
                ))

                # Tab 4: exp-tui split tab (pane 1 Agent in exp-tui, pane 2 pinned exp-tui)
                t_exp = _FakeTab(4, title='exp-tui', session_name=sn_dash)
                t_exp.add_window(_FakeWindow(
                    106, title='Agent', session_name=sn_dash,
                    user_vars={'shpool_host': 'devbox.example.com', 'shpool_session': 'kmux_w2_p1', 'remote_cwd': '/work/u/exp-tui/src'},
                ))
                t_exp.add_window(_FakeWindow(
                    107, title='exp-tui', session_name=sn_dash,
                    user_vars={'shpool_host': 'devbox.example.com', 'shpool_session': 'kmux_w2_p2', 'pin_icon': '', 'remote_cwd': '/home/u'},
                ))

                # Tab 5 (later): real dedicated pinned docs-tui tab in 'dash' workspace
                t_docs = _FakeTab(5, title='docs-tui', session_name=sn_dash)
                t_docs.add_window(_FakeWindow(
                    108, title='docs-tui', session_name=sn_dash,
                    user_vars={'shpool_host': 'devbox.example.com', 'shpool_session': 'kmux_w2_p3', 'pin_icon': '󰈙', 'remote_cwd': '/home/u'},
                ))

                # Tab 6 (later): real dev tab (primary pane in /work/u/dev/src + aux vcs-dash)
                t_dev = _FakeTab(6, title='Agent', session_name=sn_dash)
                t_dev.add_window(_FakeWindow(
                    109, title='Agent', session_name=sn_dash,
                    user_vars={'shpool_host': 'devbox.example.com', 'shpool_session': 'kmux_w2_p4', 'remote_cwd': '/work/u/dev/src'},
                ))
                t_dev.add_window(_FakeWindow(
                    110, title='vcs-dash', session_name=sn_dash,
                    user_vars={'shpool_host': 'devbox.example.com', 'shpool_session': 'kmux_w2_p5', 'kmux_aux_pane': '1', 'remote_cwd': '/work/u/dev/src'},
                ))

                tm = _FakeTabManager(1, [t_stale, t_remote_kmux, t_local_kmux, t_exp, t_docs, t_dev])
                boss = _FakeBoss([tm])

                with mock.patch.object(actions_nav, '_activate_matched_tab') as m_act, \
                     mock.patch.object(actions_nav.common, 'notify') as m_notif:
                    # 1. Cmd+G d picks dedicated pinned docs-tui (Tab 5), NOT stale split pin in Tab 1
                    actions_nav.handle_goto_key(['kitten', 'goto_key', 'd'], 101, boss, w_cur, t_stale)
                    m_act.assert_called_once_with(boss, tm, t_docs)

                    # 2. Even if main docs-tui temporarily shows a doc title, primary pin still beats secondary split pin
                    m_act.reset_mock()
                    t_docs.title = 'doc:Active Doc'
                    t_docs.windows[0].title = 'doc:Active Doc'
                    actions_nav.handle_goto_key(['kitten', 'goto_key', 'd'], 101, boss, w_cur, t_stale)
                    m_act.assert_called_once_with(boss, tm, t_docs)

                    # 3. Cmd+G x still matches 2-pane exp-tui tab where pane 2 holds pin_icon
                    m_act.reset_mock()
                    actions_nav.handle_goto_key(['kitten', 'goto_key', 'x'], 101, boss, w_cur, t_stale)
                    m_act.assert_called_once_with(boss, tm, t_exp)

                    # 4. Cmd+G D picks Tab 6 (primary pane in dev), NOT Tab 1 (secondary split in dev)
                    m_act.reset_mock()
                    actions_nav.handle_goto_key(['kitten', 'goto_key', 'D'], 101, boss, w_cur, t_stale)
                    m_act.assert_called_once_with(boss, tm, t_dev)

                    # 5. Cmd+G K with host="local" picks local kitty_mux (Tab 3), ignoring remote Tab 2
                    m_act.reset_mock()
                    actions_nav.handle_goto_key(['kitten', 'goto_key', 'K'], 101, boss, w_cur, t_stale)
                    m_act.assert_called_once_with(boss, tm, t_local_kmux)

                    # 6. If local kitty_mux tab closes, Cmd+G K with host="local" does NOT jump to otherbox.org
                    m_act.reset_mock()
                    tm.tabs.remove(t_local_kmux)
                    actions_nav.handle_goto_key(['kitten', 'goto_key', 'K'], 101, boss, w_cur, t_stale)
                    m_act.assert_not_called()
                    m_notif.assert_called_once()

                    # 7. Unpinned single-pane tab beats earlier multi-pane tab whose active secondary split has matching tab.title
                    m_act.reset_mock()
                    t_stale.windows[2].user_vars.pop('pin_icon', None)
                    t_stale.windows[2].title = 'docs-tui'
                    t_stale.title = 'docs-tui'
                    t_docs.windows[0].user_vars.pop('pin_icon', None)
                    t_docs.title = 'docs-tui'
                    t_docs.windows[0].title = 'docs-tui'
                    actions_nav.handle_goto_key(['kitten', 'goto_key', 'd'], 101, boss, w_cur, t_stale)
                    m_act.assert_called_once_with(boss, tm, t_docs)

                    # 8. Workspace is a preference, not a hard exclusion: moving docs-tui to another workspace on same host still matches
                    m_act.reset_mock()
                    t_docs.created_in_session_name = sn_work
                    t_docs.windows[0].created_in_session_name = sn_work
                    t_docs.windows[0].user_vars['pin_icon'] = '󰈙'
                    actions_nav.handle_goto_key(['kitten', 'goto_key', 'd'], 101, boss, w_cur, t_stale)
                    m_act.assert_called_once_with(boss, tm, t_docs)
        finally:
            td.cleanup()

    def test_os_window_dependent_goto_hosts_overrides_precedence_and_hotkeys(self) -> None:
        toml_src = """
[statusbar.host_aliases]
"workbox.example.com" = "workbox"

[goto]
m = { icon = "󰇮", title_regex = "^mail(-tui)?(\\\\s*[·(].*)?$", label = "work-mail", host = "*.example.com", workspace = "dev" }
c = { icon = "", title_regex = "^chat", label = "work-chat", host = "*.example.com", workspace = "dev" }
e = { icon = "", label = "cafeteria", action = "plugin_food" }
K = { icon = "󰄛", title_regex = "^kitty[_-]mux$", cwd_regex = "/kitty_mux(/|$)", label = "kitty_mux", host = "local" }

[goto.hosts.personal]
m = { icon = "󰇮", title_regex = "^mail(-tui)?(\\\\s*[·(].*)?$", label = "personal-mail" }
e = false

[goto.hosts."workbox:alt"]
m = { icon = "󰇮", title_regex = "^mail", label = "alt-mail" }

[goto.hosts."*.example.com"]
x = { icon = "", title_regex = "^exp", label = "glob-exp" }
"""
        td, _p, env_patch = self._with_toml(toml_src)
        try:
            with env_patch:
                mux_config.reload_config()

                # 1. Global table ignores reserved `hosts` sub-table
                base_entries = mux_config.get_goto_entries()
                self.assertEqual(list(base_entries.keys()), ['m', 'c', 'e', 'K'])
                self.assertNotIn('hosts', base_entries)

                # 2. Personal host override replaces `m` (inheriting default host="personal"), unbinds `e`, keeps `c` and `K`
                pers_entries = mux_config.get_goto_entries(host='personal', workspaces=('main',))
                self.assertEqual(pers_entries['m']['label'], 'personal-mail')
                self.assertEqual(pers_entries['m']['host'], 'personal')
                self.assertNotIn('e', pers_entries)
                self.assertEqual(pers_entries['c']['label'], 'work-chat')
                self.assertEqual(pers_entries['K']['label'], 'kitty_mux')

                # 3. Host:workspace selector beats host glob and inherits both host & workspace
                alt_entries = mux_config.get_goto_entries(host='workbox.example.com', workspaces=('alt',))
                self.assertEqual(alt_entries['m']['label'], 'alt-mail')
                self.assertEqual(alt_entries['m']['host'], 'workbox')
                self.assertEqual(alt_entries['m']['workspace'], 'alt')
                self.assertEqual(alt_entries['x']['label'], 'glob-exp')
                self.assertEqual(alt_entries['x']['host'], '*.example.com')

                # 4. Fallback TOML parser handles [goto.hosts.*], quoted host:ws & glob headers, and `false`
                fb = mux_config._parse_toml_fallback(toml_src)
                self.assertEqual(fb['goto']['hosts']['personal']['m']['label'], 'personal-mail')
                self.assertIs(fb['goto']['hosts']['personal']['e'], False)
                self.assertEqual(fb['goto']['hosts']['workbox:alt']['m']['label'], 'alt-mail')
                self.assertEqual(fb['goto']['hosts']['*.example.com']['x']['label'], 'glob-exp')

                # 5. Live multi-OS-window dispatch:
                # OSW 1: local kitty_mux + workbox (dev) with work mail-tui
                # OSW 2: personal (main) with personal mail-tui
                sn_local = 'local:wl'
                sn_work = 'workbox.example.com:ww'
                sn_pers = 'personal:wp'
                registry.register_os_window_workspace(
                    1, host='local', ws_id='wl', ws_name='main',
                    client_id='c1', owner_host='mac', session_name=sn_local,
                )
                registry.register_os_window_workspace(
                    1, host='workbox.example.com', ws_id='ww', ws_name='dev',
                    client_id='c1', owner_host='mac', session_name=sn_work,
                )
                registry.register_os_window_workspace(
                    2, host='personal', ws_id='wp', ws_name='main',
                    client_id='c1', owner_host='mac', session_name=sn_pers,
                )

                t_local = _FakeTab(1, title='kitty_mux', session_name=sn_local)
                w_local = t_local.add_window(_FakeWindow(
                    101, title='kitty_mux', session_name=sn_local,
                    user_vars={'shpool_host': 'local', 'remote_cwd': '/Users/u/.config/kitty/kitty_mux'},
                ))
                t_work_code = _FakeTab(2, title='code', session_name=sn_work)
                w_work_code = t_work_code.add_window(_FakeWindow(
                    102, title='code', session_name=sn_work,
                    user_vars={'shpool_host': 'workbox.example.com'},
                ))
                t_work_mail = _FakeTab(3, title='mail-tui', session_name=sn_work)
                t_work_mail.add_window(_FakeWindow(
                    103, title='mail-tui', session_name=sn_work,
                    user_vars={'shpool_host': 'workbox.example.com', 'pin_icon': '󰇮'},
                ))

                t_pers_code = _FakeTab(4, title='dash', session_name=sn_pers)
                w_pers_code = t_pers_code.add_window(_FakeWindow(
                    201, title='dash', session_name=sn_pers,
                    user_vars={'shpool_host': 'personal'},
                ))
                t_pers_mail = _FakeTab(5, title='mail-tui', session_name=sn_pers)
                t_pers_mail.add_window(_FakeWindow(
                    202, title='mail-tui', session_name=sn_pers,
                    user_vars={'shpool_host': 'personal', 'pin_icon': '󰇮'},
                ))

                tm_work = _FakeTabManager(1, [t_local, t_work_code, t_work_mail])
                tm_pers = _FakeTabManager(2, [t_pers_code, t_pers_mail])
                boss = _FakeBoss([tm_work, tm_pers])

                with mock.patch.object(actions_nav, '_activate_matched_tab') as m_act, \
                     mock.patch.object(actions_nav.common, 'notify') as m_notif, \
                     mock.patch('kitty_mux.plugins.dispatch_action', return_value=True) as m_plug:
                    # In OSW 2 (personal): Cmd+G m -> personal mail-tui
                    boss.active_tab_manager = tm_pers
                    actions_nav.handle_goto_key(['kitten', 'goto_key', 'm'], 201, boss, w_pers_code, t_pers_code)
                    m_act.assert_called_once_with(boss, tm_pers, t_pers_mail)

                    # In OSW 2 (personal): Cmd+G K -> still falls back to global local kitty_mux in OSW 1
                    m_act.reset_mock()
                    actions_nav.handle_goto_key(['kitten', 'goto_key', 'K'], 201, boss, w_pers_code, t_pers_code)
                    m_act.assert_called_once_with(boss, tm_work, t_local)

                    # In OSW 2 (personal): Cmd+G e -> disabled (silent no-op, does not dispatch plugin_food)
                    m_act.reset_mock()
                    actions_nav.handle_goto_key(['kitten', 'goto_key', 'e'], 201, boss, w_pers_code, t_pers_code)
                    m_plug.assert_not_called()
                    m_notif.assert_not_called()

                    # In OSW 1 (workbox tab): Cmd+G m -> work mail-tui
                    boss.active_tab_manager = tm_work
                    m_act.reset_mock()
                    actions_nav.handle_goto_key(['kitten', 'goto_key', 'm'], 102, boss, w_work_code, t_work_code)
                    m_act.assert_called_once_with(boss, tm_work, t_work_mail)

                    # In OSW 1 (local kitty_mux tab): Cmd+G m -> work mail-tui (NOT personal)
                    m_act.reset_mock()
                    actions_nav.handle_goto_key(['kitten', 'goto_key', 'm'], 101, boss, w_local, t_local)
                    m_act.assert_called_once_with(boss, tm_work, t_work_mail)

                    # In OSW 1 (workbox tab): Cmd+G e -> dispatches global plugin_food
                    actions_nav.handle_goto_key(['kitten', 'goto_key', 'e'], 102, boss, w_work_code, t_work_code)
                    m_plug.assert_called_once_with('plugin_food', ['kitten', 'plugin_food'], 102, boss)

                    # Even a local tab opened inside OSW 2 inherits OSW 2's personal override!
                    t_pers_local = _FakeTab(6, title='shell', session_name='')
                    w_pers_local = t_pers_local.add_window(_FakeWindow(203, title='shell', user_vars={'shpool_host': 'local'}))
                    t_pers_local._tm = tm_pers
                    tm_pers.tabs.append(t_pers_local)
                    boss.window_id_map[203] = w_pers_local
                    boss.active_tab_manager = tm_pers
                    m_act.reset_mock()
                    actions_nav.handle_goto_key(['kitten', 'goto_key', 'm'], 203, boss, w_pers_local, t_pers_local)
                    m_act.assert_called_once_with(boss, tm_pers, t_pers_mail)

                # 6. Hotkeys panel reflects the focused OS window's `[goto]` overrides
                kitty_conf = os.path.join(td.name, 'kitty.conf')
                mux_conf = os.path.join(os.path.dirname(_TESTS_DIR), 'kitty_mux.conf')
                with open(kitty_conf, 'w', encoding='utf-8') as f:
                    f.write(f'include {mux_conf}\n')

                pers_parsed = hotkeys_panel.parse_kitty_hotkeys(
                    kitty_conf,
                    context={'os_window_contexts': [['personal', ['main']]]},
                )
                pers_joined = '\n'.join(f'{k}: {d}' for k, d in pers_parsed.get('goto', []))
                self.assertIn('personal-mail', pers_joined)
                self.assertNotIn('cafeteria', pers_joined)
                self.assertIn('kitty_mux', pers_joined)

                work_parsed = hotkeys_panel.parse_kitty_hotkeys(
                    kitty_conf,
                    context={'os_window_contexts': [['local', ['main']], ['workbox.example.com', ['dev']]]},
                )
                work_joined = '\n'.join(f'{k}: {d}' for k, d in work_parsed.get('goto', []))
                self.assertIn('work-mail', work_joined)
                self.assertIn('cafeteria', work_joined)
                self.assertIn('glob-exp', work_joined)

                # 7. detect_hotkeys_pane_context captures focused OS window contexts end-to-end
                from kitty_mux import panel_proto
                detected = panel_proto.detect_hotkeys_pane_context(w_pers_local)
                self.assertEqual(detected['host'], 'local')
                self.assertEqual(detected['os_window_contexts'][0][0], 'local')
                self.assertIn('personal', [c[0] for c in detected['os_window_contexts']])
                e2e_parsed = hotkeys_panel.parse_kitty_hotkeys(kitty_conf, context=detected)
                e2e_joined = '\n'.join(f'{k}: {d}' for k, d in e2e_parsed.get('goto', []))
                self.assertIn('personal-mail', e2e_joined)
                self.assertNotIn('cafeteria', e2e_joined)
        finally:
            td.cleanup()

    def test_find_pinned_tab_prefers_focused_os_window_over_soft_workspace(self) -> None:
        toml_src = """
[goto]
m = { icon = "󰇮", title_regex = "^mail", label = "mail", workspace = "dev" }
"""
        td, _p, env_patch = self._with_toml(toml_src)
        try:
            with env_patch:
                mux_config.reload_config()
                sn_a = 'box-a:wa'
                sn_b = 'box-b:wb'
                registry.register_os_window_workspace(
                    1, host='box-a', ws_id='wa', ws_name='dev',
                    client_id='c1', owner_host='mac', session_name=sn_a,
                )
                registry.register_os_window_workspace(
                    2, host='box-b', ws_id='wb', ws_name='main',
                    client_id='c1', owner_host='mac', session_name=sn_b,
                )
                t_a_code = _FakeTab(1, title='code', session_name=sn_a)
                w_a_code = t_a_code.add_window(_FakeWindow(101, session_name=sn_a, user_vars={'shpool_host': 'box-a'}))
                t_a_mail = _FakeTab(2, title='mail', session_name=sn_a)
                t_a_mail.add_window(_FakeWindow(102, title='mail', session_name=sn_a, user_vars={'shpool_host': 'box-a', 'pin_icon': '󰇮'}))

                t_b_code = _FakeTab(3, title='code', session_name=sn_b)
                w_b_code = t_b_code.add_window(_FakeWindow(201, session_name=sn_b, user_vars={'shpool_host': 'box-b'}))
                t_b_mail = _FakeTab(4, title='mail', session_name=sn_b)
                t_b_mail.add_window(_FakeWindow(202, title='mail', session_name=sn_b, user_vars={'shpool_host': 'box-b', 'pin_icon': '󰇮'}))

                tm_a = _FakeTabManager(1, [t_a_code, t_a_mail])
                tm_b = _FakeTabManager(2, [t_b_code, t_b_mail])
                boss = _FakeBoss([tm_a, tm_b])

                with mock.patch.object(actions_nav, '_activate_matched_tab') as m_act:
                    boss.active_tab_manager = tm_b
                    actions_nav.handle_goto_key(['kitten', 'goto_key', 'm'], 201, boss, w_b_code, t_b_code)
                    m_act.assert_called_once_with(boss, tm_b, t_b_mail)

                    m_act.reset_mock()
                    boss.active_tab_manager = tm_a
                    actions_nav.handle_goto_key(['kitten', 'goto_key', 'm'], 101, boss, w_a_code, t_a_code)
                    m_act.assert_called_once_with(boss, tm_a, t_a_mail)
        finally:
            td.cleanup()

    def test_kitty_mux_conf_binds_goto_key_dispatchers(self) -> None:
        conf_p = os.path.join(os.path.dirname(_TESTS_DIR), 'kitty_mux.conf')
        with open(conf_p, encoding='utf-8') as f:
            txt = f.read()
        for k in ('a', 'm', 'z', '0', '9'):
            self.assertIn(f'map --mode goto {k} kitten kitty_mux/kitten.py goto_key {k}', txt)
        self.assertIn('map --mode goto shift+m kitten kitty_mux/kitten.py goto_key M', txt)

    def test_local_overlay_toml_deep_merges_and_overrides(self) -> None:
        base_toml = """
[statusbar.host_colors]
work = "blue"

[goto]
m = { icon = "M", label = "work-mail", host = "work" }
"""
        local_toml = """
[statusbar.host_colors]
homebox = "mauve"

[transport.hosts]
homebox = "mux"

[goto]
h = { icon = "H", label = "home-notes", host = "homebox" }
"""
        td = tempfile.TemporaryDirectory()
        try:
            base_p = os.path.join(td.name, 'kitty_mux.toml')
            local_p = os.path.join(td.name, 'kitty_mux.local.toml')
            with open(base_p, 'w', encoding='utf-8') as f:
                f.write(base_toml)
            with open(local_p, 'w', encoding='utf-8') as f:
                f.write(local_toml)
            with mock.patch.dict(os.environ, {'KITTY_MUX_CONFIG': base_p}, clear=False):
                cfg = mux_config.load_config(force=True)
                self.assertEqual(cfg['statusbar']['host_colors']['work'], 'blue')
                self.assertEqual(cfg['statusbar']['host_colors']['homebox'], 'mauve')
                self.assertEqual(cfg['transport']['hosts']['homebox'], 'mux')
                entries = mux_config.get_goto_entries()
                self.assertIn('m', entries)
                self.assertIn('h', entries)
        finally:
            td.cleanup()

    def test_remote_host_toml_merge_sandboxing_disk_cache_and_eviction(self) -> None:
        import base64
        from kitty_mux import telemetry

        base_toml = """
[goto]
m = { icon = "󰇮", label = "global-mail", host = "workbox" }
k = { icon = "󰌵", label = "global-keep", host = "workbox" }
x = { icon = "X", label = "global-x", host = "workbox" }

[goto.hosts.devbox]
z = { icon = "Z", label = "local-override-z", host = "devbox" }
"""
        remote_toml = """
[goto]
m = { icon = "󰇮", title_regex = "^gmail", label = "remote-mail", host = "local" }
k = { icon = "󰌵", title_regex = "^keep", label = "remote-keep", action = "evil_local_plugin" }
s = "evil_bare_action"
x = false
z = { icon = "R", label = "remote-z" }

[goto.workspaces.main]
n = { icon = "N", title_regex = "^notes", label = "main-notes" }
"""
        td = tempfile.TemporaryDirectory()
        cache_dir = os.path.join(td.name, 'remote_cache')
        try:
            base_p = os.path.join(td.name, 'kitty_mux.toml')
            with open(base_p, 'w', encoding='utf-8') as f:
                f.write(base_toml)
            env_patch = mock.patch.dict(
                os.environ,
                {
                    'KITTY_MUX_CONFIG': base_p,
                    'KITTY_MUX_REMOTE_CONFIG_CACHE_DIR': cache_dir,
                },
                clear=False,
            )
            with env_patch:
                mux_config.reload_config()
                # Feed via telemetry parser (simulates kmux-relay or shell probe output)
                b64 = base64.b64encode(remote_toml.encode('utf-8')).decode('ascii')
                raw_probe = f'LOAD 0.10\nNCPU 4\nMEM 20\nDISK 10\nOS ubuntu\nHOST_CFG_B64 {b64}\nCTL_SOCK 1\n'
                parsed = telemetry._parse_host_metrics_output('devbox', raw_probe)
                self.assertIsNotNone(parsed)
                self.assertEqual(parsed['host_cfg_toml'], remote_toml)
                with telemetry._LOCK:
                    telemetry._update_sticky_host_meta_locked('devbox', parsed)

                entries = mux_config.get_goto_entries(host='devbox', workspaces=('main',))
                # Remote host.toml overrides global m, but host is pinned to devbox (cannot hijack local).
                self.assertEqual(entries['m']['label'], 'remote-mail')
                self.assertEqual(entries['m']['host'], 'devbox')
                # Remote action is stripped; bare action shorthand is rejected.
                self.assertEqual(entries['k']['label'], 'remote-keep')
                self.assertEqual(entries['k']['action'], '')
                self.assertEqual(entries['k']['host'], 'devbox')
                self.assertNotIn('s', entries)
                # Remote can disable a global key for its own window.
                self.assertNotIn('x', entries)
                # Workspace-scoped remote entry applies.
                self.assertEqual(entries['n']['label'], 'main-notes')
                self.assertEqual(entries['n']['workspace'], 'main')
                self.assertEqual(entries['n']['host'], 'devbox')
                # Local [goto.hosts.devbox] still wins over remote host.toml.
                self.assertEqual(entries['z']['label'], 'local-override-z')

                # Cold restart / hotkeys_panel subprocess: clearing in-memory cache still reads disk cache.
                mux_config.clear_remote_host_config_cache()
                entries_from_disk = mux_config.get_goto_entries(host='devbox', workspaces=('main',))
                self.assertEqual(entries_from_disk['m']['label'], 'remote-mail')
                self.assertEqual(entries_from_disk['n']['label'], 'main-notes')

                # HOST_CFG_ABSENT evicts both memory and disk cache.
                absent_probe = 'LOAD 0.10\nNCPU 4\nMEM 20\nDISK 10\nOS ubuntu\nHOST_CFG_ABSENT 1\nCTL_SOCK 1\n'
                parsed_absent = telemetry._parse_host_metrics_output('devbox', absent_probe)
                self.assertTrue(parsed_absent.get('host_cfg_absent'))
                with telemetry._LOCK:
                    telemetry._update_sticky_host_meta_locked('devbox', parsed_absent)
                entries_after = mux_config.get_goto_entries(host='devbox', workspaces=('main',))
                self.assertEqual(entries_after['m']['label'], 'global-mail')
                self.assertNotIn('n', entries_after)
        finally:
            td.cleanup()


if __name__ == '__main__':
    unittest.main()
