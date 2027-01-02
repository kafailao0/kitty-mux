#!/usr/bin/env python3
"""Catppuccin Mocha interactive hotkeys & cheatsheet floating panel.

Dynamically parses ~/.config/kitty/kitty.conf (including custom keyboard modes)
and optional external Markdown cheatsheets configured via ``[[hotkeys.sources]]``
in ``kitty_mux.toml``. Renders a responsive 1- or 2-column tabbed rounded-card
TUI with cross-tab ``/`` live filtering, wrapped descriptions, scrolling, and
Esc dismissal.
"""

from __future__ import annotations

from contextlib import suppress
import ctypes
from dataclasses import dataclass, field
import json
import os
import re
import shlex
import sys
import threading
from typing import Any

try:
    from . import panel_proto
    from . import paths as mux_paths
    from . import tui_term
except ImportError:
    _pkg_parent = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
    if _pkg_parent not in sys.path:
        sys.path.insert(0, _pkg_parent)
    from kitty_mux import panel_proto
    from kitty_mux import paths as mux_paths
    from kitty_mux import tui_term

# Truecolor Catppuccin Mocha palette (shared via tui_term)
RST = tui_term.RST
BOLD = tui_term.BOLD
NOBOLD = tui_term.NOBOLD
DIM = tui_term.DIM

FG_CRUST = tui_term.FG_CRUST
FG_SURFACE0 = tui_term.FG_SURFACE0
FG_SURFACE1 = tui_term.FG_SURFACE1
FG_OVERLAY0 = tui_term.FG_OVERLAY0
FG_SUBTEXT0 = tui_term.FG_SUBTEXT0
FG_TEXT = tui_term.FG_TEXT
FG_BLUE = tui_term.FG_BLUE
FG_LAVENDER = tui_term.FG_LAVENDER
FG_MAUVE = tui_term.FG_MAUVE
FG_GREEN = tui_term.FG_GREEN
FG_TEAL = tui_term.FG_TEAL
FG_PEACH = tui_term.FG_PEACH
FG_YELLOW = tui_term.FG_YELLOW
FG_SKY = tui_term.FG_SKY
FG_PINK = tui_term.FG_PINK

BG_NONE = tui_term.BG_NONE
BG_SURFACE0 = tui_term.BG_SURFACE0
BG_SURFACE1 = tui_term.BG_SURFACE1
BG_BLUE = tui_term.BG_BLUE
BG_MAUVE = tui_term.BG_MAUVE
BG_TEAL = tui_term.BG_TEAL
BG_PEACH = tui_term.BG_PEACH
BG_GREEN = tui_term.BG_GREEN
BG_LAVENDER = tui_term.BG_LAVENDER
BG_YELLOW = tui_term.BG_YELLOW
BG_SKY = tui_term.bg(0x89, 0xDC, 0xEB)
BG_PINK = tui_term.bg(0xF5, 0xC2, 0xE7)

CAP_L = '\ue0b6'           # 
CAP_R = '\ue0b4'           # 
ICON_KEYS = '\U000f030c'   # 󰌌 (nf-md-keyboard)
ICON_SEARCH = '\uf002'     # 

KITTY_CONF = os.path.expanduser('~/.config/kitty/kitty.conf')

# Action -> (category_id, human_description, sort_order)
KNOWN_ACTIONS: dict[str, tuple[str, str, int]] = {
    # Splits & Panes
    'kitten kitty_mux/kitten.py vsplit': ('splits', 'Split pane right (same host/cwd)', 10),
    'kitten kitty_mux/kitten.py hsplit': ('splits', 'Split pane down (same host/cwd)', 11),
    'kitten kitty_mux/kitten.py split left': ('splits', 'Split pane (same host/cwd)', 12),
    'kitten kitty_mux/kitten.py split down': ('splits', 'Split pane (same host/cwd)', 12),
    'kitten kitty_mux/kitten.py split up': ('splits', 'Split pane (same host/cwd)', 12),
    'kitten kitty_mux/kitten.py split right': ('splits', 'Split pane (same host/cwd)', 12),
    'kitten kitty_mux/kitten.py split_full left': ('splits', 'Full-edge split (same host/cwd)', 14),
    'kitten kitty_mux/kitten.py split_full down': ('splits', 'Full-edge split (same host/cwd)', 14),
    'kitten kitty_mux/kitten.py split_full up': ('splits', 'Full-edge split (same host/cwd)', 14),
    'kitten kitty_mux/kitten.py split_full right': ('splits', 'Full-edge split (same host/cwd)', 14),
    'kitten kitty_mux/kitten.py nav left': ('splits', 'Focus pane (auto-unzooms)', 20),
    'kitten kitty_mux/kitten.py nav down': ('splits', 'Focus pane (auto-unzooms)', 20),
    'kitten kitty_mux/kitten.py nav up': ('splits', 'Focus pane (auto-unzooms)', 20),
    'kitten kitty_mux/kitten.py nav right': ('splits', 'Focus pane (auto-unzooms)', 20),
    'previous_window': ('splits', 'Focus previous / next pane', 25),
    'next_window': ('splits', 'Focus previous / next pane', 25),
    'kitten kitty_mux/kitten.py swap_pane left': ('splits', 'Move / swap split pane', 30),
    'kitten kitty_mux/kitten.py swap_pane down': ('splits', 'Move / swap split pane', 30),
    'kitten kitty_mux/kitten.py swap_pane up': ('splits', 'Move / swap split pane', 30),
    'kitten kitty_mux/kitten.py swap_pane right': ('splits', 'Move / swap split pane', 30),
    'move_window left': ('splits', 'Move / swap split pane', 30),
    'move_window down': ('splits', 'Move / swap split pane', 30),
    'move_window up': ('splits', 'Move / swap split pane', 30),
    'move_window right': ('splits', 'Move / swap split pane', 30),
    'toggle_layout stack': ('splits', 'Toggle pane zoom (stack)', 40),
    'start_resizing_window': ('splits', 'Interactive pane resize mode', 50),
    'resize_window narrower 3': ('splits', 'Nudge pane size (←/→/↑/↓)', 55),
    'resize_window wider 3': ('splits', 'Nudge pane size (←/→/↑/↓)', 55),
    'resize_window taller 3': ('splits', 'Nudge pane size (←/→/↑/↓)', 55),
    'resize_window shorter 3': ('splits', 'Nudge pane size (←/→/↑/↓)', 55),
    'close_window_with_confirmation': ('splits', 'Close pane (with confirm)', 60),
    'kitten kitty_mux/kitten.py close_pane': ('splits', 'Close pane (kills remote PTY in ws)', 60),
    'kitten kitty_mux/kitten.py close_tab': ('tabs', 'Close tab (kills remote PTYs in ws)', 32),
    'kitten kitty_mux/kitten.py goto_last_tab': ('tabs', 'Jump to last tab in session', 24),
    'kitten kitty_mux/kitten.py detach_workspace': ('tools', 'Detach active workspace session', 15),
    'kitten kitty_mux/kitten.py cycle_workspace': ('tools', 'Cycle workspace sessions in window', 16),
    'kitten kitty_mux/kitten.py move_tab_to_session next': ('tabs', 'Move active tab to next same-host session', 32),
    'kitten kitty_mux/kitten.py prev_workspace': ('tools', 'Switch to previous workspace session', 17),
    'kitten kitty_mux/kitten.py copy_mode': ('tools', 'Vi scrollback & copy mode', 18),
    'kitten kitty_mux/kitten.py copy_mode_search': ('tools', 'Vi copy mode (direct / search)', 19),
    'kitten kitty_mux/kitten.py join_pane prev': ('splits', 'Join pane into previous tab', 60),
    'kitten kitty_mux/kitten.py join_pane next': ('splits', 'Join pane into next tab', 61),
    'kitten kitty_mux/kitten.py join_pane_pick': ('splits', 'Join pane into any target tab (picker)', 62),
    'kitten kitty_mux/kitten.py break_pane': ('splits', 'Break pane / pop overlay into new tab', 63),
    # Tabs
    'kitten kitty_mux/kitten.py new_tab': ('tabs', 'New tab (same workspace / cwd)', 10),
    'kitten kitty_mux/kitten.py new_local_tab': ('tabs', 'New local tab (~)', 12),
    'previous_tab': ('tabs', 'Previous / next tab', 20),
    'next_tab': ('tabs', 'Previous / next tab', 20),
    'goto_tab -1': ('tabs', 'Jump to last active tab', 25),
    'move_tab_backward': ('tabs', 'Move tab left / right', 30),
    'move_tab_forward': ('tabs', 'Move tab left / right', 30),
    'set_tab_title': ('tabs', 'Rename current tab', 40),
    'kitten kitty_mux/kitten.py rename_tab': ('tabs', 'Rename current tab', 40),
    'kitten kitty_mux/kitten.py find_tab': ('tabs', 'Quick goto tab prompt (all sessions)', 42),
    'select_tab': ('tabs', 'Visual tab switcher modal', 45),
    'toggle_fullscreen': ('ui', 'Toggle fullscreen', 25),
    # Scroll, View & Config
    'combine : scroll_line_up : scroll_line_up : scroll_line_up : scroll_line_up : scroll_line_up': (
        'ui', 'Scroll up / down 5 lines', 5
    ),
    'combine : scroll_line_down : scroll_line_down : scroll_line_down : scroll_line_down : scroll_line_down': (
        'ui', 'Scroll up / down 5 lines', 5
    ),
    'scroll_line_up smooth': ('ui', 'Smooth scroll up / down 1 line', 6),
    'scroll_line_down smooth': ('ui', 'Smooth scroll up / down 1 line', 6),
    'scroll_page_up': ('ui', 'Scroll page up / down', 7),
    'scroll_page_down': ('ui', 'Scroll page up / down', 7),
    'scroll_home': ('ui', 'Jump to top / bottom of scrollback', 8),
    'scroll_end': ('ui', 'Jump to top / bottom of scrollback', 8),
    'show_scrollback': ('ui', 'Open full scrollback in pager', 9),
    # Workspaces & Remote
    'kitten kitty_mux/kitten.py pick': ('tools', 'Workspace manager (kmux)', 10),
    'kitten kitty_mux/kitten.py popup_shell': ('tools', 'Overlay shell (same host/cwd)', 28),
    'kitten kitty_mux/kitten.py next_alert': ('tools', 'Jump to next alerted tab / agent', 30),
    'kitten kitty_mux/kitten.py toggle_notify_mode': ('tools', 'Toggle tab notify (regular/muted/always)', 31),
    'kitten kitty_mux/kitten.py agent_slash /new': ('tools', 'Start /new agent conversation (keep draft)', 65),
    'kitten kitty_mux/kitten.py agent_prefix /grill-me': ('tools', 'Prepend /grill-me to agent prompt', 66),
    'kitten broadcast --match-tab state:focused': ('splits', 'Broadcast input to panes in tab', 64),
    'kitten kitty_mux/kitten.py reset_ssh': ('tools', 'Reset SSH ControlMaster (active host; all on local)', 40),
    'kitten kitty_mux/kitten.py reset_ssh all': ('tools', 'Reset all SSH ControlMaster sockets', 41),
    'kitten kitty_mux/kitten.py save_session': ('tools', 'Save local tabs & open workspaces', 50),
    # Links, Bar & Config
    'kitten kitty_mux/kitten.py link_picker': ('ui', 'Vimium link picker (per-host or built-in)', 15),
    'kitten hints --type hyperlink': ('ui', 'Open OSC 8 hyperlink hints', 16),
    'open_url_with_hints': ('ui', 'Open plain-text URL hints', 18),
    'kitten kitty_mux/kitten.py toggle_bar': ('ui', 'Toggle bottom status/tab bar', 30),
    'kitten kitty_mux/kitten.py cycle_theme': ('ui', 'Cycle theme (Auto / Light / Dark)', 32),
    'kitten kitty_mux/kitten.py font_size +2.0': ('ui', 'Increase font size', 33),
    'kitten kitty_mux/kitten.py font_size -2.0': ('ui', 'Decrease font size', 33),
    'kitten kitty_mux/kitten.py font_size 0': ('ui', 'Reset font size to default', 34),
    'kitten kitty_mux/kitten.py reload_config': ('ui', 'Reload kitty.conf, tab_bar & plugins', 35),
    'load_config_file': ('ui', 'Reload kitty.conf', 35),
    'kitten unicode_input': ('ui', 'Unicode / Nerd Font character picker', 40),
    'kitten kitty_mux/kitten.py hotkeys': ('ui', 'Show this Kitty hotkeys popup', 50),
}

