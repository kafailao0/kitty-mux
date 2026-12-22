#!/usr/bin/env python3
"""Zero-dependency Vi-style scrollback & copy mode overlay for kitty-mux.

Mirrors tmux `copy-mode-vi` with Catppuccin Mocha styling:
  - Starts at top-left of the visible viewport (or straight into `/` search with `--search`)
  - Motions: h/j/k/l, arrows, w/b/e/W/B/E, 0/^/$, g/gg/G, H/M/L, u/d (half-page),
             Ctrl-u/d, Ctrl-b/f, Ctrl+Alt+k/j (5-line scroll), numeric counts (e.g. 10j)
  - Selection: v (char), V (line), Ctrl-v (block), o (swap ends)
  - Yank: y / Enter (yank selection & exit), Y (yank current line & exit)
  - Run: r (send visual selection to new bottom split without Enter),
         R (send visual selection to new tab without Enter)
  - Search: / (incremental forward), ? (incremental backward), n / N (next / prev match)
  - Exit: Esc (clears selection/search first, then exits), q / Ctrl-c
"""

from __future__ import annotations

import argparse
import base64
from contextlib import suppress
import json
import os
import re
import shutil
import subprocess
import sys
import textwrap
from typing import Any

try:
    from . import tui_term
except ImportError:
    _pkg_parent = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
    if _pkg_parent not in sys.path:
        sys.path.insert(0, _pkg_parent)
    from kitty_mux import tui_term

# --- Catppuccin Mocha ANSI styling (shared via tui_term) ---

RST = tui_term.RST
BOLD = tui_term.BOLD

FG_CRUST = tui_term.FG_CRUST
FG_OVERLAY0 = tui_term.FG_OVERLAY0
FG_SUBTEXT0 = tui_term.FG_SUBTEXT0
FG_TEXT = tui_term.FG_TEXT
FG_BLUE = tui_term.FG_BLUE
FG_MAUVE = tui_term.FG_MAUVE
FG_PEACH = tui_term.FG_PEACH
FG_YELLOW = tui_term.FG_YELLOW
FG_GREEN = tui_term.FG_GREEN
FG_RED = tui_term.FG_RED

BG_CRUST = tui_term.BG_CRUST
BG_SURFACE0 = tui_term.BG_SURFACE0
BG_SURFACE1 = tui_term.BG_SURFACE1
BG_YELLOW = tui_term.BG_YELLOW
BG_PEACH = tui_term.BG_PEACH
BG_ROSEWATER = tui_term.BG_ROSEWATER
BG_BLUE = tui_term.BG_BLUE
BG_MAUVE = tui_term.BG_MAUVE

# Match & selection styles (Catppuccin Mocha palette)
STYLE_MATCH = f'{RST}{FG_YELLOW}{BG_SURFACE1}'
STYLE_CUR_MATCH = f'{RST}{FG_CRUST}{BG_YELLOW}{BOLD}'
STYLE_SELECT = f'{RST}{FG_CRUST}{BG_PEACH}'
STYLE_CURSOR = f'{RST}{FG_CRUST}{BG_ROSEWATER}{BOLD}'
_THEME_CACHE: list[Any] = []


def sync_theme(mode: str | None = None, *, force: bool = False) -> bool:
    global STYLE_MATCH, STYLE_CUR_MATCH, STYLE_SELECT, STYLE_CURSOR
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
    STYLE_MATCH = f'{RST}{FG_YELLOW}{BG_SURFACE1}'
    STYLE_CUR_MATCH = f'{RST}{FG_CRUST}{BG_YELLOW}{BOLD}'
    STYLE_SELECT = f'{RST}{FG_CRUST}{BG_PEACH}'
    STYLE_CURSOR = f'{RST}{FG_CRUST}{BG_ROSEWATER}{BOLD}'
    return True

_OSC_RE = re.compile(r'\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)')
_CSI_RE = re.compile(r'\x1b\[([0-9;:?]*)([ -/]*[@-~])')

_char_width = tui_term.char_width


class _ParsedLine:
    """A single terminal line preserving both plain text and per-character SGR styles."""
    __slots__ = ('plain', 'styles')

    def __init__(self, plain: str, styles: list[str]) -> None:
        self.plain = plain
        self.styles = styles


