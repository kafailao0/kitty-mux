"""Unit tests for tabbed hotkeys cheatsheet, custom Kitty modes, Markdown parsing, caching, and auto-tab."""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import types
import unittest
from unittest import mock

_PKG_PARENT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
if _PKG_PARENT not in sys.path:
    sys.path.insert(0, _PKG_PARENT)

from kitty_mux import config as mux_config
from kitty_mux import hotkeys_panel
from kitty_mux import panel_proto
from kitty_mux import paths as mux_paths
from kitty_mux import tui_term

_ANSI_RE = re.compile(r'\x1b\[[0-9;?]*[A-Za-z]')


class _NoopRawTerminal:
    def __init__(self, *args: object, **kwargs: object) -> None:
        pass

    def __enter__(self) -> '_NoopRawTerminal':
        return self

    def __exit__(self, *args: object) -> None:
        pass


class TestHotkeysPanelExtensions(unittest.TestCase):
    def test_custom_keyboard_mode_gets_dedicated_section_and_overrides_trigger(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            conf_path = os.path.join(td, 'kitty.conf')
            with open(conf_path, 'w', encoding='utf-8') as f:
                f.write(
                    '\n'.join([
                        'map cmd+a kitten kitty_mux/kitten.py next_alert',
                        'map cmd+d kitten kitty_mux/kitten.py next_alert',
                        'map --new-mode custom_ops --on-action end --on-unknown end cmd+a',
                        'map --mode custom_ops esc pop_keyboard_mode',
                        'map --mode custom_ops r kitten kitty_mux/kitten.py my_restart',
                        'map --mode custom_ops shift+r kitten kitty_mux/kitten.py my_restart_all',
                        'map --mode custom_ops n combine : kitten kitty_mux/kitten.py my_new : pop_keyboard_mode',
                    ])
                )

            extra_descs = {
                'kitten kitty_mux/kitten.py my_restart': ('tools', 'Restart active session', 10),
                'kitten kitty_mux/kitten.py my_restart_all': ('tools', 'Restart all sessions', 11),
                'kitten kitty_mux/kitten.py my_new': ('tools', 'Start new task', 12),
            }
            with mock.patch.object(
                hotkeys_panel,
                '_load_effective_known_actions',
                return_value={**hotkeys_panel.KNOWN_ACTIONS, **extra_descs},
            ), mock.patch.object(hotkeys_panel, '_load_goto_table', return_value={}):
                parsed = hotkeys_panel.parse_kitty_hotkeys(conf_path)

            # Trigger chord cmd+a must no longer appear under next_alert in tools
            tools_entries = dict(parsed.get('tools', []))
            next_alert_chords = [k for k, v in parsed.get('tools', []) if 'alert' in v.lower()]
            self.assertEqual(len(next_alert_chords), 1)
            self.assertNotIn('A', next_alert_chords[0])
            self.assertIn('D', next_alert_chords[0])

            # Custom mode creates its own section with resolved descriptions (incl. combine unwrap)
            self.assertIn('mode:custom_ops', parsed)
            mode_descs = [desc for _, desc in parsed['mode:custom_ops']]
            self.assertEqual(mode_descs, ['Restart active session', 'Restart all sessions', 'Start new task'])
            tab = hotkeys_panel._kitty_data_to_tab(parsed, conf_path)
            sec_titles = [s.title for s in tab.sections]
            self.assertIn('Custom Ops', sec_titles)

    def test_toml_fallback_and_config_get_hotkeys_sources(self) -> None:
        toml_text = '''
[hotkeys]
[hotkeys.descriptions]

[[hotkeys.sources]]
path = "~/docs/cheatsheet.md"
exclude_sections = ["tmux"]
[hotkeys.sources.tab_aliases]
"Zsh / Shell" = "Zsh"
[hotkeys.sources.auto_tabs]
Neovim = "(?i)(?:^|[\\\\s/])n?vim(?:\\\\s|$)"
CLI = "(?i)\\\\bmycli\\\\b"
'''
        fallback_data = mux_config._parse_toml_fallback(toml_text)
        self.assertEqual(len(fallback_data['hotkeys']['sources']), 1)
        src = fallback_data['hotkeys']['sources'][0]
        self.assertEqual(src['path'], '~/docs/cheatsheet.md')
        self.assertEqual(src['exclude_sections'], ['tmux'])
        self.assertEqual(src['tab_aliases'], {'Zsh / Shell': 'Zsh'})
        self.assertIn('Neovim', src['auto_tabs'])

        with tempfile.TemporaryDirectory() as td:
            toml_path = os.path.join(td, 'kitty_mux.toml')
            with open(toml_path, 'w', encoding='utf-8') as f:
                f.write(toml_text)
            with mock.patch.dict(os.environ, {'KITTY_MUX_CONFIG': toml_path}):
                mux_config.reload_config()
                sources = mux_config.get_hotkeys_sources()
            self.assertEqual(len(sources), 1)
            self.assertEqual(sources[0]['path'], os.path.expanduser('~/docs/cheatsheet.md'))
            self.assertEqual(sources[0]['exclude_sections'], ['tmux'])
            self.assertEqual(sources[0]['tab_aliases'], {'Zsh / Shell': 'Zsh'})
            self.assertEqual(sources[0]['auto_tabs']['CLI'], r'(?i)\bmycli\b')

    def test_markdown_parsing_exclusions_aliases_and_offline_cache(self) -> None:
        sample_md = '''# Keybindings Cheatsheet

## Neovim

### Search & Navigation (`fzf`)

-   `Space f` (normal/visual): Live search across files
    with multi-line continuation text
-   `:Eh` / `:Ec`: Edit header (`.h`) / source (`.cc`)
-   `Space y` (normal/visual) / `:CopyPath`: Copy file path to clipboard

### Commands

-   `:BuildVeryLongTargetTestCommand`: Run target test for current file

--------------------------------------------------------------------------------

## tmux (Prefix: `C-b`)

### Panes

-   `Prefix h`: Split left

--------------------------------------------------------------------------------

## Zsh / Shell

### Fuzzy Finder

-   `C-r`: Fuzzy history search
-   `Alt + .` (`\\e.`): Insert last argument
'''
        with tempfile.TemporaryDirectory() as td:
            md_path = os.path.join(td, 'keymap.md')
            with open(md_path, 'w', encoding='utf-8') as f:
                f.write(sample_md)

            with mock.patch.dict(os.environ, {'KITTY_MUX_STATE_DIR': td}):
                text, cached = hotkeys_panel._read_markdown_with_cache(md_path)
                self.assertFalse(cached)
                self.assertIn('## Neovim', text)

                # Remove original file to verify offline cache fallback
                os.unlink(md_path)
                text2, cached2 = hotkeys_panel._read_markdown_with_cache(md_path)
                self.assertTrue(cached2)
                self.assertEqual(text2, sample_md)

        tabs = hotkeys_panel.parse_markdown_cheatsheet(
            sample_md,
            source_label='keymap.md',
            exclude_sections=['tmux'],
            tab_aliases={'Zsh / Shell': 'Zsh'},
            auto_tabs={'Neovim': r'(?i)(?:^|[\s/])n?vim(?:\s|$)'},
        )
        self.assertEqual([t.title for t in tabs], ['Neovim', 'Zsh'])
        nv = tabs[0]
        self.assertEqual(len(nv.sections), 2)
        self.assertEqual(nv.sections[0].title, 'Search & Navigation (fzf)')
        e0 = nv.sections[0].entries[0]
        self.assertEqual(e0.key, 'Space f')
        self.assertEqual(e0.context, '(normal/visual)')
        self.assertIn('multi-line continuation text', e0.desc)
        e1 = nv.sections[0].entries[1]
        self.assertEqual(e1.key, ':Eh / :Ec')
        e2 = nv.sections[0].entries[2]
        self.assertEqual(e2.key, 'Space y / :CopyPath')
        self.assertEqual(e2.context, '(normal/visual)')

        zsh = tabs[1]
        alt_dot = zsh.sections[0].entries[1]
        self.assertEqual(alt_dot.key, 'Alt + .')
        self.assertEqual(alt_dot.context, r'(\e.)')

    def test_cross_tab_search_prioritizes_active_tab_and_keeps_exact_borders(self) -> None:
        kitty_tab = hotkeys_panel.CheatsheetTab(
            tab_id='kitty',
            title='Kitty',
            raw_title='Kitty',
            source_label='kitty.conf',
            sections=[
                hotkeys_panel.HotkeySection(
                    cat_id='splits',
                    title='Splits & Panes',
                    accent_fg=hotkeys_panel.FG_BLUE,
                    accent_bg=hotkeys_panel.BG_BLUE,
                    entries=[hotkeys_panel.HotkeyEntry('⌘B h', 'Split pane left')],
                )
            ],
        )
        md_tabs = hotkeys_panel.parse_markdown_cheatsheet(
            '## Neovim\n\n### Splits\n\n- `:Vs`: Vertical split window\n\n## Shell\n\n### History\n\n- `C-r`: Reverse search\n',
            source_label='keymap.md',
            auto_tabs={'Neovim': r'(?i)\bnvim\b'},
        )
        all_tabs = [kitty_tab, *md_tabs]

        # When active tab is Neovim (idx 1), searching "split" puts Neovim before Kitty
        rows, hits = hotkeys_panel._build_tabs_body_rows(all_tabs, 1, 120, 'split')
        self.assertEqual(hits, 2)
        plain_joined = '\n'.join(_ANSI_RE.sub('', r) for r in rows)
        self.assertIn('Neovim · Splits', plain_joined)
        self.assertIn('Kitty · Splits & Panes', plain_joined)
        self.assertLess(plain_joined.index('Neovim · Splits'), plain_joined.index('Kitty · Splits & Panes'))

        # Verify border alignment across narrow and wide sizes
        for cols, lines in ((126, 44), (96, 34), (68, 26)):
            for active in range(len(all_tabs)):
                for q in ('', 'split', 'no_hit_here'):
                    frame, _ = hotkeys_panel._render_screen_tabs(all_tabs, active, cols, lines, 0, q, bool(q))
                    card_lines = [ln for ln in _ANSI_RE.sub('', frame).split('\n') if ln.strip()]
                    widths = {tui_term.display_width(ln.strip()) for ln in card_lines}
                    self.assertEqual(len(widths), 1, f'Mismatch at {cols}x{lines} tab={active} q={q!r}: {widths}')

    def test_select_initial_tab_and_adaptive_size(self) -> None:
        tabs = [
            hotkeys_panel.CheatsheetTab('kitty', 'Kitty', 'Kitty', 'kitty.conf', []),
            hotkeys_panel.CheatsheetTab(
                'md:neovim', 'Neovim', 'Neovim', 'keymap.md', [],
                auto_tab_patterns=[r'(?i)(?:^|[\s/])n?vim(?:\s|$)'],
            ),
            hotkeys_panel.CheatsheetTab(
                'md:cli', 'MyCLI', 'MyCLI', 'keymap.md', [],
                auto_tab_patterns=[r'(?i)\bmycli\b'],
            ),
        ]
        self.assertEqual(
            hotkeys_panel.select_initial_tab(tabs, {'commands': ['nvim', 'nvim foo.py'], 'shell_idle': False}),
            1,
        )
        self.assertEqual(
            hotkeys_panel.select_initial_tab(tabs, {'commands': [], 'app': 'mycli', 'shell_idle': False}),
            2,
        )
        # Shell idle overrides stale app/title
        self.assertEqual(
            hotkeys_panel.select_initial_tab(tabs, {'commands': [], 'app': 'mycli', 'title': 'nvim', 'shell_idle': True}),
            0,
        )

        # Adaptive panel sizing on macOS HiDPI and Linux
        fake_fdt = types.ModuleType('kitty.fast_data_types')
        fake_fdt.current_focused_os_window_id = lambda: 1
        fake_fdt.get_os_window_size = lambda _wid: {
            'width': 1000, 'height': 600, 'cell_width': 20, 'cell_height': 40, 'xscale': 2.0, 'yscale': 2.0
        }
        extra: dict[str, object] = {'kitty.fast_data_types': fake_fdt}
        if 'kitty' not in sys.modules:
            fk = types.ModuleType('kitty')
            fk.__path__ = []
            extra['kitty'] = fk
        with mock.patch.dict(sys.modules, extra):
            with mock.patch.object(panel_proto.sys, 'platform', 'darwin'):
                # 1000*2/20 = 100 cols -> 96; 600*2/40 = 30 rows -> min(26, round(30*0.86)=26) = 26
                self.assertEqual(panel_proto.compute_adaptive_hotkeys_size(object()), (96, 26))
            fake_fdt.get_os_window_size = lambda _wid: {
                'width': 2000, 'height': 1980, 'cell_width': 10, 'cell_height': 20, 'xscale': 1.0, 'yscale': 1.0
            }
            with mock.patch.object(panel_proto.sys, 'platform', 'linux'):
                # 200 cols -> capped at 136; 99 rows -> round(99*0.86)=85
                self.assertEqual(panel_proto.compute_adaptive_hotkeys_size(object()), (136, 85))
            fake_fdt.get_os_window_size = lambda _wid: {
                'width': 2000, 'height': 2400, 'cell_width': 10, 'cell_height': 20, 'xscale': 1.0, 'yscale': 1.0
            }
            with mock.patch.object(panel_proto.sys, 'platform', 'linux'):
                # Capped at max defaults (136, 86)
                self.assertEqual(panel_proto.compute_adaptive_hotkeys_size(object()), (136, 86))

    def test_run_panel_tab_switching_and_context_auto_tab(self) -> None:
        tabs = [
            hotkeys_panel.CheatsheetTab('kitty', 'Kitty', 'Kitty', 'kitty.conf', []),
            hotkeys_panel.CheatsheetTab(
                'md:neovim', 'Neovim', 'Neovim', 'keymap.md', [],
                auto_tab_patterns=[r'(?i)\bnvim\b'],
            ),
        ]
        rendered_tabs: list[int] = []

        def _fake_render(t_list: list[hotkeys_panel.CheatsheetTab], active: int, *args: object) -> tuple[str, int]:
            rendered_tabs.append(active)
            return ('', 0)

        with tempfile.TemporaryDirectory() as td:
            ctx_file = os.path.join(td, 'hotkeys-panel-ctx-1.json')
            with open(ctx_file, 'w', encoding='utf-8') as f:
                json.dump({'commands': ['nvim'], 'shell_idle': False}, f)

            event_seq = iter([
                (['CHAR:1'], False),
                (['TAB'], False),
                (['ESC'], False),
            ])
            with mock.patch.object(hotkeys_panel.tui_term, 'RawTerminal', _NoopRawTerminal), \
                 mock.patch.object(hotkeys_panel.tui_term, 'install_panel_signals', return_value={}), \
                 mock.patch.object(hotkeys_panel.tui_term, 'restore_panel_signals'), \
                 mock.patch.object(hotkeys_panel.tui_term, 'read_key_events', side_effect=lambda *a, **k: next(event_seq)), \
                 mock.patch.object(hotkeys_panel.sys.stdin, 'fileno', return_value=0), \
                 mock.patch.object(hotkeys_panel.os, 'write'), \
                 mock.patch.object(hotkeys_panel, 'load_all_tabs', return_value=tabs), \
                 mock.patch.object(hotkeys_panel, '_render_screen_tabs', side_effect=_fake_render):
                rc = hotkeys_panel.run_panel(context_file=ctx_file)
            self.assertEqual(rc, 0)
            # Starts on tab 1 (auto-selected Neovim), presses '1' -> tab 0, presses TAB -> tab 1
            self.assertEqual(rendered_tabs, [1, 0, 1])


if __name__ == '__main__':
    unittest.main()