CATEGORIES: list[tuple[str, str, str, str]] = [
    ('tools', 'Workspaces & Remote', FG_PEACH, BG_PEACH),
    ('splits', 'Splits & Panes', FG_BLUE, BG_BLUE),
    ('tabs', 'Tabs', FG_MAUVE, BG_MAUVE),
    ('goto', 'Goto Shortcuts', FG_TEAL, BG_TEAL),
    ('ui', 'Scroll, View & Config', FG_GREEN, BG_GREEN),
    ('other', 'Other Configured Maps', FG_YELLOW, BG_YELLOW),
]

_SECTION_ACCENTS: tuple[tuple[str, str], ...] = (
    (FG_BLUE, BG_BLUE),
    (FG_MAUVE, BG_MAUVE),
    (FG_TEAL, BG_TEAL),
    (FG_PEACH, BG_PEACH),
    (FG_GREEN, BG_GREEN),
    (FG_LAVENDER, BG_LAVENDER),
    (FG_YELLOW, BG_YELLOW),
    (FG_SKY, BG_SKY),
    (FG_PINK, BG_PINK),
)

_CUSTOM_MODE_ACCENTS: tuple[tuple[str, str], ...] = (
    (FG_LAVENDER, BG_LAVENDER),
    (FG_SKY, BG_SKY),
    (FG_PINK, BG_PINK),
    (FG_PEACH, BG_PEACH),
    (FG_TEAL, BG_TEAL),
)
_THEME_CACHE: list[Any] = []


def sync_theme(mode: str | None = None, *, force: bool = False) -> bool:
    """Refresh ANSI palette globals and category/section accent tables."""
    global _SECTION_ACCENTS, _CUSTOM_MODE_ACCENTS
    try:
        from . import theme as mux_theme
    except ImportError:
        from kitty_mux import theme as mux_theme
    if mode is not None:
        target = mux_theme.normalize_mode(mode)
        prev = str(_THEME_CACHE[3]) if len(_THEME_CACHE) == 4 else ''
        if not force and target == prev:
            return False
        _THEME_CACHE[:] = ['', -1, -1, target]
    else:
        target, changed = mux_theme.read_theme_mode_cached(_THEME_CACHE)
        if not changed and not force:
            return False
    tui_term.sync_theme(target)
    mux_theme.sync_ansi_globals(globals(), target)
    CATEGORIES[:] = [
        ('tools', 'Workspaces & Remote', FG_PEACH, BG_PEACH),
        ('splits', 'Splits & Panes', FG_BLUE, BG_BLUE),
        ('tabs', 'Tabs', FG_MAUVE, BG_MAUVE),
        ('goto', 'Goto Shortcuts', FG_TEAL, BG_TEAL),
        ('ui', 'Scroll, View & Config', FG_GREEN, BG_GREEN),
        ('other', 'Other Configured Maps', FG_YELLOW, BG_YELLOW),
    ]
    _SECTION_ACCENTS = (
        (FG_BLUE, BG_BLUE),
        (FG_MAUVE, BG_MAUVE),
        (FG_TEAL, BG_TEAL),
        (FG_PEACH, BG_PEACH),
        (FG_GREEN, BG_GREEN),
        (FG_LAVENDER, BG_LAVENDER),
        (FG_YELLOW, BG_YELLOW),
        (FG_SKY, BG_SKY),
        (FG_PINK, BG_PINK),
    )
    _CUSTOM_MODE_ACCENTS = (
        (FG_LAVENDER, BG_LAVENDER),
        (FG_SKY, BG_SKY),
        (FG_PINK, BG_PINK),
        (FG_PEACH, BG_PEACH),
        (FG_TEAL, BG_TEAL),
    )
    return True

IS_MACOS = sys.platform == 'darwin'

_KEY_PRETTY = {
    'cmd': '⌘' if IS_MACOS else 'Super',
    'super': '⌘' if IS_MACOS else 'Super',
    'alt': '⌥' if IS_MACOS else 'Alt',
    'opt': '⌥' if IS_MACOS else 'Alt',
    'option': '⌥' if IS_MACOS else 'Alt',
    'shift': '⇧',
    'ctrl': '⌃' if IS_MACOS else 'Ctrl',
    'control': '⌃' if IS_MACOS else 'Ctrl',
    'left': '←',
    'right': '→',
    'up': '↑',
    'down': '↓',
    'enter': '⏎',
    'return': '⏎',
    'space': 'Space',
    'tab': 'Tab',
    'home': 'Home',
    'end': 'End',
    'escape': 'Esc',
    'esc': 'Esc',
    'backspace': '⌫',
    'delete': '⌦',
    'equal': '=',
    'plus': '+',
    'minus': '-',
}

_MOD_NAMES = frozenset(('ctrl', 'control', 'alt', 'opt', 'option', 'shift', 'cmd', 'super'))
_SPECIAL_MODES = frozenset(('prefix', 'goto', 'resize', 'move_pane'))


@dataclass
class HotkeyEntry:
    key: str
    desc: str
    context: str = ''


@dataclass
class HotkeySection:
    cat_id: str
    title: str
    accent_fg: str
    accent_bg: str
    entries: list[HotkeyEntry]


@dataclass
class CheatsheetTab:
    tab_id: str
    title: str
    raw_title: str
    source_label: str
    sections: list[HotkeySection]
    auto_tab_patterns: list[str] = field(default_factory=list)
    cached: bool = False
    wrap_desc: bool = True


def _load_effective_known_actions() -> dict[str, tuple[str, str, int]]:
    actions = dict(KNOWN_ACTIONS)
    with suppress(Exception):
        pkg_parent = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
        if pkg_parent not in sys.path:
            sys.path.insert(0, pkg_parent)
        from kitty_mux import plugins as mux_plugins
        actions.update(mux_plugins.collect_hotkey_descriptions())
    return actions


def _load_goto_table(context: dict[str, Any] | None = None) -> dict[str, dict[str, Any]]:
    with suppress(Exception):
        pkg_parent = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
        if pkg_parent not in sys.path:
            sys.path.insert(0, pkg_parent)
        from kitty_mux import config as mux_config
        if isinstance(context, dict):
            ow_ctxs = context.get('os_window_contexts')
            if ow_ctxs:
                return mux_config.get_goto_entries(os_window_contexts=ow_ctxs)
            ctx_host = str(context.get('host') or '').strip()
            ctx_ws = context.get('workspaces') or ()
            if ctx_host or ctx_ws:
                return mux_config.get_goto_entries(host=ctx_host, workspaces=ctx_ws)
        return mux_config.get_goto_entries()
    return {}


def _load_hotkeys_sources() -> list[dict[str, Any]]:
    with suppress(Exception):
        pkg_parent = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
        if pkg_parent not in sys.path:
            sys.path.insert(0, pkg_parent)
        from kitty_mux import config as mux_config
        return mux_config.get_hotkeys_sources()
    return []


def _expand_kitty_mod(raw: str, kitty_mod: str) -> str:
    if 'kitty_mod' not in raw.lower():
        return raw
    return re.sub(r'\bkitty_mod\b', kitty_mod, raw, flags=re.IGNORECASE)


def _format_single_chord(raw: str, is_prefix_suffix: bool = False) -> str:
    parts = [p for p in raw.strip().split('+') if p]
    if is_prefix_suffix:
        # Format tmux-style suffix keys cleanly: `r` -> `r`, `shift+r` -> `R`, `enter` -> `⏎`
        if len(parts) == 1:
            low = parts[0].lower()
            return _KEY_PRETTY.get(low, low if len(low) == 1 else parts[0])
        if len(parts) == 2 and parts[0].lower() == 'shift' and len(parts[1]) == 1:
            return parts[1].upper()
    mods: list[str] = []
    key = ''
    for idx, p in enumerate(parts):
        low = p.lower()
        if idx < len(parts) - 1 and low in _MOD_NAMES:
            sym = _KEY_PRETTY[low]
            if sym not in mods:
                mods.append(sym)
        else:
            key = _KEY_PRETTY.get(low, p.upper() if len(p) == 1 else p)
    if IS_MACOS:
        # Canonical macOS modifier order: ⌃ ⌥ ⇧ ⌘
        order = {'⌃': 0, '⌥': 1, '⇧': 2, '⌘': 3}
        mods.sort(key=lambda m: order.get(m, 9))
        return ''.join(mods) + key
    # Clean Linux modifier order: Super+Ctrl+Alt+⇧+<Key>
    order = {'Super': 0, 'Ctrl': 1, 'Alt': 2, '⇧': 3}
    mods.sort(key=lambda m: order.get(m, 9))
    return '+'.join([*mods, key]) if mods else key