def _parse_ansi_lines(raw_text: str) -> list[_ParsedLine]:
    # Strip OSC sequences (e.g. hyperlinks, window titles) and normalize CRLF
    cleaned = _OSC_RE.sub('', raw_text).replace('\r\n', '\n').replace('\r', '')
    raw_lines = cleaned.split('\n')
    # Trim trailing empty padding lines added by Kitty's full-screen dump
    while len(raw_lines) > 1 and not _CSI_RE.sub('', raw_lines[-1]).strip():
        raw_lines.pop()

    parsed: list[_ParsedLine] = []
    cur_sgr = ''
    for line in raw_lines:
        chars: list[str] = []
        styles: list[str] = []
        pos = 0
        n = len(line)
        while pos < n:
            if line[pos] == '\x1b':
                m = _CSI_RE.match(line, pos)
                if m:
                    params, final = m.group(1), m.group(2)
                    if final == 'm':
                        if params in ('', '0'):
                            cur_sgr = ''
                        else:
                            cur_sgr = f'{cur_sgr}\x1b[{params}m'
                    pos = m.end()
                    continue
                # Skip unknown 2-byte ESC sequence
                pos += 2
                continue
            ch = line[pos]
            pos += 1
            if ch == '\t':
                spaces = 4 - (len(chars) % 4)
                for _ in range(spaces):
                    chars.append(' ')
                    styles.append(cur_sgr)
            elif ord(ch) >= 32:
                chars.append(ch)
                styles.append(cur_sgr)
        parsed.append(_ParsedLine(''.join(chars), styles))
    return parsed or [_ParsedLine('', [])]


def prepare_run_text(raw: str) -> str:
    """Clean selected scrollback text for safe shell prompt prefill (never auto-executes).

    Strips unsafe control characters (preserving ``\\n`` and ``\\t``), trims leading/trailing
    blank lines and per-line trailing spaces, and dedents common leading indentation without
    altering content characters.
    """
    if not isinstance(raw, str) or not raw:
        return ''
    normalized = raw.replace('\r\n', '\n').replace('\r', '\n')
    cleaned = ''.join(
        ch for ch in normalized
        if ch in ('\n', '\t') or not (
            ord(ch) < 0x20
            or (0x7F <= ord(ch) <= 0x9F)
            or (0xD800 <= ord(ch) <= 0xDFFF)
            or ch in ('\u2028', '\u2029')
        )
    )
    lines = [ln.rstrip(' \t') for ln in cleaned.split('\n')]
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    if not lines:
        return ''
    dedented = textwrap.dedent('\n'.join(lines)).rstrip('\n')
    return dedented if dedented.strip() else ''


def _write_action_file(action_file: str, text: str, action: str = 'run_in_split') -> bool:
    if not action_file or not text or action not in ('run_in_split', 'run_in_tab'):
        return False
    payload = json.dumps({'action': action, 'text': text}, ensure_ascii=False)
    tmp_path = f'{action_file}.{os.getpid()}.tmp'
    try:
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                f.write(payload)
        except Exception:
            with suppress(OSError):
                os.unlink(tmp_path)
            raise
        os.replace(tmp_path, action_file)
        return True
    except Exception:
        with suppress(OSError):
            os.unlink(tmp_path)
        return False


def _copy_to_clipboard(text: str) -> bool:
    if not text:
        return False
    # 1. Native OS clipboard utility
    cmds: list[list[str]] = []
    if sys.platform == 'darwin' and shutil.which('pbcopy'):
        cmds.append(['pbcopy'])
    else:
        if os.environ.get('WAYLAND_DISPLAY') and shutil.which('wl-copy'):
            cmds.append(['wl-copy'])
        if shutil.which('xclip'):
            cmds.append(['xclip', '-selection', 'clipboard'])
        if shutil.which('xsel'):
            cmds.append(['xsel', '--clipboard', '--input'])
    for cmd in cmds:
        try:
            res = subprocess.run(cmd, input=text.encode('utf-8'), check=False, timeout=2.0)
            if res.returncode == 0:
                return True
        except Exception:
            continue
    # 2. OSC 52 fallback
    try:
        b64 = base64.b64encode(text.encode('utf-8')).decode('ascii')
        os.write(sys.stdout.fileno(), f'\033]52;c;{b64}\007'.encode('ascii'))
        return True
    except Exception:
        return False


