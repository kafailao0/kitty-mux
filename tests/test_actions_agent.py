"""Unit tests for generic agent macros (actions_agent) and consolidated kitty-mux defaults."""

from __future__ import annotations

import os
import sys
import tempfile
import types
import unittest
from unittest import mock

_TESTS_DIR = os.path.dirname(os.path.realpath(__file__))
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)
import _bootstrap  # noqa: E402,F401

from kitty_mux import actions_agent
from kitty_mux import config as mux_config
from kitty_mux import hotkeys_panel

_REPO_ROOT = _bootstrap.REPO_DIR


class _FakeScreen:
    def __init__(self, lines: list[str], *, shape: int = 1, visible: bool = True) -> None:
        self._lines = list(lines)
        self.lines = len(lines)
        self.columns = max((len(line) for line in lines), default=0)
        self.cursor = types.SimpleNamespace(shape=shape)
        self.cursor_visible = visible

    def line(self, y: int) -> str:
        return self._lines[y]


class _FakeWindow:
    def __init__(self, wid: int, screen: _FakeScreen) -> None:
        self.id = wid
        self.screen = screen
        self.destroyed = False
        self.writes: list[str] = []

    def write_to_child(self, data: str) -> None:
        self.writes.append(data)


class TestActionsAgent(unittest.TestCase):
    def setUp(self) -> None:
        actions_agent._SLASH_INSERT_WATCHERS.clear()

    def test_extract_prompt_text_plain_and_placeholder(self) -> None:
        rule = '─' * 30
        self.assertEqual(actions_agent.extract_prompt_text([rule, '> hello world', rule]), 'hello world')
        self.assertEqual(actions_agent.extract_prompt_text([rule, '>', rule]), '')
        self.assertEqual(
            actions_agent.extract_prompt_text([rule, '> Ask anything (shift+tab to cycle)', rule]),
            '',
        )
        self.assertIsNone(actions_agent.extract_prompt_text(['no dividers here', '> nope']))

    def test_register_placeholder_patterns(self) -> None:
        rule = '─' * 20
        try:
            actions_agent.register_placeholder_patterns(prefixes=('Custom banner',))
            self.assertEqual(
                actions_agent.extract_prompt_text([rule, '> Custom banner text', rule]),
                '',
            )
        finally:
            actions_agent._EXTRA_PLACEHOLDER_PREFIXES.discard('Custom banner')

    def test_read_screen_panes_detects_sidebar(self) -> None:
        lines = [
            'Agent View     │ Chat header        ',
            'conv 1         │ ────────────────── ',
            'conv 2         │ > draft            ',
            'alt+l chat     │ ────────────────── ',
        ]
        win = _FakeWindow(1, _FakeScreen(lines, visible=False))
        left, chat, split_x = actions_agent.read_screen_panes(win)
        self.assertEqual(split_x, 15)
        self.assertTrue(actions_agent.is_sidebar_focused(win, left, split_x))
        self.assertEqual(actions_agent.extract_prompt_text(chat), 'draft')

    def test_run_agent_slash_preserves_draft_and_reenters_insert(self) -> None:
        rule = '─' * 24
        screen = _FakeScreen([rule, '> my draft', rule], shape=actions_agent.CURSOR_BEAM, visible=True)
        win = _FakeWindow(7, screen)
        boss = types.SimpleNamespace(window_id_map={7: win})

        callbacks: dict[int, object] = {}

        def fake_add(cb: object, interval: float, repeat: bool) -> int:
            callbacks[1] = cb
            return 1

        def fake_remove(tid: int) -> None:
            callbacks.pop(tid, None)

        with mock.patch.object(actions_agent, 'add_timer', side_effect=fake_add), \
                mock.patch.object(actions_agent, 'remove_timer', side_effect=fake_remove):
            actions_agent.run_agent_slash(boss, 7, '/new')
            self.assertEqual(win.writes, [f'{actions_agent._CSI_U_ESC}ggdGi/new'])

            # Phase 1 -> Phase 2: prompt echoes /new in Insert mode -> sends Enter
            screen._lines = [rule, '> /new', rule]
            tick = callbacks[1]
            assert callable(tick)
            tick(1)
            self.assertEqual(win.writes[-1], '\r')

            # Phase 2 -> Phase 3: empty prompt in Normal mode -> restores draft with pGA
            screen._lines = [rule, '>', rule]
            screen.cursor.shape = actions_agent.CURSOR_BLOCK
            tick(1)
            self.assertEqual(win.writes[-1], f'{actions_agent._CSI_U_ESC}pGA')

    def test_run_agent_slash_list_only_sends_n(self) -> None:
        lines = ['Agent View', 'conv 1', 'conv 2', 'alt+l split']
        win = _FakeWindow(3, _FakeScreen(lines, visible=False))
        boss = types.SimpleNamespace(window_id_map={3: win})
        with mock.patch.object(actions_agent, 'add_timer', return_value=None):
            actions_agent.run_agent_slash(boss, 3, '/new')
        self.assertEqual(win.writes, ['n'])

    def test_run_agent_prefix_switches_from_sidebar(self) -> None:
        lines = [
            'Agent View     │ Chat               ',
            'conv 1         │ ────────────────── ',
            'conv 2         │ > hello            ',
            'alt+l chat     │ ────────────────── ',
        ]
        win = _FakeWindow(9, _FakeScreen(lines, visible=False))
        boss = types.SimpleNamespace(window_id_map={9: win})
        actions_agent.run_agent_prefix(boss, 9, '/grill-me')
        esc = actions_agent._CSI_U_ESC
        self.assertEqual(win.writes, [f'\x1bl{esc}ggI/grill-me {esc}GA'])

    def test_reload_modules_and_defaults(self) -> None:
        with open(os.path.join(_REPO_ROOT, 'actions_admin.py'), encoding='utf-8') as f:
            self.assertIn("'kitty_mux.actions_agent'", f.read())
        self.assertEqual(set(actions_agent.HANDLERS), {'agent_slash', 'agent_prefix'})

        sb = mux_config.DEFAULT_CONFIG['statusbar']
        self.assertTrue(sb['use_osc_title'])
        self.assertTrue(any('Antigravity CLI' in p for p in sb['ignore_title_patterns']))

        res = mux_config.DEFAULT_CONFIG['resurrect']
        self.assertIn('agy', res['commands'])
        self.assertEqual(res['overrides'].get('agy'), 'agy -c')

    def test_default_conf_alert_and_agent_mode_extendable(self) -> None:
        mux_conf = os.path.join(_REPO_ROOT, 'kitty_mux.conf')
        with tempfile.TemporaryDirectory() as td:
            user_conf = os.path.join(td, 'kitty.conf')
            with open(user_conf, 'w', encoding='utf-8') as f:
                f.write(
                    f'include {mux_conf}\n'
                    'map --mode agent r kitten kitty_mux/kitten.py custom_restart\n'
                )
            with mock.patch.object(
                hotkeys_panel,
                '_load_effective_known_actions',
                return_value={
                    **hotkeys_panel.KNOWN_ACTIONS,
                    'kitten kitty_mux/kitten.py custom_restart': ('tools', 'Restart agent', 63),
                },
            ), mock.patch.object(hotkeys_panel, '_load_goto_table', return_value={}):
                parsed = hotkeys_panel.parse_kitty_hotkeys(user_conf)

            tools = dict((desc, keys) for keys, desc in parsed.get('tools', []))
            self.assertIn('D', tools['Jump to next alerted tab / agent'])
            self.assertNotIn('A', tools['Jump to next alerted tab / agent'])
            self.assertIn('D', tools['Toggle tab notify (regular/muted/always)'])
            self.assertNotIn('A', tools['Toggle tab notify (regular/muted/always)'])

            agent_descs = [desc for _, desc in parsed.get('mode:agent', [])]
            self.assertEqual(
                agent_descs,
                [
                    'Restart agent',
                    'Start /new agent conversation (keep draft)',
                    'Prepend /grill-me to agent prompt',
                ],
            )


if __name__ == '__main__':
    unittest.main()