def _format_chord(raw: str, kitty_mod: str = 'cmd+alt') -> str:
    expanded = _expand_kitty_mod(raw, kitty_mod)
    if '>' in expanded:
        steps = [s for s in expanded.split('>') if s.strip()]
        out = [_format_single_chord(steps[0], is_prefix_suffix=False)]
        for s in steps[1:]:
            out.append(_format_single_chord(s, is_prefix_suffix=True))
        return ' '.join(out)
    return _format_single_chord(expanded)


def _split_chord_prefix_key(chord: str) -> tuple[str, str]:
    """Split a formatted chord into (prefix, tail_key) for generic grouping."""
    if ' ' in chord:
        head, tail = chord.rsplit(' ', 1)
        return (head + ' ', tail)
    if '+' in chord:
        head, tail = chord.rsplit('+', 1)
        return (head + '+', tail)
    # macOS compact glyphs: e.g. '⌥⌘H' -> ('⌥⌘', 'H'), '⌘Home' -> ('⌘', 'Home')
    idx = 0
    while idx < len(chord) and chord[idx] in ('⌃', '⌥', '⇧', '⌘'):
        idx += 1
    if 0 < idx < len(chord):
        return (chord[:idx], chord[idx:])
    return ('', chord)


def _merge_chords(chords: list[str]) -> str:
    """Compact related key sets cleanly on both macOS (⌘/⌥) and Linux (Super/Alt/Ctrl)."""
    if not chords:
        return ''
    if len(chords) == 1:
        return chords[0]

    # Group chords sharing an identical modifier/prefix (e.g. Super+Alt+H/J/K/L, ⌘B h/j/k/l)
    by_prefix: dict[str, list[str]] = {}
    for ch in chords:
        pref, tail = _split_chord_prefix_key(ch)
        by_prefix.setdefault(pref, []).append(tail)

    merged_groups: list[str] = []
    for pref, tails in by_prefix.items():
        tset = set(tails)
        if tset == {'h', 'j', 'k', 'l'}:
            merged_groups.append(f'{pref}h/j/k/l')
        elif tset == {'H', 'J', 'K', 'L'}:
            merged_groups.append(f'{pref}H/J/K/L')
        elif tset == {'←', '→', '↑', '↓'}:
            merged_groups.append(f'{pref}←/→/↑/↓')
        elif tset == {'?', '/'}:
            merged_groups.append(f'{pref}?')
        elif len(tails) == 2 and tset in ({'K', 'J'}, {',', '.'}, {'[', ']'}, {'↑', '↓'}, {'C', 'V'}, {'Home', 'End'}):
            ordered = [t for t in ('K', 'J', ',', '.', '[', ']', '↑', '↓', 'C', 'V', 'Home', 'End') if t in tset]
            merged_groups.append(f'{pref}{ordered[0]} / {ordered[1]}')
        elif len(tails) == 1:
            merged_groups.append(f'{pref}{tails[0]}')
        else:
            merged_groups.append(' · '.join(f'{pref}{t}' for t in tails[:2]))

    # Keep duplicate direct+kitty_mod pairs concise (e.g. Super+Alt+, · Super+,)
    return ' · '.join(merged_groups[:2]) if len(merged_groups) <= 2 else ' / '.join(merged_groups[:4])


def _strip_map_options(rest: str) -> tuple[str, str]:
    """Parse `map [--opt ...] <chord> [<action>]`, returning (chord_raw, action) or ('', '')."""
    try:
        toks = shlex.split(rest)
    except ValueError:
        toks = rest.split()
    i = 0
    val_opts = {'--mode', '--new-mode', '--on-unknown', '--on-action', '--when-focus-on', '--allow-fallback'}
    while i < len(toks) and toks[i].startswith('--'):
        opt = toks[i]
        if '=' in opt:
            i += 1
        elif opt in val_opts:
            i += 2
        else:
            i += 1
    if i >= len(toks):
        return ('', '')
    return (toks[i], ' '.join(toks[i + 1 :]))


def _unwrap_combine_action(action: str) -> str:
    """Extract primary action from ``combine : <act> : pop_keyboard_mode`` for description lookup."""
    s = action.strip()
    if not s.startswith('combine '):
        return s
    parts = [p.strip() for p in re.split(r'\s+:\s+', s[len('combine ') :].lstrip(': ')) if p.strip()]
    non_pop = [p for p in parts if p != 'pop_keyboard_mode']
    return non_pop[0] if len(non_pop) == 1 else s


def _format_mode_title(mode_name: str) -> str:
    cleaned = re.sub(r'[_-]+', ' ', mode_name.strip())
    return ' '.join(w.capitalize() for w in cleaned.split()) or 'Mode'


def parse_kitty_hotkeys(
    conf_path: str = KITTY_CONF,
    *,
    context: dict[str, Any] | None = None,
) -> dict[str, list[tuple[str, str]]]:
    """Parse ~/.config/kitty/kitty.conf (following `include` directives) into categorized bindings."""
    raw_maps: list[tuple[str, str]] = []
    prefix_mode_raw = ''
    goto_mode_raw = ''
    explicit_goto_maps: list[tuple[str, str]] = []
    resize_mode_chord = ''
    move_pane_mode_chord = ''
    custom_modes: dict[str, str] = {}
    custom_mode_maps: dict[str, list[tuple[str, str]]] = {}
    kitty_mod = 'cmd+alt' if IS_MACOS else 'super+alt'
    visited: set[str] = set()

    def _parse_file(path: str) -> None:
        nonlocal prefix_mode_raw, goto_mode_raw, resize_mode_chord, move_pane_mode_chord, kitty_mod
        real = os.path.realpath(path)
        if real in visited or not os.path.isfile(real):
            return
        visited.add(real)
        base_dir = os.path.dirname(path)
        try:
            with open(path, encoding='utf-8') as f:
                for line in f:
                    s = line.strip()
                    if not s or s.startswith('#'):
                        continue
                    if s.startswith('include '):
                        inc = os.path.expanduser(s[8:].strip())
                        if not os.path.isabs(inc):
                            inc = os.path.join(base_dir, inc)
                        _parse_file(inc)
                        continue
                    if s.startswith('kitty_mod '):
                        km = s[10:].strip()
                        if km:
                            kitty_mod = km
                        continue
                    if s.startswith('map '):
                        rest = s[4:].strip()
                        toks = rest.split()
                        if '--new-mode' in toks:
                            nm_idx = toks.index('--new-mode')
                            mname = toks[nm_idx + 1] if nm_idx + 1 < len(toks) else ''
                            key_raw = toks[-1] if toks else ''
                            if key_raw:
                                full_trigger = (
                                    f'{prefix_mode_raw}>{key_raw}'
                                    if ('--mode' in toks and 'prefix' in toks and prefix_mode_raw)
                                    else key_raw
                                )
                                norm_trig = _format_chord(full_trigger, kitty_mod)
                                raw_maps[:] = [(c, a) for (c, a) in raw_maps if _format_chord(c, kitty_mod) != norm_trig]
                                if mname == 'prefix':
                                    prefix_mode_raw = key_raw
                                elif mname == 'goto':
                                    goto_mode_raw = key_raw
                                elif mname == 'resize':
                                    resize_mode_chord = norm_trig
                                elif mname == 'move_pane':
                                    move_pane_mode_chord = norm_trig
                                elif mname:
                                    custom_modes[mname] = full_trigger
                                    custom_mode_maps.setdefault(mname, [])
                            continue
                        if rest.startswith('--mode '):
                            mname = toks[1] if len(toks) >= 2 else ''
                            if mname == 'prefix' and len(toks) >= 3 and prefix_mode_raw:
                                chord_raw, action = _strip_map_options(rest)
                                if chord_raw:
                                    full_raw = f'{prefix_mode_raw}>{chord_raw}'
                                    norm_c = _format_chord(full_raw, kitty_mod)
                                    raw_maps[:] = [(c, a) for (c, a) in raw_maps if _format_chord(c, kitty_mod) != norm_c]
                                    if action and action not in ('no_op', 'pop_keyboard_mode'):
                                        raw_maps.append((full_raw, action))
                            elif mname == 'goto' and len(toks) >= 4 and goto_mode_raw:
                                chord_raw, action = _strip_map_options(rest)
                                if (
                                    chord_raw
                                    and action
                                    and action not in ('no_op', 'pop_keyboard_mode')
                                    and not action.startswith('kitten kitty_mux/kitten.py goto_key ')
                                ):
                                    key_disp = _format_single_chord(chord_raw, is_prefix_suffix=True)
                                    if key_disp:
                                        explicit_goto_maps.append((key_disp, action))
                            elif mname and mname not in _SPECIAL_MODES and mname in custom_modes:
                                chord_raw, action = _strip_map_options(rest)
                                if chord_raw:
                                    full_raw = f'{custom_modes[mname]}>{chord_raw}'
                                    norm_c = _format_chord(full_raw, kitty_mod)
                                    mlist = custom_mode_maps.setdefault(mname, [])
                                    mlist[:] = [(c, a) for (c, a) in mlist if _format_chord(c, kitty_mod) != norm_c]
                                    if action and action not in ('no_op', 'pop_keyboard_mode'):
                                        mlist.append((full_raw, action))
                            continue
                        if '--when-focus-on' in toks or any(t.startswith('--when-focus-on=') for t in toks):
                            continue
                        chord_raw, action = _strip_map_options(rest)
                        if chord_raw:
                            norm_c = _format_chord(chord_raw, kitty_mod)
                            raw_maps[:] = [(c, a) for (c, a) in raw_maps if _format_chord(c, kitty_mod) != norm_c]
                            if action and action != 'no_op':
                                raw_maps.append((chord_raw, action))
        except OSError:
            pass

    _parse_file(conf_path)

    # Group known actions by (category, sort_order, description)
    known_actions = _load_effective_known_actions()
    grouped: dict[tuple[str, int, str], list[str]] = {}
    goto_tabs: list[tuple[str, int]] = []
    extra_other: list[tuple[str, str]] = []

    for chord_raw, action in raw_maps:
        # Canonicalize chord display
        chord = _format_chord(chord_raw, kitty_mod)

        # Compact goto_tab 1..9
        m_gt = re.fullmatch(r'goto_tab (\d+)', action)
        if m_gt:
            pref, _ = _split_chord_prefix_key(chord)
            goto_tabs.append((pref, int(m_gt.group(1))))
            continue

        # Skip universal OS clipboard shortcuts and transparent send_text passthroughs
        if action in ('copy_to_clipboard', 'paste_from_clipboard'):
            continue
        if action.startswith('send_text '):
            if re.fullmatch(r'ctrl\+alt\+\d', chord_raw.lower()):
                continue
            if chord_raw.lower() in ('shift+enter', 'ctrl+enter', 'alt+left', 'alt+right'):
                continue
            extra_other.append((chord, action))
            continue

        meta = known_actions.get(action)
        if meta is None and (action == 'kitten resize_window' or action.startswith('kitten resize_window ')):
            if '--strategy=edge' in action or '--strategy edge' in action:
                meta = ('splits', 'Resize pane border (h/j/k/l pick & move, e/= equalize, r restore, Esc)', 50)
            else:
                meta = ('splits', 'Interactive pane resize mode', 50)
        if meta is not None:
            cat, desc, order = meta
            key = (cat, order, desc)
            lst = grouped.setdefault(key, [])
            if chord not in lst:
                lst.append(chord)
        else:
            extra_other.append((chord, action))

    # Build ordered category lists
    by_cat: dict[str, list[tuple[int, str, str]]] = {c[0]: [] for c in CATEGORIES}
    if resize_mode_chord:
        by_cat['splits'].append((50, resize_mode_chord, 'Resize mode (h/j/k/l, =, Esc)'))
    if move_pane_mode_chord:
        by_cat['splits'].append((64, move_pane_mode_chord, 'Move pane / pop overlay (h/j/k/l split, H/J/K/L edge, ,/., 1-9, t, n new tab, f float/dock)'))
    for (cat, order, desc), chords in grouped.items():
        by_cat.setdefault(cat, []).append((order, _merge_chords(chords), desc))

    if goto_tabs:
        pref = goto_tabs[0][0]
        nums = [n for _, n in goto_tabs]
        lo, hi = min(nums), max(nums)
        by_cat['tabs'].append((15, f'{pref}{lo}…{hi}', f'Jump directly to tab {lo}–{hi}'))

    if goto_mode_raw or explicit_goto_maps:
        goto_chord = _format_chord(goto_mode_raw, kitty_mod) if goto_mode_raw else ('⌘G' if IS_MACOS else 'Super+G')
        goto_rows: dict[str, tuple[int, str]] = {}
        seq_g = 0

        goto_table = _load_goto_table(context) if context else _load_goto_table()
        for gkey, gent in goto_table.items():
            g_icon = (gent.get('icon') or '').strip()
            g_label = (gent.get('label') or '').strip()
            g_act = (gent.get('action') or '').strip()
            if g_icon and g_label and g_label != g_icon:
                g_desc = f'{g_icon} {g_label}'
            elif g_act and g_label == g_act:
                meta_act = known_actions.get(f'kitten kitty_mux/kitten.py {g_act}')
                g_desc = meta_act[1] if meta_act is not None else g_label
                if g_icon and not g_desc.startswith(g_icon):
                    g_desc = f'{g_icon} {g_desc}'
            else:
                g_desc = g_label or g_icon or gkey
            goto_rows[gkey] = (seq_g, g_desc)
            seq_g += 1

        for key_disp, g_act in explicit_goto_maps:
            if g_act.startswith('kitten kitty_mux/kitten.py goto_tab '):
                gtoks = g_act[len('kitten kitty_mux/kitten.py goto_tab ') :].split()
                g_ic = gtoks[0] if gtoks else ''
                g_lbl = gtoks[2] if len(gtoks) > 2 else g_ic
                g_desc = f'{g_ic} {g_lbl}' if (g_ic and g_lbl and g_lbl != g_ic) else (g_lbl or g_act)
            else:
                meta_act = known_actions.get(g_act)
                g_desc = meta_act[1] if meta_act is not None else g_act
            prev = goto_rows.get(key_disp)
            goto_rows[key_disp] = (prev[0] if prev is not None else seq_g, g_desc)
            if prev is None:
                seq_g += 1

        if goto_rows:
            for gkey, (g_ord, g_desc) in goto_rows.items():
                by_cat['goto'].append((g_ord, f'{goto_chord} {gkey}', g_desc))
        elif goto_mode_raw:
            by_cat['tabs'].append((18, f'{goto_chord} <key>', 'Goto pinned tab leader'))

    if IS_MACOS:
        by_cat['tools'].append((20, '⌘Q', 'Quit Kitty (detach & save all ws)'))

    for idx, (ch, act) in enumerate(extra_other):
        by_cat['other'].append((idx, ch, act))

    # Build dedicated sections for user-defined custom keyboard modes (e.g. --new-mode agent)
    custom_cat_ids: list[str] = []
    for mname, mlist in custom_mode_maps.items():
        if not mlist:
            continue
        cat_id = f'mode:{mname}'
        custom_cat_ids.append(cat_id)
        mode_grouped: dict[tuple[int, str], list[str]] = {}
        for seq_idx, (chord_raw, action) in enumerate(mlist):
            chord = _format_chord(chord_raw, kitty_mod)
            meta = known_actions.get(action) or known_actions.get(_unwrap_combine_action(action))
            if meta is not None:
                desc = meta[1]
                order = meta[2]
            else:
                desc = action
                order = 500 + seq_idx
            lst = mode_grouped.setdefault((order, desc), [])
            if chord not in lst:
                lst.append(chord)
        by_cat[cat_id] = [
            (order, _merge_chords(chords), desc)
            for (order, desc), chords in mode_grouped.items()
        ]

    # Emit categories in canonical order (custom modes right after `goto`)
    ordered_cat_ids: list[str] = []
    for cat_id, _, _, _ in CATEGORIES:
        ordered_cat_ids.append(cat_id)
        if cat_id == 'goto':
            ordered_cat_ids.extend(custom_cat_ids)

    result: dict[str, list[tuple[str, str]]] = {}
    for cat_id in ordered_cat_ids:
        items = sorted(by_cat.get(cat_id, []), key=lambda t: (t[0], t[1]))
        if items:
            result[cat_id] = [(k, d) for _, k, d in items]
    return result