def _read_key_events(raw: bytes) -> list[str]:
    dec = tui_term.IncrementalKeyDecoder()
    events = dec.feed(raw)
    events.extend(dec.flush_pending_esc())
    return events


class _CopyModeState:
    def __init__(
        self,
        lines: list[_ParsedLine],
        visible_rows: int,
        start_search: bool = False,
    ) -> None:
        self.lines = lines
        self.total = len(lines)
        # Position viewport at the bottom (most recent visible screen) and place cursor at top-left
        body_rows = max(1, visible_rows - 1)
        self.top = max(0, self.total - body_rows)
        self.row = self.top
        self.col = 0
        self.left_col = 0

        # visual: None | 'char' | 'line' | 'block'
        self.visual: str | None = None
        self.anchor_row: int = self.row
        self.anchor_col: int = self.col

        # search state
        self.search_mode: str | None = '/' if start_search else None  # '/' | '?' | None
        self.search_input: str = ''
        self.search_query: str = ''
        self.search_dir: int = 1  # 1 = forward, -1 = backward
        self.matches: list[tuple[int, int, int]] = []  # (row, start_col, end_col)
        self.match_idx: int = -1

        self.count_buf: str = ''
        self.pending_g: bool = False
        self.status_msg: str = ''

    def line_len(self, r: int) -> int:
        if 0 <= r < self.total:
            return len(self.lines[r].plain)
        return 0

    def clamp_cursor(self) -> None:
        self.row = max(0, min(self.row, self.total - 1))
        llen = self.line_len(self.row)
        self.col = 0 if llen == 0 else max(0, min(self.col, llen - 1))

    def ensure_visible(self, body_rows: int, cols: int) -> None:
        body_rows = max(1, body_rows)
        if self.row < self.top:
            self.top = self.row
        elif self.row >= self.top + body_rows:
            self.top = self.row - body_rows + 1
        self.top = max(0, min(self.top, max(0, self.total - body_rows)))
        if self.col < self.left_col:
            self.left_col = self.col
        elif self.col >= self.left_col + max(1, cols):
            self.left_col = self.col - max(1, cols) + 1

    def take_count(self, default: int = 1) -> int:
        if self.count_buf:
            val = max(1, min(99999, int(self.count_buf)))
            self.count_buf = ''
            return val
        return default

    def recompute_matches(self, pattern: str, jump: bool = True) -> None:
        self.matches = []
        self.match_idx = -1
        if not pattern:
            return
        flags = re.IGNORECASE if pattern.islower() else 0
        try:
            rx = re.compile(pattern, flags)
        except re.error:
            rx = re.compile(re.escape(pattern), flags)
        for r, pl in enumerate(self.lines):
            for m in rx.finditer(pl.plain):
                if m.end() > m.start():
                    self.matches.append((r, m.start(), m.end()))
        if not self.matches:
            return
        if jump:
            self._jump_nearest_match(self.search_dir, include_current=True)

    def _jump_nearest_match(self, direction: int, include_current: bool = False) -> None:
        if not self.matches:
            return
        cur = (self.row, self.col)
        if direction >= 0:
            for idx, (r, s, _e) in enumerate(self.matches):
                if (r, s) >= cur if include_current else (r, s) > cur:
                    self.match_idx = idx
                    self.row, self.col = r, s
                    return
            # Wrap to first match
            self.match_idx = 0
            self.row, self.col = self.matches[0][0], self.matches[0][1]
        else:
            for idx in range(len(self.matches) - 1, -1, -1):
                r, s, _e = self.matches[idx]
                if (r, s) <= cur if include_current else (r, s) < cur:
                    self.match_idx = idx
                    self.row, self.col = r, s
                    return
            # Wrap to last match
            self.match_idx = len(self.matches) - 1
            self.row, self.col = self.matches[-1][0], self.matches[-1][1]

    def next_match(self, reverse: bool = False) -> None:
        if not self.matches:
            if self.search_query:
                self.status_msg = f'Pattern not found: {self.search_query}'
            return
        direction = -self.search_dir if reverse else self.search_dir
        self._jump_nearest_match(direction, include_current=False)

    def selection_bounds(self) -> tuple[int, int, int, int] | None:
        if not self.visual:
            return None
        r1, c1 = self.anchor_row, self.anchor_col
        r2, c2 = self.row, self.col
        if self.visual == 'block':
            return (min(r1, r2), min(c1, c2), max(r1, r2), max(c1, c2))
        if (r1, c1) <= (r2, c2):
            return (r1, c1, r2, c2)
        return (r2, c2, r1, c1)

    def is_selected(self, r: int, c: int, bounds: tuple[int, int, int, int] | None) -> bool:
        if bounds is None:
            return False
        r1, c1, r2, c2 = bounds
        if r < r1 or r > r2:
            return False
        if self.visual == 'line':
            return True
        if self.visual == 'block':
            return c1 <= c <= c2
        # char visual
        if r1 == r2:
            return c1 <= c <= c2
        if r == r1:
            return c >= c1
        if r == r2:
            return c <= c2
        return True

    def extract_selection(self) -> str:
        if not self.visual:
            return self.lines[self.row].plain
        bounds = self.selection_bounds()
        if bounds is None:
            return ''
        r1, c1, r2, c2 = bounds
        if self.visual == 'line':
            return '\n'.join(self.lines[r].plain for r in range(r1, r2 + 1))
        if self.visual == 'block':
            return '\n'.join(self.lines[r].plain[c1 : c2 + 1] for r in range(r1, r2 + 1))
        if r1 == r2:
            return self.lines[r1].plain[c1 : c2 + 1]
        parts = [self.lines[r1].plain[c1:]]
        for r in range(r1 + 1, r2):
            parts.append(self.lines[r].plain)
        parts.append(self.lines[r2].plain[: c2 + 1])
        return '\n'.join(parts)

    # --- Word motions (w / b / e / W / B / E) ---

    @staticmethod
    def _char_class(ch: str, big_word: bool) -> int:
        if ch.isspace():
            return 0
        if big_word:
            return 1
        if ch.isalnum() or ch == '_':
            return 1
        return 2

    def move_word_forward(self, big_word: bool = False) -> None:
        r, c = self.row, self.col
        text = self.lines[r].plain
        n = len(text)
        if c < n:
            cls = self._char_class(text[c], big_word)
            while c < n and self._char_class(text[c], big_word) == cls:
                c += 1
            while c < n and text[c].isspace():
                c += 1
        while c >= n and r + 1 < self.total:
            r += 1
            text = self.lines[r].plain
            n = len(text)
            c = 0
            while c < n and text[c].isspace():
                c += 1
            if c < n or n == 0:
                break
        self.row = r
        self.col = min(c, max(0, n - 1))

    def move_word_backward(self, big_word: bool = False) -> None:
        r, c = self.row, self.col
        if c > 0:
            c -= 1
        else:
            while r > 0:
                r -= 1
                n = len(self.lines[r].plain)
                if n > 0:
                    c = n - 1
                    break
            else:
                self.row, self.col = 0, 0
                return
        while True:
            text = self.lines[r].plain
            while c > 0 and text[c].isspace():
                c -= 1
            if not text or text[c].isspace():
                if r == 0:
                    self.row, self.col = 0, 0
                    return
                r -= 1
                c = max(0, len(self.lines[r].plain) - 1)
                continue
            cls = self._char_class(text[c], big_word)
            while c > 0 and self._char_class(text[c - 1], big_word) == cls:
                c -= 1
            self.row, self.col = r, c
            return

    def move_word_end(self, big_word: bool = False) -> None:
        r, c = self.row, self.col
        text = self.lines[r].plain
        n = len(text)
        c += 1
        while True:
            while c < n and text[c].isspace():
                c += 1
            if c < n:
                cls = self._char_class(text[c], big_word)
                while c + 1 < n and self._char_class(text[c + 1], big_word) == cls:
                    c += 1
                self.row, self.col = r, c
                return
            if r + 1 >= self.total:
                self.row = r
                self.col = max(0, n - 1)
                return
            r += 1
            text = self.lines[r].plain
            n = len(text)
            c = 0


