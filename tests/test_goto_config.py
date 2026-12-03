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
        mux_config._CACHE_PATH = ''

    def tearDown(self) -> None:
        registry.reset_for_tests()
        mux_config._CACHE = None
        mux_config._CACHE_MTIME = -1.0
        mux_config._CACHE_PATH = ''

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
m = { icon = "󰇮", title_regex = "^mail(-dash)?([·(].*)?$", label = "mail-dash" }
e = { icon = "", label = "eat-dash", action = "custom_eat" }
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
                self.assertEqual(entries['m']['title_regex'], '^mail(-dash)?([·(].*)?$')
                self.assertEqual(entries['m']['label'], 'mail-dash')
                self.assertEqual(entries['e']['action'], 'custom_eat')
                self.assertEqual(entries['s']['action'], 'pick')
                self.assertEqual(entries['n']['cmd'], 'nvim ~/notes.md')
                self.assertEqual(entries['n']['launch_type'], 'overlay')
                self.assertEqual(entries['n']['workspace'], 'main')

                # Uppercase fallback when 'M' is not separately defined
                self.assertIsNotNone(mux_config.get_goto_entry('M'))
                self.assertEqual(mux_config.get_goto_entry('M')['label'], 'mail-dash')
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
m = { icon = "󰇮", title_regex = "^mail", label = "mail-dash" }
c = { icon = "", title_regex = "^chat", label = "chat-dash" }
e = { icon = "", label = "eat-dash", action = "plugin_eat" }
"""
        td, _p, env_patch = self._with_toml(toml_src)
        try:
            with env_patch:
                mux_config.reload_config()
                t1 = _FakeTab(1, title='shell')
                t2 = _FakeTab(2, title='other')
                t3 = _FakeTab(3, title='chat-dash')
                w1 = t1.add_window(_FakeWindow(101))
                t2.add_window(_FakeWindow(102, user_vars={'pin_icon': '󰇮'}))
                t3.add_window(_FakeWindow(103, title='chat-dash'))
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
                    m_plug.assert_called_once_with('plugin_eat', ['kitten', 'plugin_eat'], 101, boss)

                    # 4. Unbound key is silent no-op (no notify, no activate)
                    m_act.reset_mock()
                    actions_nav.handle_goto_key(['kitten', 'goto_key', 'z'], 101, boss, w1, t1)
                    m_act.assert_not_called()
                    m_notif.assert_not_called()

                    # 5. Configured tab missing and no cmd -> notifies
                    t2.windows[0].user_vars.clear()
                    actions_nav.handle_goto_key(['kitten', 'goto_key', 'm'], 101, boss, w1, t1)
                    m_notif.assert_called_once()
                    self.assertIn('mail-dash', m_notif.call_args[0][3])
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
m = { icon = "󰇮", title_regex = "^mail", label = "mail-dash" }
e = { icon = "", label = "eat-dash", action = "custom_eat" }
"""
        td, _p, env_patch = self._with_toml(toml_src)
        try:
            kitty_conf = os.path.join(td.name, 'kitty.conf')
            mux_conf = os.path.join(os.path.dirname(_TESTS_DIR), 'kitty_mux.conf')
            with open(kitty_conf, 'w', encoding='utf-8') as f:
                f.write(f'include {mux_conf}\n')
                # Explicit override in kitty.conf should merge and win for 'x'
                f.write('map --mode goto x kitten kitty_mux/kitten.py goto_tab  ^exp exp-dash\n')

            with env_patch:
                mux_config.reload_config()
                parsed = hotkeys_panel.parse_kitty_hotkeys(kitty_conf)
                self.assertIn('goto', parsed)
                goto_items = parsed['goto']
                # Should contain m, e, and explicit override x — NOT the 62 generic goto_key a..z/0..9/A..Z bindings!
                self.assertEqual(len(goto_items), 3)
                joined = '\n'.join(f'{k}: {d}' for k, d in goto_items)
                self.assertIn('󰇮 mail-dash', joined)
                self.assertIn(' eat-dash', joined)
                self.assertIn(' exp-dash', joined)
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

    def test_kitty_mux_conf_binds_goto_key_dispatchers(self) -> None:
        conf_p = os.path.join(os.path.dirname(_TESTS_DIR), 'kitty_mux.conf')
        with open(conf_p, encoding='utf-8') as f:
            txt = f.read()
        for k in ('a', 'm', 'z', '0', '9'):
            self.assertIn(f'map --mode goto {k} kitten kitty_mux/kitten.py goto_key {k}', txt)
        self.assertIn('map --mode goto shift+m kitten kitty_mux/kitten.py goto_key M', txt)


if __name__ == '__main__':
    unittest.main()