def _kitty_data_to_tab(data: dict[str, list[tuple[str, str]]], conf_path: str) -> CheatsheetTab:
    meta_map = {cid: (title, fg, bg) for cid, title, fg, bg in CATEGORIES}
    sections: list[HotkeySection] = []
    custom_idx = 0
    for cat_id, pairs in data.items():
        if not pairs:
            continue
        if cat_id in meta_map:
            title, fg, bg = meta_map[cat_id]
        elif cat_id.startswith('mode:'):
            title = _format_mode_title(cat_id[5:])
            fg, bg = _CUSTOM_MODE_ACCENTS[custom_idx % len(_CUSTOM_MODE_ACCENTS)]
            custom_idx += 1
        else:
            title = _format_mode_title(cat_id)
            fg, bg = _SECTION_ACCENTS[custom_idx % len(_SECTION_ACCENTS)]
            custom_idx += 1
        sections.append(
            HotkeySection(
                cat_id=cat_id,
                title=title,
                accent_fg=fg,
                accent_bg=bg,
                entries=[HotkeyEntry(key=k, desc=d) for k, d in pairs],
            )
        )
    home = os.path.expanduser('~')
    src_lbl = conf_path
    if src_lbl.startswith(home + os.sep):
        src_lbl = '~' + src_lbl[len(home) :]
    return CheatsheetTab(
        tab_id='kitty',
        title='Kitty',
        raw_title='Kitty',
        source_label=src_lbl,
        sections=sections,
        wrap_desc=True,
    )


# --- External Markdown cheatsheet parsing & offline cache ---

def _clean_md_heading(raw: str) -> str:
    s = raw.strip().rstrip('#').strip()
    s = s.replace('`', '')
    s = re.sub(r'\*\*([^*]+)\*\*', r'\1', s)
    s = re.sub(r'__([^_]+)__', r'\1', s)
    return ' '.join(s.split())


def _section_excluded(raw_title: str, exclude_patterns: list[str] | tuple[str, ...]) -> bool:
    if not exclude_patterns:
        return False
    low = raw_title.strip().lower()
    for pat in exclude_patterns:
        p = str(pat or '').strip()
        if not p:
            continue
        if p.startswith('re:') and len(p) > 3:
            with suppress(re.error):
                if re.search(p[3:], raw_title, re.IGNORECASE):
                    return True
            continue
        pl = p.lower()
        if low == pl or low.startswith(pl + ' ') or low.startswith(pl + '(') or low.startswith(pl + '/') or low.startswith(pl + ':'):
            return True
    return False


def _resolve_tab_alias(raw_title: str, aliases: dict[str, str] | None) -> str:
    if not aliases:
        return raw_title
    low = raw_title.strip().lower()
    for k, v in aliases.items():
        ks = str(k or '').strip().lower()
        vs = str(v or '').strip()
        if ks and vs and low == ks:
            return vs
    for k, v in aliases.items():
        ks = str(k or '').strip().lower()
        vs = str(v or '').strip()
        if ks and vs and (low.startswith(ks + ' ') or low.startswith(ks + '(') or low.startswith(ks + '/')):
            return vs
    return raw_title


def _find_colon_outside_backticks(text: str) -> int:
    in_code = False
    for idx, ch in enumerate(text):
        if ch == '`':
            in_code = not in_code
        elif ch == ':' and not in_code:
            return idx
    return -1


def _extract_key_and_context(lhs: str) -> tuple[str, str]:
    """Split a Markdown bullet LHS like `` `Space f` (normal/visual) `` into ``('Space f', '(normal/visual)')``."""
    contexts: list[str] = []
    key_chars: list[str] = []
    in_code = False
    i = 0
    n = len(lhs)
    while i < n:
        ch = lhs[i]
        if ch == '`':
            in_code = not in_code
            i += 1
            continue
        if ch == '(' and not in_code:
            depth = 1
            j = i + 1
            inner_code = False
            while j < n and depth > 0:
                cj = lhs[j]
                if cj == '`':
                    inner_code = not inner_code
                elif not inner_code:
                    if cj == '(':
                        depth += 1
                    elif cj == ')':
                        depth -= 1
                j += 1
            if depth == 0:
                ctx_txt = lhs[i:j].replace('`', '').strip()
                if ctx_txt:
                    contexts.append(ctx_txt)
                i = j
                continue
        key_chars.append(ch)
        i += 1

    key_str = ' '.join(''.join(key_chars).split())
    # Tidy slashes if context sat before `/`: e.g. `Space y  / :CopyPath` -> `Space y / :CopyPath`
    key_str = re.sub(r'\s*/\s*', ' / ', key_str).strip()
    ctx_str = ' '.join(contexts)
    return (key_str, ctx_str)


def _parse_markdown_bullet(text: str) -> HotkeyEntry | None:
    s = ' '.join(text.strip().split())
    if not s:
        return None
    colon_idx = _find_colon_outside_backticks(s)
    if colon_idx > 0:
        lhs = s[:colon_idx].strip()
        rhs = s[colon_idx + 1 :].strip()
        key, ctx = _extract_key_and_context(lhs)
        if key:
            return HotkeyEntry(key=key, desc=rhs, context=ctx)
    # Fallback: first inline backtick span as key
    m = re.match(r'^`([^`]+)`\s*(.*)$', s)
    if m:
        return HotkeyEntry(key=m.group(1).strip(), desc=m.group(2).lstrip(':-–— ').strip())
    return HotkeyEntry(key='', desc=s)