def _render_copy_mode(st: _CopyModeState, cols: int, rows: int) -> str:
    sync_theme()
    cols = max(16, cols)
    rows = max(4, rows)
    body_rows = rows - 1
    st.ensure_visible(body_rows, cols)

    bounds = st.selection_bounds()

    # Index matches per visible row for O(1) lookup
    row_matches: dict[int, list[tuple[int, int, bool]]] = {}
    cur_match_tuple = st.matches[st.match_idx] if (0 <= st.match_idx < len(st.matches)) else None
    for mr, ms, me in st.matches:
        if st.top <= mr < st.top + body_rows:
            is_cur = (cur_match_tuple == (mr, ms, me))
            row_matches.setdefault(mr, []).append((ms, me, is_cur))

    out: list[str] = ['\033[?25l\033[H']

    for screen_r in range(body_rows):
        r = st.top + screen_r
        if r >= st.total:
            out.append(f'{RST}\033[2K\r\n')
            continue

        pl = st.lines[r]
        plain = pl.plain
        styles = pl.styles
        matches_here = row_matches.get(r)
        is_cursor_row = (r == st.row)
        has_sel_here = bounds is not None and bounds[0] <= r <= bounds[2]

        # Fast path when no cursor, selection, or search match on this row
        start_c = st.left_col
        line_buf: list[str] = [RST]
        used_w = 0
        last_style = ''

        if not plain:
            if is_cursor_row:
                line_buf.append(f'{STYLE_CURSOR} {RST}')
            elif has_sel_here and st.visual == 'line':
                line_buf.append(f'{STYLE_SELECT} {RST}')
        else:
            c = start_c
            n = len(plain)
            while c < n and used_w < cols:
                ch = plain[c]
                cw = _char_width(ch)
                if cw == 0:
                    c += 1
                    continue
                if used_w + cw > cols:
                    break

                # Determine effective style priority: cursor > selection > current match > match > ANSI
                eff_style: str
                if is_cursor_row and c == st.col:
                    eff_style = STYLE_CURSOR
                elif has_sel_here and st.is_selected(r, c, bounds):
                    eff_style = STYLE_SELECT
                else:
                    m_style = ''
                    if matches_here:
                        for ms, me, is_cur in matches_here:
                            if ms <= c < me:
                                m_style = STYLE_CUR_MATCH if is_cur else STYLE_MATCH
                                break
                    if m_style:
                        eff_style = m_style
                    else:
                        sgr = styles[c] if c < len(styles) else ''
                        eff_style = f'{RST}{sgr}' if sgr else RST

                if eff_style != last_style:
                    line_buf.append(eff_style)
                    last_style = eff_style
                line_buf.append(ch)
                used_w += cw
                c += 1

            # Render cursor on empty trailing cell if cursor is at col 0 on empty/short line
            if is_cursor_row and st.col >= n and used_w < cols:
                line_buf.append(f'{STYLE_CURSOR} {RST}')

        line_buf.append(f'{RST}\033[K\r\n')
        out.append(''.join(line_buf))

    # --- Bottom 1-line Catppuccin status bar ---
    if st.search_mode is not None:
        prefix = f'{BG_YELLOW}{FG_CRUST}{BOLD} SEARCH {RST} {FG_YELLOW}{BOLD}{st.search_mode}{RST}'
        q_str = st.search_input
        m_info = ''
        if st.search_input:
            if st.matches:
                m_info = f' {FG_GREEN}[{st.match_idx + 1}/{len(st.matches)}]{RST}'
            else:
                m_info = f' {FG_RED}[0/0]{RST}'
        bar = f'{BG_SURFACE0}{prefix}{BG_SURFACE0}{FG_TEXT}{q_str}{FG_PEACH}▏{BG_SURFACE0}{m_info}'
        out.append(f'{bar}{BG_SURFACE0}\033[K{RST}')
    else:
        if st.visual == 'char':
            mode_pill = f'{BG_PEACH}{FG_CRUST}{BOLD} VISUAL {RST}'
        elif st.visual == 'line':
            mode_pill = f'{BG_PEACH}{FG_CRUST}{BOLD} V-LINE {RST}'
        elif st.visual == 'block':
            mode_pill = f'{BG_MAUVE}{FG_CRUST}{BOLD} V-BLOCK {RST}'
        else:
            mode_pill = f'{BG_BLUE}{FG_CRUST}{BOLD} COPY {RST}'

        pct = int(((st.row + 1) / max(1, st.total)) * 100)
        pos_str = f' {FG_SUBTEXT0}{st.row + 1}/{st.total} ({pct}%) col {st.col + 1}{RST}'
        match_str = ''
        if st.search_query:
            if st.matches:
                match_str = f' {FG_YELLOW}/{st.search_query} [{st.match_idx + 1}/{len(st.matches)}]{RST}'
            else:
                match_str = f' {FG_RED}/{st.search_query} [0/0]{RST}'
        msg_str = f' {FG_PEACH}{st.status_msg}{RST}' if st.status_msg else ''
        cnt_str = f' {FG_MAUVE}{st.count_buf}{RST}' if st.count_buf else ''
        hint_str = f'  {FG_OVERLAY0}v/V/^V sel · y/Y yank · r/R run split/tab · /? search · u/d scroll · q quit{RST}'
        bar = f'{BG_SURFACE0}{mode_pill}{BG_SURFACE0}{pos_str}{BG_SURFACE0}{match_str}{BG_SURFACE0}{msg_str}{BG_SURFACE0}{cnt_str}{BG_SURFACE0}{hint_str}'
        out.append(f'{bar}{BG_SURFACE0}\033[K{RST}')

    return ''.join(out)


