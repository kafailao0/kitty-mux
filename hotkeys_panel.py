#!/usr/bin/env python3
"""Catppuccin Mocha interactive Kitty hotkeys cheatsheet floating panel.

Dynamically parses ~/.config/kitty/kitty.conf so newly added `map` bindings
appear automatically, renders a responsive 1- or 2-column rounded-card TUI,
and supports instant `/` live filtering, scrolling, and Esc dismissal.
"""

from __future__ import annotations

from contextlib import suppress
import ctypes
import os
import re
import sys
import threading
from typing import Any

try:
    from . import panel_proto
    from . import tui_term
except ImportError:
    _pkg_parent = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
    if _pkg_parent not in sys.path:
        sys.path.insert(0, _pkg_parent)
    from kitty_mux import panel_proto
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
    'kitten broadcast --match-tab state:focused': ('splits', 'Broadcast input to panes in tab', 64),
    'kitten kitty_mux/kitten.py reset_ssh': ('tools', 'Reset SSH ControlMaster sockets', 40),
    'kitten kitty_mux/kitten.py save_session': ('tools', 'Save local tabs & open workspaces', 50),
    # Links, Bar & Config
    'kitten kitty_mux/kitten.py link_picker': ('ui', 'Link picker (per-host or URL hints)', 15),
    'kitten hints --type hyperlink': ('ui', 'Open OSC 8 hyperlink hints', 16),
    'open_url_with_hints': ('ui', 'Open plain-text URL hints', 18),
    'kitten kitty_mux/kitten.py toggle_bar': ('ui', 'Toggle bottom status/tab bar', 30),
    'kitten kitty_mux/kitten.py reload_config': ('ui', 'Reload kitty.conf, tab_bar & plugins', 35),
    'load_config_file': ('ui', 'Reload kitty.conf', 35),
    'kitten unicode_input': ('ui', 'Unicode / Nerd Font character picker', 40),
    'kitten kitty_mux/kitten.py hotkeys': ('ui', 'Show this Kitty hotkeys popup', 50),
}


def _load_effective_known_actions() -> dict[str, tuple[str, str, int]]:
    actions = dict(KNOWN_ACTIONS)
    with suppress(Exception):
        pkg_parent = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
        if pkg_parent not in sys.path:
            sys.path.insert(0, pkg_parent)
        from kitty_mux import plugins as mux_plugins
        actions.update(mux_plugins.collect_hotkey_descriptions())
    return actions


def _load_goto_table() -> dict[str, dict[str, Any]]:
    with suppress(Exception):
        pkg_parent = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
        if pkg_parent not in sys.path:
            sys.path.insert(0, pkg_parent)
        from kitty_mux import config as mux_config
        return mux_config.get_goto_entries()
    return {}


CATEGORIES: list[tuple[str, str, str, str]] = [
    ('tools', 'Workspaces & Remote', FG_PEACH, BG_PEACH),
    ('splits', 'Splits & Panes', FG_BLUE, BG_BLUE),
    ('tabs', 'Tabs', FG_MAUVE, BG_MAUVE),
    ('goto', 'Goto Shortcuts', FG_TEAL, BG_TEAL),
    ('ui', 'Scroll, View & Config', FG_GREEN, BG_GREEN),
    ('other', 'Other Configured Maps', FG_YELLOW, BG_YELLOW),
]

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
}

_MOD_NAMES = frozenset(('ctrl', 'control', 'alt', 'opt', 'option', 'shift', 'cmd', 'super'))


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


def parse_kitty_hotkeys(conf_path: str = KITTY_CONF) -> dict[str, list[tuple[str, str]]]:
    """Parse ~/.config/kitty/kitty.conf (following `include` directives) into categorized bindings."""
    raw_maps: list[tuple[str, str]] = []
    prefix_mode_raw = ''
    goto_mode_raw = ''
    explicit_goto_maps: list[tuple[str, str]] = []
    resize_mode_chord = ''
    move_pane_mode_chord = ''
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
                            if mname == 'prefix' and key_raw:
                                prefix_mode_raw = key_raw
                            elif mname == 'goto' and key_raw:
                                goto_mode_raw = key_raw
                            elif mname == 'resize' and key_raw:
                                full_raw = f'{prefix_mode_raw}>{key_raw}' if ('--mode' in toks and prefix_mode_raw) else key_raw
                                resize_mode_chord = _format_chord(full_raw, kitty_mod)
                            elif mname == 'move_pane' and key_raw:
                                move_pane_mode_chord = _format_chord(key_raw, kitty_mod)
                            continue
                        if rest.startswith('--mode '):
                            if len(toks) >= 3 and toks[1] == 'prefix' and prefix_mode_raw:
                                chord_raw, action = _strip_map_options(rest)
                                if chord_raw:
                                    full_raw = f'{prefix_mode_raw}>{chord_raw}'
                                    norm_c = _format_chord(full_raw, kitty_mod)
                                    raw_maps[:] = [(c, a) for (c, a) in raw_maps if _format_chord(c, kitty_mod) != norm_c]
                                    if action and action not in ('no_op', 'pop_keyboard_mode'):
                                        raw_maps.append((full_raw, action))
                            elif len(toks) >= 4 and toks[1] == 'goto' and goto_mode_raw:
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
    tmux_ctrl_alt_nums: list[str] = []
    mod_enters: list[str] = []
    word_nav: list[str] = []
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
                meta = ('splits', 'Resize pane border (h/j/k/l pick & move, r restore, Esc)', 50)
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
        by_cat['splits'].append((64, move_pane_mode_chord, 'Move pane / pop overlay (h/j/k/l split, H/J/K/L edge, ,/., 1-9, t, !, f float/dock)'))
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

        for gkey, gent in _load_goto_table().items():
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

    result: dict[str, list[tuple[str, str]]] = {}
    for cat_id, _, _, _ in CATEGORIES:
        items = sorted(by_cat.get(cat_id, []), key=lambda t: (t[0], t[1]))
        if items:
            result[cat_id] = [(k, d) for _, k, d in items]
    return result