def _read_markdown_with_cache(path: str) -> tuple[str, bool]:
    """Read Markdown from ``path`` with automatic local cache fallback for offline/network paths."""
    expanded = os.path.expanduser(str(path or '').strip())
    if not expanded:
        return ('', False)
    cache_path = mux_paths.hotkeys_cache_path(expanded)
    try:
        with open(expanded, encoding='utf-8') as f:
            text = f.read()
        with suppress(OSError):
            existing = ''
            if os.path.exists(cache_path):
                with open(cache_path, encoding='utf-8') as cf:
                    existing = cf.read()
            if existing != text:
                mux_paths.ensure_state_dir()
                tmp = f'{cache_path}.{os.getpid()}.tmp'
                with open(tmp, 'w', encoding='utf-8') as cf:
                    cf.write(text)
                os.replace(tmp, cache_path)
        return (text, False)
    except OSError:
        try:
            with open(cache_path, encoding='utf-8') as cf:
                return (cf.read(), True)
        except OSError:
            return ('', False)


def _match_auto_tab_patterns(
    raw_title: str,
    display_title: str,
    auto_tabs: dict[str, str] | None,
) -> list[str]:
    if not auto_tabs:
        return []
    pats: list[str] = []
    targets = {raw_title.strip().lower(), display_title.strip().lower()}
    for k, pat in auto_tabs.items():
        ks = str(k or '').strip().lower()
        ps = str(pat or '').strip()
        if not ks or not ps:
            continue
        if ks in targets or any(t.startswith(ks + ' ') or t.startswith(ks + '(') or t.startswith(ks + '/') for t in targets):
            if ps not in pats:
                pats.append(ps)
    return pats


def parse_markdown_cheatsheet(
    text: str,
    *,
    source_label: str = '',
    exclude_sections: list[str] | tuple[str, ...] = (),
    auto_tabs: dict[str, str] | None = None,
    tab_aliases: dict[str, str] | None = None,
    cached: bool = False,
) -> list[CheatsheetTab]:
    """Parse a structured Markdown cheatsheet (``## Tab`` / ``### Category`` / ``- `key`: desc``) into tabs."""
    tabs: list[CheatsheetTab] = []
    cur_tab: CheatsheetTab | None = None
    cur_sec: HotkeySection | None = None
    skip_tab = False
    in_fence = False
    pending_bullet: list[str] = []

    def _flush_bullet() -> None:
        nonlocal cur_sec
        if not pending_bullet or skip_tab or cur_tab is None:
            pending_bullet.clear()
            return
        entry = _parse_markdown_bullet(' '.join(pending_bullet))
        pending_bullet.clear()
        if entry is None:
            return
        if cur_sec is None:
            fg, bg = _SECTION_ACCENTS[len(cur_tab.sections) % len(_SECTION_ACCENTS)]
            cur_sec = HotkeySection(
                cat_id=f'{cur_tab.tab_id}:general',
                title='General',
                accent_fg=fg,
                accent_bg=bg,
                entries=[],
            )
            cur_tab.sections.append(cur_sec)
        cur_sec.entries.append(entry)

    def _finish_tab() -> None:
        nonlocal cur_tab, cur_sec
        _flush_bullet()
        if cur_tab is not None:
            cur_tab.sections = [sec for sec in cur_tab.sections if sec.entries]
            if cur_tab.sections:
                tabs.append(cur_tab)
        cur_tab = None
        cur_sec = None

    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if stripped.startswith('```') or stripped.startswith('~~~'):
            _flush_bullet()
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if not stripped:
            _flush_bullet()
            continue
        if re.fullmatch(r'[-*_]{3,}', stripped):
            _flush_bullet()
            continue

        m_h2 = re.match(r'^##(?!#)\s+(.*)$', stripped)
        if m_h2:
            _finish_tab()
            raw_title = _clean_md_heading(m_h2.group(1))
            if not raw_title or _section_excluded(raw_title, exclude_sections):
                skip_tab = True
                continue
            skip_tab = False
            disp_title = _resolve_tab_alias(raw_title, tab_aliases)
            slug = re.sub(r'[^a-z0-9]+', '_', raw_title.lower()).strip('_') or f'tab_{len(tabs) + 1}'
            cur_tab = CheatsheetTab(
                tab_id=f'md:{slug}',
                title=disp_title,
                raw_title=raw_title,
                source_label=source_label,
                sections=[],
                auto_tab_patterns=_match_auto_tab_patterns(raw_title, disp_title, auto_tabs),
                cached=cached,
                wrap_desc=True,
            )
            cur_sec = None
            continue

        if skip_tab:
            continue

        m_h3 = re.match(r'^###(?!#)\s+(.*)$', stripped)
        if m_h3:
            _flush_bullet()
            sec_title = _clean_md_heading(m_h3.group(1))
            if cur_tab is None:
                fallback_title = os.path.splitext(os.path.basename(source_label))[0] or 'Cheatsheet'
                cur_tab = CheatsheetTab(
                    tab_id='md:default',
                    title=fallback_title,
                    raw_title=fallback_title,
                    source_label=source_label,
                    sections=[],
                    auto_tab_patterns=_match_auto_tab_patterns(fallback_title, fallback_title, auto_tabs),
                    cached=cached,
                    wrap_desc=True,
                )
            if sec_title:
                fg, bg = _SECTION_ACCENTS[len(cur_tab.sections) % len(_SECTION_ACCENTS)]
                cur_sec = HotkeySection(
                    cat_id=f'{cur_tab.tab_id}:{len(cur_tab.sections)}',
                    title=sec_title,
                    accent_fg=fg,
                    accent_bg=bg,
                    entries=[],
                )
                cur_tab.sections.append(cur_sec)
            continue

        # Ignore H1 / deeper headings after flushing pending bullets
        if stripped.startswith('#'):
            _flush_bullet()
            continue

        m_bullet = re.match(r'^[-*+]\s+(.*)$', stripped)
        if m_bullet:
            _flush_bullet()
            if cur_tab is None:
                fallback_title = os.path.splitext(os.path.basename(source_label))[0] or 'Cheatsheet'
                cur_tab = CheatsheetTab(
                    tab_id='md:default',
                    title=fallback_title,
                    raw_title=fallback_title,
                    source_label=source_label,
                    sections=[],
                    auto_tab_patterns=_match_auto_tab_patterns(fallback_title, fallback_title, auto_tabs),
                    cached=cached,
                    wrap_desc=True,
                )
            pending_bullet.append(m_bullet.group(1).strip())
            continue

        # Continuation line of an active bullet
        if pending_bullet:
            pending_bullet.append(stripped)

    _finish_tab()
    return tabs


def load_all_tabs(
    conf_path: str = KITTY_CONF,
    *,
    context: dict[str, Any] | None = None,
) -> list[CheatsheetTab]:
    """Load the dynamic Kitty tab followed by any configured external Markdown cheatsheet tabs."""
    kitty_data = parse_kitty_hotkeys(conf_path, context=context) if context else parse_kitty_hotkeys(conf_path)
    tabs: list[CheatsheetTab] = [_kitty_data_to_tab(kitty_data, conf_path)]
    for src in _load_hotkeys_sources():
        src_path = src.get('path') or ''
        if not src_path:
            continue
        md_text, is_cached = _read_markdown_with_cache(src_path)
        if not md_text:
            continue
        label = os.path.basename(src_path) or src_path
        md_tabs = parse_markdown_cheatsheet(
            md_text,
            source_label=label,
            exclude_sections=src.get('exclude_sections') or (),
            auto_tabs=src.get('auto_tabs') or {},
            tab_aliases=src.get('tab_aliases') or {},
            cached=is_cached,
        )
        tabs.extend(md_tabs)
    return tabs


def _read_context_file(context_file: str) -> dict[str, Any]:
    if not context_file:
        return {}
    try:
        with open(context_file, encoding='utf-8') as f:
            raw = json.load(f)
        return raw if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        return {}


def select_initial_tab(tabs: list[CheatsheetTab], context: dict[str, Any] | None) -> int:
    """Choose the initial tab index based on active-pane program context and tab ``auto_tab_patterns``."""
    if not tabs or len(tabs) <= 1 or not isinstance(context, dict):
        return 0
    if context.get('shell_idle'):
        return 0

    commands = [str(c) for c in (context.get('commands') or ()) if str(c).strip()]
    app = str(context.get('app') or '').strip()
    title = str(context.get('title') or '').strip()

    # Check high-precision signals first: foreground commands -> OSC app -> window title
    buckets: list[list[str]] = [
        commands,
        [app] if app else [],
        [title] if title else [],
    ]
    for bucket in buckets:
        if not bucket:
            continue
        for idx, tab in enumerate(tabs):
            if idx == 0 or not tab.auto_tab_patterns:
                continue
            for pat in tab.auto_tab_patterns:
                with suppress(re.error):
                    rx = re.compile(pat)
                    if any(rx.search(val) for val in bucket):
                        return idx
    return 0


# --- Rendering helpers ---

def _dwidth(text: str) -> int:
    return tui_term.display_width(text)


def _pill(text: str, fg: str, bg: str, bg_as_fg: str, bold: bool = False) -> tuple[str, int]:
    b = BOLD if bold else ''
    return (f'{bg_as_fg}{BG_NONE}{CAP_L}{fg}{bg}{b}{text}{NOBOLD}{bg_as_fg}{BG_NONE}{CAP_R}{RST}', _dwidth(text) + 2)


def _keycap(key: str, fg: str | None = None) -> tuple[str, int]:
    return _pill(key, FG_TEXT if fg is None else fg, BG_SURFACE1, FG_SURFACE1, bold=True)


def _clip(text: str, max_w: int) -> str:
    return tui_term.truncate_display(text, max_w)


def _parse_inline_code(text: str) -> tuple[str, list[tuple[int, int]]]:
    """Strip Markdown inline backticks and return ``(plain_text, code_char_spans)``."""
    out: list[str] = []
    spans: list[tuple[int, int]] = []
    i = 0
    n = len(text)
    while i < n:
        if text[i] == '`':
            end = text.find('`', i + 1)
            if end > i + 1:
                start_pos = len(out)
                seg = text[i + 1 : end]
                out.extend(seg)
                spans.append((start_pos, len(out)))
                i = end + 1
                continue
        out.append(text[i])
        i += 1
    return (''.join(out), spans)