def _handle_run_key(st: _CopyModeState, action_file: str, *, in_tab: bool) -> bool:
    """Handle ``r`` (new bottom split) and ``R`` (new tab) for the active visual selection."""
    st.count_buf = ''
    if not st.visual:
        st.status_msg = 'Select text first (v/V/^V)'
        return False
    cmd = prepare_run_text(st.extract_selection())
    if not cmd:
        st.status_msg = 'Nothing to run'
        return False
    action = 'run_in_tab' if in_tab else 'run_in_split'
    if _write_action_file(action_file, cmd, action=action):
        return True
    st.status_msg = 'Run in tab unavailable' if in_tab else 'Run in split unavailable'
    return False


def run_copy_mode(text_file: str, start_search: bool = False, action_file: str = '') -> None:
    try:
        with open(text_file, encoding='utf-8', errors='replace') as f:
            raw_text = f.read()
    finally:
        with suppress(OSError):
            os.unlink(text_file)

    lines = _parse_ansi_lines(raw_text)
    try:
        sz = os.get_terminal_size()
        cols, rows = sz.columns, sz.lines
    except OSError:
        cols, rows = 80, 24

    st = _CopyModeState(lines, rows, start_search=start_search)
    fd = sys.stdin.fileno()
    wake = tui_term.WakePipe()
    decoder = tui_term.IncrementalKeyDecoder()
    running = True

    def _on_winch(_sig: int, _frame: Any) -> None:
        wake.wake()

    def _on_term(_sig: int, _frame: Any) -> None:
        nonlocal running
        running = False
        wake.wake()

    prev_signals = tui_term.install_panel_signals(on_winch=_on_winch, on_term=_on_term)

    try:
        with tui_term.RawTerminal(fd=fd, alt_screen=True):
            need_render = True
            while running:
                if need_render:
                    try:
                        sz = os.get_terminal_size()
                        cols, rows = sz.columns, sz.lines
                    except OSError:
                        cols, rows = 80, 24
                    frame = _render_copy_mode(st, cols, rows)
                    with suppress(OSError):
                        os.write(sys.stdout.fileno(), frame.encode('utf-8'))
                    need_render = False

                events, woke = tui_term.read_key_events(fd, decoder, wake_fd=wake.r_fd)
                if woke:
                    wake.drain()
                    need_render = True
                if not running:
                    break
                if not events:
                    continue

                body_rows = max(1, rows - 1)
                for ev in events:
                    st.status_msg = ''
                    if ev in ('CTRL_C', 'EOF'):
                        running = False
                        break

                    # --- Incremental search input mode ---
                    if st.search_mode is not None:
                        if ev == 'ESC':
                            st.search_mode = None
                            st.search_input = ''
                            st.search_query = ''
                            st.matches = []
                            st.match_idx = -1
                        elif ev == 'ENTER':
                            st.search_query = st.search_input
                            st.search_mode = None
                            if st.search_query:
                                st.recompute_matches(st.search_query, jump=True)
                        elif ev in ('BS', 'BACKSPACE'):
                            st.search_input = st.search_input[:-1]
                            st.search_query = st.search_input
                            st.recompute_matches(st.search_input, jump=True)
                        elif ev == 'CTRL_U':
                            st.search_input = ''
                            st.search_query = ''
                            st.matches = []
                            st.match_idx = -1
                        elif ev == 'CTRL_W':
                            st.search_input = re.sub(r'\S+\s*$', '', st.search_input)
                            st.search_query = st.search_input
                            st.recompute_matches(st.search_input, jump=True)
                        elif ev.startswith('CHAR:'):
                            st.search_input += ev[5:]
                            st.search_query = st.search_input
                            st.recompute_matches(st.search_input, jump=True)
                        need_render = True
                        continue

                    # --- Normal / Visual mode ---
                    if st.pending_g:
                        st.pending_g = False
                        if ev == 'CHAR:g':
                            cnt = st.take_count(1)
                            st.row = max(0, min(st.total - 1, cnt - 1))
                            st.col = 0
                            st.clamp_cursor()
                            need_render = True
                            continue

                    if ev.startswith('CHAR:') and ev[5:].isdigit():
                        digit = ev[5:]
                        if digit == '0' and not st.count_buf:
                            st.col = 0
                        else:
                            st.count_buf += digit
                        need_render = True
                        continue

                    if ev == 'ESC':
                        st.count_buf = ''
                        if st.visual:
                            st.visual = None
                        elif st.search_query:
                            st.search_query = ''
                            st.matches = []
                            st.match_idx = -1
                        else:
                            running = False
                            break
                    elif ev == 'CHAR:q':
                        running = False
                        break
                    elif ev in ('CHAR:h', 'LEFT'):
                        st.col -= st.take_count(1)
                    elif ev in ('CHAR:l', 'RIGHT'):
                        st.col += st.take_count(1)
                    elif ev in ('CHAR:j', 'DOWN'):
                        st.row += st.take_count(1)
                    elif ev in ('CHAR:k', 'UP'):
                        st.row -= st.take_count(1)
                    elif ev == 'CHAR:w':
                        for _ in range(st.take_count(1)):
                            st.move_word_forward(big_word=False)
                    elif ev == 'CHAR:W':
                        for _ in range(st.take_count(1)):
                            st.move_word_forward(big_word=True)
                    elif ev == 'CHAR:b':
                        for _ in range(st.take_count(1)):
                            st.move_word_backward(big_word=False)
                    elif ev == 'CHAR:B':
                        for _ in range(st.take_count(1)):
                            st.move_word_backward(big_word=True)
                    elif ev == 'CHAR:e':
                        for _ in range(st.take_count(1)):
                            st.move_word_end(big_word=False)
                    elif ev == 'CHAR:E':
                        for _ in range(st.take_count(1)):
                            st.move_word_end(big_word=True)
                    elif ev in ('HOME', 'CHAR:^'):
                        st.count_buf = ''
                        plain = st.lines[st.row].plain
                        m = re.search(r'\S', plain)
                        st.col = m.start() if m else 0
                    elif ev in ('END', 'CHAR:$'):
                        st.count_buf = ''
                        st.col = max(0, st.line_len(st.row) - 1)
                    elif ev == 'CHAR:g':
                        st.pending_g = True
                    elif ev == 'CHAR:G':
                        if st.count_buf:
                            st.row = max(0, min(st.total - 1, st.take_count(1) - 1))
                        else:
                            st.row = st.total - 1
                    elif ev == 'CHAR:H':
                        st.count_buf = ''
                        st.row = st.top
                    elif ev == 'CHAR:M':
                        st.count_buf = ''
                        st.row = min(st.total - 1, st.top + body_rows // 2)
                    elif ev == 'CHAR:L':
                        st.count_buf = ''
                        st.row = min(st.total - 1, st.top + body_rows - 1)
                    elif ev in ('CHAR:u', 'CTRL_U'):
                        step = max(1, body_rows // 2) * st.take_count(1)
                        st.row = max(0, st.row - step)
                        st.top = max(0, st.top - step)
                    elif ev in ('CHAR:d', 'CTRL_D'):
                        step = max(1, body_rows // 2) * st.take_count(1)
                        st.row = min(st.total - 1, st.row + step)
                        st.top = min(max(0, st.total - body_rows), st.top + step)
                    elif ev in ('CTRL_B', 'PGUP'):
                        step = max(1, body_rows - 2) * st.take_count(1)
                        st.row = max(0, st.row - step)
                        st.top = max(0, st.top - step)
                    elif ev in ('CTRL_F', 'PGDN'):
                        step = max(1, body_rows - 2) * st.take_count(1)
                        st.row = min(st.total - 1, st.row + step)
                        st.top = min(max(0, st.total - body_rows), st.top + step)
                    elif ev == 'SCROLL_UP_5':
                        st.row = max(0, st.row - 5)
                        st.top = max(0, st.top - 5)
                    elif ev == 'SCROLL_DN_5':
                        st.row = min(st.total - 1, st.row + 5)
                        st.top = min(max(0, st.total - body_rows), st.top + 5)
                    elif ev == 'CHAR:v':
                        st.count_buf = ''
                        if st.visual == 'char':
                            st.visual = None
                        else:
                            if st.visual is None:
                                st.anchor_row, st.anchor_col = st.row, st.col
                            st.visual = 'char'
                    elif ev == 'CHAR:V':
                        st.count_buf = ''
                        if st.visual == 'line':
                            st.visual = None
                        else:
                            if st.visual is None:
                                st.anchor_row, st.anchor_col = st.row, st.col
                            st.visual = 'line'
                    elif ev == 'CTRL_V':
                        st.count_buf = ''
                        if st.visual == 'block':
                            st.visual = None
                        else:
                            if st.visual is None:
                                st.anchor_row, st.anchor_col = st.row, st.col
                            st.visual = 'block'
                    elif ev == 'CHAR:o':
                        if st.visual:
                            st.anchor_row, st.row = st.row, st.anchor_row
                            st.anchor_col, st.col = st.col, st.anchor_col
                    elif ev in ('CHAR:y', 'ENTER'):
                        _copy_to_clipboard(st.extract_selection())
                        running = False
                        break
                    elif ev == 'CHAR:Y':
                        _copy_to_clipboard(st.lines[st.row].plain)
                        running = False
                        break
                    elif ev == 'CHAR:r':
                        if _handle_run_key(st, action_file, in_tab=False):
                            running = False
                            break
                    elif ev == 'CHAR:R':
                        if _handle_run_key(st, action_file, in_tab=True):
                            running = False
                            break
                    elif ev == 'CHAR:/':
                        st.count_buf = ''
                        st.search_mode = '/'
                        st.search_dir = 1
                        st.search_input = ''
                    elif ev == 'CHAR:?':
                        st.count_buf = ''
                        st.search_mode = '?'
                        st.search_dir = -1
                        st.search_input = ''
                    elif ev == 'CHAR:n':
                        for _ in range(st.take_count(1)):
                            st.next_match(reverse=False)
                    elif ev == 'CHAR:N':
                        for _ in range(st.take_count(1)):
                            st.next_match(reverse=True)

                    st.clamp_cursor()
                    need_render = True
    finally:
        tui_term.restore_panel_signals(prev_signals)
        wake.close()


def main() -> None:
    parser = argparse.ArgumentParser(description='Vi-style scrollback & copy mode overlay for kitty-mux')
    parser.add_argument('text_file', help='Path to temporary file containing ANSI scrollback text')
    parser.add_argument('--search', action='store_true', help='Start directly in incremental forward search')
    parser.add_argument('--action-file', default='', help='Optional JSON file path for post-exit actions')
    ns = parser.parse_args()
    run_copy_mode(ns.text_file, start_search=ns.search, action_file=ns.action_file)


if __name__ == '__main__':
    main()