def _pill(text: str, fg: str, bg: str, bg_as_fg: str, bold: bool = False) -> tuple[str, int]:
    b = BOLD if bold else ''
    return (f'{bg_as_fg}{BG_NONE}{CAP_L}{fg}{bg}{b}{text}{NOBOLD}{bg_as_fg}{BG_NONE}{CAP_R}{RST}', len(text) + 2)


def _keycap(key: str, fg: str = FG_TEXT) -> tuple[str, int]:
    return _pill(key, fg, BG_SURFACE1, FG_SURFACE1, bold=True)


def _clip(text: str, max_w: int) -> str:
    if max_w <= 0:
        return ''
    if len(text) <= max_w:
        return text
    if max_w == 1:
        return '…'
    return text[: max_w - 1] + '…'


def _render_section_lines(
    title: str,
    accent_fg: str,
    accent_bg: str,
    entries: list[tuple[str, str]],
    col_w: int,
) -> list[tuple[str, int]]:
    """Render one category block as [(ansi_str, visible_width), ...] within col_w."""
    lines: list[tuple[str, int]] = []
    hdr_pill, hdr_w = _pill(f' {title} ', FG_CRUST, accent_bg, accent_fg, bold=True)
    rule_w = max(0, col_w - hdr_w - 1)
    lines.append((f'{hdr_pill} {FG_SURFACE1}{"─" * rule_w}{RST}', hdr_w + 1 + rule_w))

    key_col_w = min(15 if IS_MACOS else 23, max(11, max((len(k) + 2 for k, _ in entries), default=11)))
    for chord, desc in entries:
        kc, kw = _keycap(chord)
        pad_k = max(1, key_col_w - kw + 1)
        desc_budget = max(10, col_w - kw - pad_k)
        d_txt = _clip(desc, desc_budget)
        row_s = f'{kc}{" " * pad_k}{FG_TEXT}{d_txt}{RST}'
        row_w = kw + pad_k + len(d_txt)
        if row_w < col_w:
            row_s += ' ' * (col_w - row_w)
            row_w = col_w
        lines.append((row_s, row_w))
    lines.append((' ' * col_w, col_w))
    return lines