def _style_char_slice(
    plain: str,
    start: int,
    end: int,
    ctx_end: int,
    code_spans: list[tuple[int, int]],
    *,
    ctx_fg: str | None = None,
    base_fg: str | None = None,
    code_fg: str | None = None,
) -> tuple[str, int]:
    """Render ``plain[start:end]`` with per-character fg colors and return ``(ansi_str, visible_width)``."""
    eff_ctx_fg = FG_OVERLAY0 if ctx_fg is None else ctx_fg
    eff_base_fg = FG_TEXT if base_fg is None else base_fg
    eff_code_fg = FG_LAVENDER if code_fg is None else code_fg
    out: list[str] = []
    cur_fg = ''
    vis_w = 0
    for pos in range(start, end):
        ch = plain[pos]
        if pos < ctx_end:
            want_fg = eff_ctx_fg
        elif any(s <= pos < e for s, e in code_spans):
            want_fg = eff_code_fg
        else:
            want_fg = eff_base_fg
        if want_fg != cur_fg:
            out.append(want_fg)
            cur_fg = want_fg
        out.append(ch)
        vis_w += tui_term.char_width(ch)
    if cur_fg:
        out.append(RST)
    return (''.join(out), vis_w)


def _wrap_styled_desc(
    desc: str,
    max_w: int,
    *,
    context: str = '',
    wrap: bool = True,
) -> list[tuple[str, int]]:
    """Wrap description (with optional dim ``context`` prefix & inline-code highlighting) to ``max_w``."""
    if max_w <= 0:
        return [('', 0)]
    plain_desc, raw_spans = _parse_inline_code(desc)
    ctx_prefix = f'{context} ' if (context and plain_desc) else context
    ctx_end = len(ctx_prefix)
    full_plain = ctx_prefix + plain_desc
    shifted_spans = [(s + ctx_end, e + ctx_end) for s, e in raw_spans]

    if not full_plain:
        return [('', 0)]

    if not wrap:
        clipped = _clip(full_plain, max_w)
        # Recompute safe slice end
        if clipped == full_plain:
            return [_style_char_slice(full_plain, 0, len(full_plain), ctx_end, shifted_spans)]
        keep_len = max(0, len(clipped) - 1)
        s_ansi, w = _style_char_slice(full_plain, 0, keep_len, ctx_end, shifted_spans)
        return [(f'{s_ansi}{FG_TEXT}…{RST}', w + 1)]

    # Word-wrap over full_plain by display width
    lines_idx: list[tuple[int, int]] = []
    n = len(full_plain)
    pos = 0
    while pos < n:
        while pos < n and full_plain[pos] == ' ':
            pos += 1
        if pos >= n:
            break
        cur_w = 0
        end = pos
        last_space = -1
        while end < n:
            ch = full_plain[end]
            cw = tui_term.char_width(ch)
            if cur_w + cw > max_w:
                break
            if ch == ' ':
                last_space = end
            cur_w += cw
            end += 1
        if end < n and last_space > pos:
            line_end = last_space
            next_pos = last_space + 1
        elif end == pos:
            # Single character wider than max_w: force advance by 1
            line_end = pos + 1
            next_pos = pos + 1
        else:
            line_end = end
            next_pos = end
        # Trim trailing spaces on line
        while line_end > pos and full_plain[line_end - 1] == ' ':
            line_end -= 1
        lines_idx.append((pos, line_end))
        pos = next_pos

    if not lines_idx:
        return [('', 0)]
    return [_style_char_slice(full_plain, s, e, ctx_end, shifted_spans) for s, e in lines_idx]


def _render_section_lines(
    title: str,
    accent_fg: str,
    accent_bg: str,
    entries: list[HotkeyEntry],
    col_w: int,
    *,
    wrap_desc: bool = True,
) -> list[tuple[str, int]]:
    """Render one category block as [(ansi_str, visible_width), ...] within col_w."""
    lines: list[tuple[str, int]] = []
    title_disp = _clip(title, max(8, col_w - 6))
    hdr_pill, hdr_w = _pill(f' {title_disp} ', FG_CRUST, accent_bg, accent_fg, bold=True)
    rule_w = max(0, col_w - hdr_w - 1)
    hdr_line = f'{hdr_pill} {FG_SURFACE1}{"─" * rule_w}{RST}' if rule_w > 0 else hdr_pill
    hdr_vis = (hdr_w + 1 + rule_w) if rule_w > 0 else hdr_w
    if hdr_vis < col_w:
        hdr_line += ' ' * (col_w - hdr_vis)
        hdr_vis = col_w
    lines.append((hdr_line, hdr_vis))

    # Cap aligned key column so one outlier key never wastes horizontal space across
    # an entire section; medium keys keep inline layout with a 1-space gap, while
    # very long command keys break onto their own line instead of squishing descriptions.
    if col_w >= 80:
        inline_cap = min(34, max(16, col_w - 40))
        align_cap = 20 if IS_MACOS else 24
    else:
        inline_cap = min(22 if IS_MACOS else 25, max(12, col_w - 22))
        align_cap = 14 if IS_MACOS else 20
    aligned_widths = [_dwidth(e.key) + 2 for e in entries if e.key and (_dwidth(e.key) + 2) <= align_cap]
    key_col_w = min(align_cap, max(11, max(aligned_widths, default=11)))

    for entry in entries:
        chord = entry.key
        if not chord:
            wrapped = _wrap_styled_desc(entry.desc, col_w, context=entry.context, wrap=wrap_desc)
            for d_ansi, d_w in wrapped:
                pad_r = ' ' * max(0, col_w - d_w)
                lines.append((f'{d_ansi}{pad_r}', col_w))
            continue

        raw_kw = _dwidth(chord) + 2
        if raw_kw > inline_cap and wrap_desc:
            # Long chord/command gets its own header line, description wraps cleanly beneath
            chord_disp = _clip(chord, max(4, col_w - 2))
            kc, kw = _keycap(chord_disp)
            lines.append((f'{kc}{" " * max(0, col_w - kw)}', col_w))
            indent = 4
            desc_budget = max(10, col_w - indent)
            wrapped = _wrap_styled_desc(entry.desc, desc_budget, context=entry.context, wrap=True)
            for d_ansi, d_w in wrapped:
                pad_r = ' ' * max(0, col_w - indent - d_w)
                lines.append((f'{" " * indent}{d_ansi}{pad_r}', col_w))
            continue

        chord_disp = _clip(chord, max(4, inline_cap - 2)) if raw_kw > inline_cap else chord
        kc, kw = _keycap(chord_disp)
        pad_k = max(1, key_col_w - kw + 1)
        desc_col = kw + pad_k
        desc_budget = max(10, col_w - desc_col)
        wrapped = _wrap_styled_desc(entry.desc, desc_budget, context=entry.context, wrap=wrap_desc)
        first_ansi, first_w = wrapped[0]
        row_w = desc_col + first_w
        row_s = f'{kc}{" " * pad_k}{first_ansi}{" " * max(0, col_w - row_w)}'
        lines.append((row_s, col_w))
        if len(wrapped) > 1:
            cont_indent = ' ' * desc_col
            for cont_ansi, cont_w in wrapped[1:]:
                pad_r = ' ' * max(0, col_w - desc_col - cont_w)
                lines.append((f'{cont_indent}{cont_ansi}{pad_r}', col_w))

    lines.append((' ' * col_w, col_w))
    return lines


def _pack_sections_to_rows(
    sections: list[tuple[str, str, str, list[HotkeyEntry], bool]],
    inner_w: int,
) -> list[str]:
    """Pack rendered section blocks into a balanced 2-column (or 1-column) row list."""
    if inner_w >= 94 and len(sections) >= 2:
        gap = 4
        col_w = (inner_w - gap) // 2
        blocks = [
            _render_section_lines(title, fg, bg, items, col_w, wrap_desc=wrap_desc)
            for title, fg, bg, items, wrap_desc in sections
        ]
        left_lines: list[tuple[str, int]] = []
        right_lines: list[tuple[str, int]] = []
        for blk in blocks:
            if len(left_lines) <= len(right_lines):
                left_lines.extend(blk)
            else:
                right_lines.extend(blk)
        while left_lines and not left_lines[-1][0].strip():
            left_lines.pop()
        while right_lines and not right_lines[-1][0].strip():
            right_lines.pop()

        total_h = max(len(left_lines), len(right_lines))
        blank_col = ' ' * col_w
        spacer = ' ' * gap
        out: list[str] = []
        for i in range(total_h):
            ls = left_lines[i][0] if i < len(left_lines) else blank_col
            rs = right_lines[i][0] if i < len(right_lines) else blank_col
            used = col_w * 2 + gap
            trail = ' ' * max(0, inner_w - used)
            out.append(f'{ls}{spacer}{rs}{trail}')
        return out

    out = []
    for title, fg, bg, items, wrap_desc in sections:
        for s, _ in _render_section_lines(title, fg, bg, items, inner_w, wrap_desc=wrap_desc):
            out.append(s)
    while out and not out[-1].strip():
        out.pop()
    return out


def _entry_matches_tokens(
    tab: CheatsheetTab,
    sec: HotkeySection,
    entry: HotkeyEntry,
    tokens: list[str],
) -> bool:
    hay = f'{tab.title} {tab.raw_title} {sec.title} {entry.key} {entry.context} {entry.desc}'.lower()
    return all(tok in hay for tok in tokens)


def _build_tabs_body_rows(
    tabs: list[CheatsheetTab],
    active_tab: int,
    inner_w: int,
    query: str,
) -> tuple[list[str], int]:
    """Build body rows for either active tab (no query) or global cross-tab search (active tab first)."""
    q = query.strip().lower()
    if not tabs:
        return ([''], 0)
    active_idx = max(0, min(active_tab, len(tabs) - 1))

    if not q:
        cur = tabs[active_idx]
        blocks = [
            (sec.title, sec.accent_fg, sec.accent_bg, sec.entries, cur.wrap_desc)
            for sec in cur.sections
            if sec.entries
        ]
        if not blocks:
            msg = f'No hotkeys in {cur.title}'
            pad = max(0, (inner_w - _dwidth(msg)) // 2)
            trail = max(0, inner_w - pad - _dwidth(msg))
            return ([' ' * inner_w, f'{" " * pad}{FG_OVERLAY0}{msg}{RST}{" " * trail}', ' ' * inner_w], 0)
        return (_pack_sections_to_rows(blocks, inner_w), sum(len(s[3]) for s in blocks))

    # Cross-tab search: active tab's matches first, then remaining tabs in order
    tokens = [t for t in q.split() if t]
    ordered_indices = [active_idx] + [i for i in range(len(tabs)) if i != active_idx]
    multi_tab = len(tabs) > 1
    matched_blocks: list[tuple[str, str, str, list[HotkeyEntry], bool]] = []
    hit_count = 0
    for idx in ordered_indices:
        tab = tabs[idx]
        for sec in tab.sections:
            hits = [e for e in sec.entries if _entry_matches_tokens(tab, sec, e, tokens)]
            if hits:
                hit_count += len(hits)
                sec_title = f'{tab.title} · {sec.title}' if multi_tab else sec.title
                matched_blocks.append((sec_title, sec.accent_fg, sec.accent_bg, hits, tab.wrap_desc))

    if not matched_blocks:
        msg = f'No hotkeys matching "{query}"'
        msg_w = _dwidth(msg)
        pad = max(0, (inner_w - msg_w) // 2)
        trail = max(0, inner_w - pad - msg_w)
        return ([' ' * inner_w, f'{" " * pad}{FG_OVERLAY0}{msg}{RST}{" " * trail}', ' ' * inner_w], 0)

    return (_pack_sections_to_rows(matched_blocks, inner_w), hit_count)


def _render_header_bar(
    tabs: list[CheatsheetTab],
    active_tab: int,
    inner_w: int,
    query: str,
    searching: bool,
    hit_count: int,
) -> tuple[str, int, str, int]:
    """Render left (title or numbered tabs) and right (search or source badge) header widgets."""
    cur_tab = tabs[max(0, min(active_tab, len(tabs) - 1))] if tabs else None
    if len(tabs) <= 1:
        title_pill, title_w = _pill(f'{ICON_KEYS}  Kitty Hotkeys', FG_CRUST, BG_BLUE, FG_BLUE, bold=True)
        if searching or query:
            cursor_ch = '▌' if searching else ''
            q_disp = _clip(query, max(8, inner_w - title_w - 12))
            srch_pill, srch_w = _pill(f'{ICON_SEARCH} {q_disp}{cursor_ch}', FG_CRUST, BG_YELLOW, FG_YELLOW, bold=True)
            return (title_pill, title_w, srch_pill, srch_w)
        src_txt = cur_tab.source_label if cur_tab else '~/.config/kitty/kitty.conf'
        hint_pill, hint_w = _pill(src_txt, FG_SUBTEXT0, BG_SURFACE0, FG_SURFACE0, bold=False)
        return (title_pill, title_w, hint_pill, hint_w)

    # Multi-tab header: build right widget first so we know remaining budget for tabs
    if searching or query:
        cursor_ch = '▌' if searching else ''
        suffix = f'  {hit_count}' if query else ''
        q_disp = _clip(query, max(6, min(28, inner_w // 3)))
        hdr_right, hdr_rw = _pill(f'{ICON_SEARCH} {q_disp}{cursor_ch}{suffix}', FG_CRUST, BG_YELLOW, FG_YELLOW, bold=True)
    else:
        src_lbl = (cur_tab.source_label if cur_tab else '') or ''
        if cur_tab and cur_tab.cached and src_lbl:
            src_lbl = f'{src_lbl} (cached)'
        src_lbl = _clip(src_lbl, max(10, inner_w // 3))
        hdr_right, hdr_rw = _pill(src_lbl, FG_SUBTEXT0, BG_SURFACE0, FG_SURFACE0, bold=False)

    tab_budget = max(20, inner_w - hdr_rw - 2)
    tab_parts: list[str] = []
    tab_w = 0
    for idx, tab in enumerate(tabs):
        num = f'{idx + 1} ' if idx < 9 else ''
        is_active = idx == active_tab and not (searching or query)
        if is_active:
            lbl = f'{ICON_KEYS} {num}{tab.title}' if idx == 0 else f'{num}{tab.title}'
            pill_s, pw = _pill(f' {lbl} ', FG_CRUST, BG_BLUE, FG_BLUE, bold=True)
        elif idx == active_tab:
            # Searching while anchored on this tab: keep subtle lavender highlight
            lbl = f'{num}{tab.title}'
            pill_s, pw = _pill(f' {lbl} ', FG_LAVENDER, BG_SURFACE1, FG_SURFACE1, bold=True)
        else:
            lbl = f'{num}{tab.title}'
            pill_s, pw = _pill(f' {lbl} ', FG_SUBTEXT0, BG_SURFACE0, FG_SURFACE0, bold=False)
        sep_w = 1 if tab_parts else 0
        if tab_w + sep_w + pw > tab_budget and tab_parts:
            # Elide remaining tabs cleanly on narrow windows
            if tab_w + 2 <= tab_budget:
                tab_parts.append(f'{FG_OVERLAY0}…{RST}')
                tab_w += 2
            break
        tab_parts.append(pill_s)
        tab_w += sep_w + pw

    return (' '.join(tab_parts), tab_w, hdr_right, hdr_rw)


def _render_screen_tabs(
    tabs: list[CheatsheetTab],
    active_tab: int,
    cols: int,
    lines: int,
    scroll: int,
    query: str,
    searching: bool,
) -> tuple[str, int]:
    sync_theme()
    card_w = min(134, max(54, cols - 2))
    inner_w = card_w - 4  # '│ ' + inner + ' │'

    body_rows, hit_count = _build_tabs_body_rows(tabs, active_tab, inner_w, query)
    hdr_left, hdr_lw, hdr_right, hdr_rw = _render_header_bar(
        tabs, active_tab, inner_w, query, searching, hit_count
    )

    # Chrome rows: top(1) + header(1) + sep(1) + pad(1) + [body] + pad(1) + sep(1) + footer(1) + bot(1) = 8
    max_body_h = max(3, lines - 10)
    max_scroll = max(0, len(body_rows) - max_body_h)
    scroll = max(0, min(scroll, max_scroll))
    visible_body = list(body_rows[scroll : scroll + max_body_h])
    # Keep consistent full-card height when switching tabs so the border never jumps vertically
    if len(tabs) > 1 and len(visible_body) < max_body_h:
        blank_inner = ' ' * inner_w
        visible_body.extend([blank_inner] * (max_body_h - len(visible_body)))

    k_q, kw_q = _keycap('Esc')
    if max_scroll > 0:
        pos_txt = f'{scroll + 1}-{min(len(body_rows), scroll + max_body_h)}/{len(body_rows)}'
        f_right = f'{FG_OVERLAY0}{pos_txt}{RST}  {k_q} {FG_SUBTEXT0}close{RST}'
        f_rw = _dwidth(pos_txt) + 2 + kw_q + 6
    else:
        f_right = f'{k_q} {FG_SUBTEXT0}close{RST}'
        f_rw = kw_q + 6

    # Footer (responsive so narrow terminals never overflow card_w)
    if searching:
        k_ent, kw_ent = _keycap('⏎')
        k_esc, kw_esc = _keycap('Esc')
        f_left = f'{k_ent} {FG_SUBTEXT0}done{RST}  {k_esc} {FG_SUBTEXT0}clear{RST}'
        f_lw = kw_ent + 5 + 2 + kw_esc + 6
    elif len(tabs) > 1:
        k_s, kw_s = _keycap('/')
        tab_range = f'1-{min(9, len(tabs))}'
        k_tab, kw_tab = _keycap(f'{tab_range} · h/l')
        k_mv, kw_mv = _keycap('j / k')
        f_left = f'{k_s} {FG_SUBTEXT0}filter all{RST}  {k_tab} {FG_SUBTEXT0}tab{RST}  {k_mv} {FG_SUBTEXT0}scroll{RST}'
        f_lw = kw_s + 11 + 2 + kw_tab + 4 + 2 + kw_mv + 7
        if f_lw + 1 + f_rw > inner_w:
            k_tab_s, kw_tab_s = _keycap(tab_range)
            f_left = f'{k_s} {FG_SUBTEXT0}filter{RST}  {k_tab_s} {FG_SUBTEXT0}tab{RST}'
            f_lw = kw_s + 7 + 2 + kw_tab_s + 4
        if f_lw + 1 + f_rw > inner_w:
            f_left = f'{k_s} {FG_SUBTEXT0}filter{RST}'
            f_lw = kw_s + 7
    else:
        k_s, kw_s = _keycap('/')
        k_mv, kw_mv = _keycap('j / k')
        f_left = f'{k_s} {FG_SUBTEXT0}filter{RST}  {k_mv} {FG_SUBTEXT0}scroll{RST}'
        f_lw = kw_s + 7 + 2 + kw_mv + 7
        if f_lw + 1 + f_rw > inner_w:
            f_left = f'{k_s} {FG_SUBTEXT0}filter{RST}'
            f_lw = kw_s + 7

    def pad_row(ls: str, lw: int, rs: str, rw: int) -> str:
        g = max(1, inner_w - lw - rw)
        return f'{FG_SURFACE1}│{RST} {ls}{" " * g}{rs} {FG_SURFACE1}│{RST}'

    top_border = f'{FG_SURFACE1}╭{"─" * (card_w - 2)}╮{RST}'
    mid_border = f'{FG_SURFACE1}├{"─" * (card_w - 2)}┤{RST}'
    bot_border = f'{FG_SURFACE1}╰{"─" * (card_w - 2)}╯{RST}'
    blank_row = f'{FG_SURFACE1}│{" " * (card_w - 2)}│{RST}'

    rows = [
        top_border,
        pad_row(hdr_left, hdr_lw, hdr_right, hdr_rw),
        mid_border,
        blank_row,
    ]
    for br in visible_body:
        rows.append(f'{FG_SURFACE1}│{RST} {br} {FG_SURFACE1}│{RST}')
    rows.extend([
        blank_row,
        mid_border,
        pad_row(f_left, f_lw, f_right, f_rw),
        bot_border,
    ])

    left_pad = ' ' * max(0, (cols - card_w) // 2)
    top_pad = max(0, (lines - len(rows)) // 2)
    buf = ['\033[?2026h\033[H\033[J']
    if top_pad > 0:
        buf.append('\n' * top_pad)
    buf.append('\n'.join(f'{left_pad}{r}' for r in rows))
    buf.append('\033[?2026l')
    return (''.join(buf), max_scroll)


def _render_screen(
    data: dict[str, list[tuple[str, str]]],
    cols: int,
    lines: int,
    scroll: int,
    query: str,
    searching: bool,
) -> tuple[str, int]:
    """Backward-compatible single-tab renderer wrapper."""
    tabs = [_kitty_data_to_tab(data, KITTY_CONF)]
    return _render_screen_tabs(tabs, 0, cols, lines, scroll, query, searching)


def _write_pid_file(pid_file: str) -> None:
    if not pid_file:
        return
    with suppress(OSError):
        os.makedirs(os.path.dirname(pid_file), mode=0o700, exist_ok=True)
        with open(pid_file, 'w', encoding='utf-8') as f:
            f.write(str(os.getpid()))


def _remove_pid_file(pid_file: str) -> None:
    if not pid_file:
        return
    with suppress(OSError):
        if os.path.exists(pid_file):
            with open(pid_file, encoding='utf-8') as f:
                if f.read().strip() == str(os.getpid()):
                    os.unlink(pid_file)


_MAC_ACTIVATE_FUNCS: tuple[Any, Any, Any, Any, Any] | None = None


def _init_macos_activator() -> tuple[Any, Any, Any, Any, Any] | None:
    global _MAC_ACTIVATE_FUNCS
    if sys.platform != 'darwin':
        return None
    if _MAC_ACTIVATE_FUNCS is not None:
        return _MAC_ACTIVATE_FUNCS
    try:
        objc = ctypes.CDLL('/usr/lib/libobjc.A.dylib')
        with suppress(OSError):
            ctypes.CDLL('/System/Library/Frameworks/AppKit.framework/AppKit')
        objc.objc_getClass.argtypes = [ctypes.c_char_p]
        objc.objc_getClass.restype = ctypes.c_void_p
        objc.sel_registerName.argtypes = [ctypes.c_char_p]
        objc.sel_registerName.restype = ctypes.c_void_p
        msg_pid = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int)(('objc_msgSend', objc))
        msg_act = ctypes.CFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint64)(('objc_msgSend', objc))
        cls = objc.objc_getClass(b'NSRunningApplication')
        sel_pid = objc.sel_registerName(b'runningApplicationWithProcessIdentifier:')
        sel_act = objc.sel_registerName(b'activateWithOptions:')
        if cls:
            _MAC_ACTIVATE_FUNCS = (cls, sel_pid, sel_act, msg_pid, msg_act)
            return _MAC_ACTIVATE_FUNCS
    except Exception:
        pass
    return None


def _activate_macos_pid(pid: int) -> bool:
    """Explicitly return macOS focus to parent Kitty after hiding the popup."""
    if sys.platform != 'darwin' or pid <= 1:
        return False
    funcs = _init_macos_activator()
    if funcs is None:
        return False
    cls, sel_pid, sel_act, msg_pid, msg_act = funcs
    try:
        app = msg_pid(cls, sel_pid, int(pid))
        if not app:
            return False
        return bool(msg_act(app, sel_act, 2))
    except Exception:
        return False


def _infer_parent_pid(explicit_pid: int, pid_file: str, rc_sock: str) -> int:
    return panel_proto.infer_parent_kitty_pid(explicit_pid, pid_file, rc_sock)


def _hide_panel_fast(rc_sock: str, parent_pid: int = 0) -> bool:
    res = panel_proto.send_panel_rc(
        rc_sock,
        'resize-os-window',
        {'action': 'hide'},
        timeout=0.3,
    )
    if res is None:
        return False
    _activate_macos_pid(parent_pid)
    return True


def _parent_alive(parent_pid: int) -> bool:
    return panel_proto.is_parent_kitty_alive(parent_pid)


def _clear_visible_flag(visible_flag: str) -> None:
    if visible_flag:
        panel_proto.cleanup_panel_files([visible_flag])


def run_panel(
    conf_path: str = KITTY_CONF,
    pid_file: str = '',
    rc_sock: str = '',
    visible_flag: str = '',
    parent_pid: int = 0,
    context_file: str = '',
) -> int:
    persistent = bool(rc_sock)
    parent_pid = _infer_parent_pid(parent_pid, pid_file, rc_sock)
    if sys.platform == 'darwin' and parent_pid > 1:
        threading.Thread(target=_init_macos_activator, name='hotkeys-appkit-init', daemon=True).start()
    sync_theme()
    pane_ctx = _read_context_file(context_file)
    tabs = load_all_tabs(conf_path, context=pane_ctx)
    active_tab = select_initial_tab(tabs, pane_ctx)
    fd = sys.stdin.fileno()
    wake = tui_term.WakePipe()
    decoder = tui_term.IncrementalKeyDecoder()

    needs_reload = False
    should_exit = False
    parent_dead = False

    def _on_winch(_sig: int, _frame: Any) -> None:
        wake.wake()

    def _on_usr1(_sig: int, _frame: Any) -> None:
        nonlocal needs_reload
        needs_reload = True
        wake.wake()

    def _on_term(_sig: int, _frame: Any) -> None:
        nonlocal should_exit
        should_exit = True
        wake.wake()

    def _on_parent_dead() -> None:
        nonlocal should_exit, parent_dead
        parent_dead = True
        should_exit = True
        wake.wake()

    # P1-6: Install SIGWINCH/SIGUSR1/SIGTERM/SIGHUP BEFORE publishing pid_file!
    prev_signals = tui_term.install_panel_signals(
        on_winch=_on_winch,
        on_usr1=_on_usr1,
        on_term=_on_term,
    )
    _write_pid_file(pid_file)
    watchdog = (
        panel_proto.start_parent_exit_watchdog(parent_pid, _on_parent_dead)
        if parent_pid > 1
        else None
    )

    scroll = 0
    query = ''
    searching = False
    max_scroll = 0
    need_render = True
    try:
        with tui_term.RawTerminal(fd=fd, alt_screen=True):
            while not should_exit and not parent_dead:
                if persistent and not _parent_alive(parent_pid):
                    parent_dead = True
                    return 0
                if needs_reload or sync_theme():
                    sync_theme()
                    needs_reload = False
                    pane_ctx = _read_context_file(context_file)
                    tabs = load_all_tabs(conf_path, context=pane_ctx)
                    active_tab = select_initial_tab(tabs, pane_ctx)
                    scroll = 0
                    query = ''
                    searching = False
                    need_render = True

                if need_render:
                    try:
                        sz = os.get_terminal_size()
                        cols, lines = sz.columns, sz.lines
                    except OSError:
                        cols, lines = 136, 52

                    frame, max_scroll = _render_screen_tabs(tabs, active_tab, cols, lines, scroll, query, searching)
                    scroll = max(0, min(scroll, max_scroll))
                    with suppress(OSError):
                        os.write(sys.stdout.fileno(), frame.encode('utf-8'))
                    need_render = False

                timeout = (
                    None
                    if (watchdog is not None and watchdog.active)
                    else (2.0 if persistent else None)
                )
                events, woke = tui_term.read_key_events(fd, decoder, wake_fd=wake.r_fd, timeout=timeout)
                if woke:
                    wake.drain()
                    need_render = True
                if should_exit or parent_dead:
                    return 0
                if not events:
                    continue

                for ev in events:
                    if ev == 'EOF':
                        return 0
                    if searching:
                        if ev == 'ESC':
                            searching = False
                            query = ''
                            scroll = 0
                            need_render = True
                        elif ev == 'ENTER':
                            searching = False
                            need_render = True
                        elif ev == 'BS':
                            query = query[:-1]
                            scroll = 0
                            need_render = True
                        elif ev == 'CTRL_U':
                            query = ''
                            scroll = 0
                            need_render = True
                        elif ev in ('CTRL_C', 'TOGGLE_HIDE'):
                            if persistent:
                                searching = False
                                query = ''
                                scroll = 0
                                _hide_panel_fast(rc_sock, parent_pid=parent_pid)
                                _clear_visible_flag(visible_flag)
                                break
                            return 0
                        elif ev.startswith('CHAR:'):
                            ch = ev[5:]
                            if ch.isprintable():
                                query += ch
                                scroll = 0
                                need_render = True
                        continue

                    # Normal mode: Esc / Ctrl+C / toggle hides (persistent) or closes; q is disabled
                    if ev in ('ESC', 'TOGGLE_HIDE', 'CTRL_C'):
                        if ev == 'ESC' and query:
                            query = ''
                            scroll = 0
                            need_render = True
                            continue
                        if persistent:
                            query = ''
                            scroll = 0
                            if _hide_panel_fast(rc_sock, parent_pid=parent_pid):
                                _clear_visible_flag(visible_flag)
                                break
                        return 0
                    if ev == 'CHAR:/':
                        searching = True
                        scroll = 0
                        need_render = True
                    elif len(tabs) > 1 and ev in ('TAB', 'CHAR:l', 'RIGHT'):
                        active_tab = (active_tab + 1) % len(tabs)
                        query = ''
                        scroll = 0
                        need_render = True
                    elif len(tabs) > 1 and ev in ('SHIFT_TAB', 'CHAR:h', 'LEFT'):
                        active_tab = (active_tab - 1) % len(tabs)
                        query = ''
                        scroll = 0
                        need_render = True
                    elif len(tabs) > 1 and ev.startswith('CHAR:') and len(ev) == 6 and ev[5] in '123456789':
                        target_idx = int(ev[5]) - 1
                        if 0 <= target_idx < len(tabs):
                            active_tab = target_idx
                            query = ''
                            scroll = 0
                            need_render = True
                    elif ev in ('CHAR:j', 'DOWN'):
                        scroll = min(max_scroll, scroll + 1)
                        need_render = True
                    elif ev in ('CHAR:k', 'UP'):
                        scroll = max(0, scroll - 1)
                        need_render = True
                    elif ev == 'SCROLL_DN_5':
                        scroll = min(max_scroll, scroll + 5)
                        need_render = True
                    elif ev == 'SCROLL_UP_5':
                        scroll = max(0, scroll - 5)
                        need_render = True
                    elif ev in ('CHAR:d', 'CTRL_D', 'PGDN', 'CHAR: '):
                        scroll = min(max_scroll, scroll + 8)
                        need_render = True
                    elif ev in ('CHAR:u', 'CTRL_U', 'PGUP'):
                        scroll = max(0, scroll - 8)
                        need_render = True
                    elif ev in ('CHAR:g', 'HOME'):
                        scroll = 0
                        need_render = True
                    elif ev in ('CHAR:G', 'END'):
                        scroll = max_scroll
                        need_render = True
        return 0
    finally:
        if watchdog is not None:
            watchdog.stop()
        tui_term.restore_panel_signals(prev_signals)
        wake.close()
        if parent_dead:
            panel_proto.close_self_panel_rc(rc_sock, extra_files=[visible_flag])
        else:
            _clear_visible_flag(visible_flag)
        _remove_pid_file(pid_file)


if __name__ == '__main__':
    conf = sys.argv[1] if len(sys.argv) > 1 and sys.argv[1] else KITTY_CONF
    pid_f = sys.argv[2] if len(sys.argv) > 2 else ''
    rc_s = sys.argv[3] if len(sys.argv) > 3 else ''
    vis_f = sys.argv[4] if len(sys.argv) > 4 else ''
    ppid = int(sys.argv[5]) if len(sys.argv) > 5 and sys.argv[5].isdigit() else 0
    ctx_f = sys.argv[6] if len(sys.argv) > 6 else ''
    raise SystemExit(
        run_panel(conf, pid_file=pid_f, rc_sock=rc_s, visible_flag=vis_f, parent_pid=ppid, context_file=ctx_f)
    )