def _build_body_rows(
    data: dict[str, list[tuple[str, str]]],
    inner_w: int,
    query: str,
) -> list[str]:
    q = query.strip().lower()
    filtered: list[tuple[str, str, str, list[tuple[str, str]]]] = []
    for cat_id, title, fg, bg in CATEGORIES:
        items = data.get(cat_id) or []
        if q:
            items = [
                (k, d)
                for k, d in items
                if q in k.lower() or q in d.lower() or q in title.lower()
            ]
        if items:
            filtered.append((title, fg, bg, items))

    if not filtered:
        msg = f'No hotkeys matching "{query}"'
        pad = max(0, (inner_w - len(msg)) // 2)
        return ['', f'{" " * pad}{FG_OVERLAY0}{msg}{RST}', '']

    # Two-column layout on wide panes (>= 96 inner cols), single-column otherwise
    if inner_w >= 94 and len(filtered) >= 2:
        gap = 4
        col_w = (inner_w - gap) // 2
        blocks = [
            _render_section_lines(title, fg, bg, items, col_w)
            for title, fg, bg, items in filtered
        ]
        # Greedy balance left/right column heights while preserving readable order
        left_lines: list[tuple[str, int]] = []
        right_lines: list[tuple[str, int]] = []
        for blk in blocks:
            if len(left_lines) <= len(right_lines):
                left_lines.extend(blk)
            else:
                right_lines.extend(blk)
        # Drop trailing blank lines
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

    # Single-column layout
    out = []
    for title, fg, bg, items in filtered:
        for s, _ in _render_section_lines(title, fg, bg, items, inner_w):
            out.append(s)
    while out and not out[-1].strip():
        out.pop()
    return out


def _render_screen(
    data: dict[str, list[tuple[str, str]]],
    cols: int,
    lines: int,
    scroll: int,
    query: str,
    searching: bool,
) -> tuple[str, int]:
    card_w = min(116, max(54, cols - 2))
    inner_w = card_w - 4  # '│ ' + inner + ' │'

    title_pill, title_w = _pill(f'{ICON_KEYS}  Kitty Hotkeys', FG_CRUST, BG_BLUE, FG_BLUE, bold=True)
    if searching or query:
        cursor_ch = '▌' if searching else ''
        q_disp = _clip(query, max(8, inner_w - title_w - 12))
        srch_pill, srch_w = _pill(f'{ICON_SEARCH} {q_disp}{cursor_ch}', FG_CRUST, BG_YELLOW, FG_YELLOW, bold=True)
        hdr_right, hdr_rw = srch_pill, srch_w
    else:
        hint_pill, hint_w = _pill('~/.config/kitty/kitty.conf', FG_SUBTEXT0, BG_SURFACE0, FG_SURFACE0, bold=False)
        hdr_right, hdr_rw = hint_pill, hint_w

    body_rows = _build_body_rows(data, inner_w, query)
    # Chrome rows: top(1) + header(1) + sep(1) + pad(1) + [body] + pad(1) + sep(1) + footer(1) + bot(1) = 8
    max_body_h = max(3, lines - 10)
    max_scroll = max(0, len(body_rows) - max_body_h)
    scroll = max(0, min(scroll, max_scroll))
    visible_body = body_rows[scroll : scroll + max_body_h]

    # Footer
    if searching:
        k_ent, kw_ent = _keycap('⏎')
        k_esc, kw_esc = _keycap('Esc')
        f_left = f'{k_ent} {FG_SUBTEXT0}done{RST}  {k_esc} {FG_SUBTEXT0}clear{RST}'
        f_lw = kw_ent + 5 + 2 + kw_esc + 6
    else:
        k_s, kw_s = _keycap('/')
        k_mv, kw_mv = _keycap('j / k')
        f_left = f'{k_s} {FG_SUBTEXT0}filter{RST}  {k_mv} {FG_SUBTEXT0}scroll{RST}'
        f_lw = kw_s + 7 + 2 + kw_mv + 7

    k_q, kw_q = _keycap('Esc')
    if max_scroll > 0:
        pos_txt = f'{scroll + 1}-{min(len(body_rows), scroll + max_body_h)}/{len(body_rows)}'
        f_right = f'{FG_OVERLAY0}{pos_txt}{RST}  {k_q} {FG_SUBTEXT0}close{RST}'
        f_rw = len(pos_txt) + 2 + kw_q + 6
    else:
        f_right = f'{k_q} {FG_SUBTEXT0}close{RST}'
        f_rw = kw_q + 6

    def pad_row(ls: str, lw: int, rs: str, rw: int) -> str:
        g = max(1, inner_w - lw - rw)
        return f'{FG_SURFACE1}│{RST} {ls}{" " * g}{rs} {FG_SURFACE1}│{RST}'

    top_border = f'{FG_SURFACE1}╭{"─" * (card_w - 2)}╮{RST}'
    mid_border = f'{FG_SURFACE1}├{"─" * (card_w - 2)}┤{RST}'
    bot_border = f'{FG_SURFACE1}╰{"─" * (card_w - 2)}╯{RST}'
    blank_row = f'{FG_SURFACE1}│{" " * (card_w - 2)}│{RST}'

    rows = [
        top_border,
        pad_row(title_pill, title_w, hdr_right, hdr_rw),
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
) -> int:
    persistent = bool(rc_sock)
    parent_pid = _infer_parent_pid(parent_pid, pid_file, rc_sock)
    if sys.platform == 'darwin' and parent_pid > 1:
        threading.Thread(target=_init_macos_activator, name='hotkeys-appkit-init', daemon=True).start()
    data = parse_kitty_hotkeys(conf_path)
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
                if needs_reload:
                    needs_reload = False
                    data = parse_kitty_hotkeys(conf_path)
                    scroll = 0
                    query = ''
                    searching = False
                    need_render = True

                if need_render:
                    try:
                        sz = os.get_terminal_size()
                        cols, lines = sz.columns, sz.lines
                    except OSError:
                        cols, lines = 118, 36

                    frame, max_scroll = _render_screen(data, cols, lines, scroll, query, searching)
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
                    elif ev in ('CHAR:j', 'DOWN'):
                        scroll = min(max_scroll, scroll + 1)
                        need_render = True
                    elif ev in ('CHAR:k', 'UP'):
                        scroll = max(0, scroll - 1)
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
    raise SystemExit(run_panel(conf, pid_file=pid_f, rc_sock=rc_s, visible_flag=vis_f, parent_pid=ppid))
